"""Project 5: Cross-Border Equity Fundamentals Warehouse & Analytical Research Workbench.

4-Tab Streamlit + Plotly application backed by BigQuery Layer 2 materialized marts
(equity_marts.mart_*) and Layer 1 dimensions (equity_core.dim_*), cached via
@st.cache_data(ttl=3600) for zero-extra-scan in-memory exploration inside 512Mi RAM.
"""

from __future__ import annotations

import numpy as np
import pandas as pd
import streamlit as st

from src.charts import (
    build_company_trend_chart,
    build_dcf_sensitivity_heatmap,
    build_dupont_trend_chart,
    build_etf_risk_return_chart,
    build_fcff_waterfall_chart,
    build_peer_comparison_chart,
    build_ttm_coverage_chart,
    build_value_quadrant_chart,
)
from src.config import RuntimeSettings
from src.data_access import (
    load_company_history,
    load_etf_universe,
    load_peer_fy_histories,
    load_warehouse_health,
    load_warehouse_snapshot,
)
from src.valuation import (
    DEFAULT_TERMINAL_G,
    compute_effective_tax_rate,
    compute_two_stage_dcf,
    solve_reverse_dcf_cagr,
)

st.set_page_config(
    page_title="Cross-Border Equity Fundamentals Workbench",
    page_icon="📊",
    layout="wide",
    initial_sidebar_state="collapsed",
)


# ---------------------------------------------------------------------------
# Formatting Helpers
# ---------------------------------------------------------------------------
def _fmt_pct(val: float | None, decimals: int = 2) -> str:
    if val is None or pd.isna(val):
        return "—"
    return f"{float(val) * 100:.{decimals}f}%"


def _fmt_mult(val: float | None, suffix: str = "x", decimals: int = 2) -> str:
    if val is None or pd.isna(val):
        return "—"
    return f"{float(val):.{decimals}f}{suffix}"


def _fmt_money(val: float | None, currency: str = "USD") -> str:
    if val is None or pd.isna(val):
        return "—"
    sym = "$" if currency == "USD" else "₹"
    v = float(val)
    if abs(v) >= 1e12:
        return f"{sym}{v / 1e12:.2f}T"
    if abs(v) >= 1e9:
        return f"{sym}{v / 1e9:.2f}B"
    if abs(v) >= 1e6:
        return f"{sym}{v / 1e6:.1f}M"
    return f"{sym}{v:,.0f}"


def _compute_3y_normalized_fcff(
    fy_df: pd.DataFrame,
    ttm_revenue: float | None,
    market: str,
) -> tuple[float | None, float | None, int]:
    """Compute trailing 3-FY average FCFF margin applied to latest TTM revenue.

    Smooths single-year CapEx spikes (e.g., AI datacenter buildouts) for DCF valuation.
    """
    if fy_df.empty or ttm_revenue is None or pd.isna(ttm_revenue) or float(ttm_revenue) <= 0:
        return None, None, 0

    recent = fy_df.sort_values("period_end_date", ascending=False).head(3)
    margins: list[float] = []
    for _, r in recent.iterrows():
        rev = r.get("revenue")
        cfo = r.get("cfo")
        if pd.isna(rev) or float(rev) <= 0 or pd.isna(cfo):
            continue
        t_eff = compute_effective_tax_rate(
            None if pd.isna(r.get("tax_expense")) else float(r["tax_expense"]),
            None if pd.isna(r.get("pretax_income")) else float(r["pretax_income"]),
            market=market,
        )
        gross_int = max(0.0, 0.0 if pd.isna(r.get("interest_expense")) else float(r["interest_expense"]))
        capex_pos = 0.0 if pd.isna(r.get("capex")) else abs(float(r["capex"]))
        fcff_fy = float(cfo) + gross_int * (1.0 - t_eff) - capex_pos
        margins.append(fcff_fy / float(rev))

    if not margins:
        return None, None, 0
    avg_margin = float(np.mean(margins))
    return float(ttm_revenue) * avg_margin, avg_margin, len(margins)


# ---------------------------------------------------------------------------
# Tab 1: Cross-Border Screener & Sector Matrix
# ---------------------------------------------------------------------------
def render_tab_screener(screener: pd.DataFrame) -> None:
    st.subheader("Cross-Border Screener & Sector Matrix")

    c1, c2, c3, c4 = st.columns([1.2, 1.4, 1.5, 1.5])
    with c1:
        markets = st.multiselect(
            "Market",
            options=["US", "IN"],
            default=["US", "IN"],
            key="t1_market",
        )
    with c2:
        template = st.selectbox(
            "Analysis Template",
            options=["CORPORATE_NON_FIN", "FINANCIAL_INSTITUTIONS", "REAL_ESTATE_REIT"],
            index=0,
            key="t1_template",
            help="Templates enforce valid cross-border accounting metrics and quadrant axes.",
        )
    with c3:
        cap_basis = st.radio(
            "Cap Tier Basis",
            options=["Global USD Tier", "Local Market Tier"],
            horizontal=True,
            key="t1_cap_basis",
        )
        cap_tier_col = "global_usd_cap_tier" if cap_basis == "Global USD Tier" else "local_cap_tier"
    with c4:
        cap_tiers = st.multiselect(
            "Cap Tier",
            options=["MEGA_LARGE", "MID", "SMALL"],
            default=["MEGA_LARGE", "MID", "SMALL"],
            key="t1_cap_tiers",
        )

    base = screener[
        screener["market"].isin(markets)
        & (screener["analysis_template"] == template)
        & screener[cap_tier_col].isin(cap_tiers)
    ].copy()

    f1, f2, f3, f4 = st.columns([2.0, 2.0, 1.2, 1.0])
    with f1:
        avail_canon = sorted(base["canonical_sector"].dropna().unique().tolist())
        sel_canon = st.multiselect(
            "Canonical Cross-Border Sector",
            options=avail_canon,
            default=avail_canon,
            key="t1_canon_sector",
        )
    if sel_canon:
        base = base[base["canonical_sector"].isin(sel_canon)]
    with f2:
        avail_native = sorted(base["native_sector"].dropna().unique().tolist())
        sel_native = st.multiselect(
            "Native GICS / NSE Sector",
            options=avail_native,
            default=[],
            placeholder="All native sectors in selection",
            key="t1_native_sector",
        )
    if sel_native:
        base = base[base["native_sector"].isin(sel_native)]
    with f3:
        color_by = st.selectbox(
            "Color Points By",
            options=["market", "canonical_sector"],
            format_func=lambda x: "Market (US / IN)" if x == "market" else "Canonical Sector",
            key="t1_color_by",
        )
    with f4:
        clip_outliers = st.checkbox("Clip Extreme Outliers", value=True, key="t1_clip")

    st.caption(
        f"Showing **{len(base)}** equities "
        f"(US: {(base['market'] == 'US').sum()} | IN: {(base['market'] == 'IN').sum()}) "
        f"under `{template}`."
    )

    fig_quad = build_value_quadrant_chart(
        base,
        template=template,
        cap_tier_col=cap_tier_col,
        color_by=color_by,
        clip_outliers=clip_outliers,
    )
    st.plotly_chart(fig_quad, width="stretch")

    # Sector Median Summary Matrix
    st.markdown("#### Cross-Border Sector Median Summary")
    if not base.empty:
        if template == "CORPORATE_NON_FIN":
            sec_med = (
                base.groupby(["canonical_sector", "market"], as_index=False)
                .agg(
                    equities=("ticker", "count"),
                    median_wacc_pct=("wacc", lambda s: s.median() * 100),
                    median_roic_pct=("roic", lambda s: s.median() * 100),
                    median_spread_pct=("roic_minus_wacc", lambda s: s.median() * 100),
                    median_ev_ebitda=("ev_to_ebitda", "median"),
                    median_pe=("pe_ratio", "median"),
                    median_f_score=("piotroski_f_score", "median"),
                )
                .sort_values(["canonical_sector", "market"])
            )
        elif template == "FINANCIAL_INSTITUTIONS":
            sec_med = (
                base.groupby(["canonical_sector", "market"], as_index=False)
                .agg(
                    equities=("ticker", "count"),
                    median_ke_pct=("cost_of_equity", lambda s: s.median() * 100),
                    median_roe_pct=("bank_roe", lambda s: s.median() * 100),
                    median_roe_ke_pct=("roe_minus_ke", lambda s: s.median() * 100),
                    median_pb=("pb_ratio", "median"),
                    median_roa_pct=("bank_roa", lambda s: s.median() * 100),
                    median_assets_eq=("assets_to_equity", "median"),
                )
                .sort_values(["canonical_sector", "market"])
            )
        else:
            sec_med = (
                base.groupby(["canonical_sector", "market"], as_index=False)
                .agg(
                    equities=("ticker", "count"),
                    median_wacc_pct=("wacc", lambda s: s.median() * 100),
                    median_p_ffo=("price_to_ffo", "median"),
                    median_cfo_yield_pct=("cfo_yield", lambda s: s.median() * 100),
                    median_nd_assets_pct=("net_debt_to_total_assets", lambda s: s.median() * 100),
                    median_pb=("pb_ratio", "median"),
                )
                .sort_values(["canonical_sector", "market"])
            )
        st.dataframe(sec_med.round(2), hide_index=True, width="stretch")

    # Sortable Screener Grid
    st.markdown("#### Screener Grid")
    if base.empty:
        st.info("No equities match the active filters.")
        return

    grid = base.copy()
    grid["mcap_usd_b"] = grid["market_cap_usd"].astype(float) / 1e9
    grid["wacc_pct"] = grid["wacc"] * 100.0
    grid["ke_pct"] = grid["cost_of_equity"] * 100.0

    common_cols = [
        "ticker",
        "company_name",
        "market",
        "canonical_sector",
        "native_sector",
        cap_tier_col,
        "ttm_method",
        "mcap_usd_b",
        "beta_blume",
    ]
    if template == "CORPORATE_NON_FIN":
        grid["roic_pct"] = grid["roic"] * 100.0
        grid["spread_pct"] = grid["roic_minus_wacc"] * 100.0
        grid["rev_dcf_pct"] = grid["implied_5yr_fcf_cagr"] * 100.0
        cols = common_cols + [
            "wacc_pct",
            "roic_pct",
            "spread_pct",
            "ev_to_ebitda",
            "ev_to_fcff",
            "pe_ratio",
            "rev_dcf_pct",
            "piotroski_f_score",
        ]
        sort_col = "spread_pct"
    elif template == "FINANCIAL_INSTITUTIONS":
        grid["roe_pct"] = grid["bank_roe"] * 100.0
        grid["roe_ke_pct"] = grid["roe_minus_ke"] * 100.0
        grid["roa_pct"] = grid["bank_roa"] * 100.0
        grid["net_margin_pct"] = grid["bank_net_margin"] * 100.0
        cols = common_cols + [
            "ke_pct",
            "roe_pct",
            "roe_ke_pct",
            "pb_ratio",
            "roa_pct",
            "assets_to_equity",
            "net_margin_pct",
            "piotroski_f_score",
        ]
        sort_col = "roe_ke_pct"
    else:
        grid["cfo_yield_pct"] = grid["cfo_yield"] * 100.0
        grid["nd_assets_pct"] = grid["net_debt_to_total_assets"] * 100.0
        cols = common_cols + [
            "wacc_pct",
            "price_to_ffo",
            "cfo_yield_pct",
            "nd_assets_pct",
            "reit_interest_coverage",
            "pb_ratio",
            "piotroski_f_score",
        ]
        sort_col = "cfo_yield_pct"

    avail_cols = [c for c in cols if c in grid.columns]
    st.dataframe(
        grid[avail_cols].sort_values(sort_col, ascending=False, na_position="last").round(2),
        hide_index=True,
        width="stretch",
        height=440,
    )


# ---------------------------------------------------------------------------
# Tab 2: Company Deep-Dive & Two-Way FCFF Bridge
# ---------------------------------------------------------------------------
def render_tab_deep_dive(screener: pd.DataFrame) -> None:
    st.subheader("Company Deep-Dive & Two-Way FCFF Bridge")

    sorted_sc = screener.sort_values(["market", "ticker"]).reset_index(drop=True)
    labels = [
        f"{r.ticker} — {r.company_name} ({r.market} | {r.canonical_sector} | {r.analysis_template})"
        for r in sorted_sc.itertuples()
    ]
    default_idx = next((i for i, r in enumerate(sorted_sc.itertuples()) if r.ticker == "MSFT"), 0)

    selected_label = st.selectbox("Select Equity", options=labels, index=default_idx, key="t2_ticker")
    row = sorted_sc.iloc[labels.index(selected_label)]

    sec_id = str(row["security_id"])
    template = str(row["analysis_template"])
    currency = str(row["currency"])
    bench = "^GSPC" if row["market"] == "US" else "^NSEI"

    # Provenance & Key Valuation Ribbon
    m1, m2, m3, m4, m5, m6 = st.columns(6)
    m1.metric("Market Cap (USD)", _fmt_money(row.get("market_cap_usd"), "USD"), f"{row.get('global_usd_cap_tier')}")
    m2.metric("TTM Method", str(row.get("ttm_method", "—")), f"End: {row.get('ttm_period_end_date')}")
    beta_sub = (
        f"Raw {row['beta_raw']:.2f} ({int(row['beta_obs_weeks'])}w vs {bench})"
        if pd.notna(row.get("beta_raw")) and pd.notna(row.get("beta_obs_weeks"))
        else f"Empirical vs {bench}"
    )
    m3.metric("Blume Beta (2Y Wkly)", _fmt_mult(row.get("beta_blume"), suffix=""), beta_sub)

    if template == "CORPORATE_NON_FIN":
        m4.metric("ROIC − WACC", _fmt_pct(row.get("roic_minus_wacc")), f"WACC {_fmt_pct(row.get('wacc'))}")
        m5.metric("EV / EBITDA", _fmt_mult(row.get("ev_to_ebitda")), f"P/E {_fmt_mult(row.get('pe_ratio'))}")
    elif template == "FINANCIAL_INSTITUTIONS":
        m4.metric("ROE − Ke Spread", _fmt_pct(row.get("roe_minus_ke")), f"Ke {_fmt_pct(row.get('cost_of_equity'))}")
        m5.metric("Price / Book", _fmt_mult(row.get("pb_ratio")), f"Assets/Eq {_fmt_mult(row.get('assets_to_equity'))}")
    else:
        m4.metric("Price / FFO Proxy", _fmt_mult(row.get("price_to_ffo")), f"CFO Yield {_fmt_pct(row.get('cfo_yield'))}")
        m5.metric("Net Debt / Assets", _fmt_pct(row.get("net_debt_to_total_assets")), f"P/B {_fmt_mult(row.get('pb_ratio'))}")

    f_max = int(row["piotroski_max_score"]) if pd.notna(row.get("piotroski_max_score")) else 9
    f_val = int(row["piotroski_f_score"]) if pd.notna(row.get("piotroski_f_score")) else 0
    m6.metric("Piotroski F-Score", f"{f_val} / {f_max}", f"Template: {template}")

    # Multi-Year Historical Trajectory (clustered query on equity_core.fact_financials_canonical)
    hist_df = load_company_history(sec_id)
    st.plotly_chart(build_company_trend_chart(hist_df, template, currency), width="stretch")

    # Template-Adaptive Analytical Middle Section
    if template == "CORPORATE_NON_FIN":
        col_left, col_right = st.columns([1.25, 1.0])
        with col_left:
            st.plotly_chart(build_fcff_waterfall_chart(row, currency), width="stretch")
            nwc_df = pd.DataFrame(
                [
                    {
                        "Component": "Δ Receivables (+ uses cash)",
                        f"Amount ({currency})": _fmt_money(row.get("delta_receivables"), currency),
                    },
                    {
                        "Component": "Δ Inventory (+ uses cash)",
                        f"Amount ({currency})": _fmt_money(row.get("delta_inventory"), currency),
                    },
                    {
                        "Component": "Δ Payables (+ generates cash)",
                        f"Amount ({currency})": _fmt_money(row.get("delta_payables"), currency),
                    },
                    {
                        "Component": "Net Non-Cash ΔNWC (ΔRec + ΔInv − ΔPay)",
                        f"Amount ({currency})": _fmt_money(row.get("delta_nwc"), currency),
                    },
                    {
                        "Component": "Cash Conversion (CFO / EBITDA | FCFF / NOPAT)",
                        f"Amount ({currency})": (
                            f"{_fmt_pct(row.get('cfo_to_ebitda'))} | {_fmt_pct(row.get('fcff_to_nopat'))}"
                        ),
                    },
                ]
            )
            st.dataframe(nwc_df, hide_index=True, width="stretch")

        with col_right:
            st.plotly_chart(build_dupont_trend_chart(hist_df), width="stretch")
            dp_df = pd.DataFrame(
                [
                    {"5-Factor DuPont Driver": "1. Tax Burden (NI / EBT)", "TTM Value": _fmt_mult(row.get("tax_burden"))},
                    {"5-Factor DuPont Driver": "2. Interest Burden (EBT / EBIT)", "TTM Value": _fmt_mult(row.get("interest_burden"))},
                    {"5-Factor DuPont Driver": "3. EBIT Margin (EBIT / Revenue)", "TTM Value": _fmt_pct(row.get("ebit_margin"))},
                    {"5-Factor DuPont Driver": "4. Asset Turnover (Rev / Avg Assets)", "TTM Value": _fmt_mult(row.get("asset_turnover"))},
                    {"5-Factor DuPont Driver": "5. Financial Leverage (Avg Assets / Avg Eq)", "TTM Value": _fmt_mult(row.get("financial_leverage"))},
                    {"5-Factor DuPont Driver": "Product Identity (== ROE)", "TTM Value": f"{_fmt_pct(row.get('dupont_roe_product'))} (Direct: {_fmt_pct(row.get('roe'))})"},
                    {"5-Factor DuPont Driver": "Sloan Accruals Ratio ((NI − CFO) / Avg Assets)", "TTM Value": _fmt_pct(row.get("sloan_accruals_ratio"))},
                ]
            )
            st.dataframe(dp_df, hide_index=True, width="stretch")

    elif template == "FINANCIAL_INSTITUTIONS":
        st.info(
            "**Template Gating (`FINANCIAL_INSTITUTIONS`):** Corporate `EV/EBITDA`, `CapEx`, "
            "`ΔNWC`, and operating `ROIC` are explicitly suppressed in Layer 2 because deposits "
            "and funding liabilities are operating inputs for financial institutions."
        )
        b1, b2 = st.columns(2)
        with b1:
            bank_tbl = pd.DataFrame(
                [
                    {"Bank Metric": "Return on Equity (ROE)", "Value": _fmt_pct(row.get("bank_roe"))},
                    {"Bank Metric": "Cost of Equity (Ke, CAPM Blume Beta)", "Value": _fmt_pct(row.get("cost_of_equity"))},
                    {"Bank Metric": "Economic Equity Spread (ROE − Ke)", "Value": _fmt_pct(row.get("roe_minus_ke"))},
                    {"Bank Metric": "Return on Assets (ROA)", "Value": _fmt_pct(row.get("bank_roa"))},
                    {"Bank Metric": "Assets / Parent Equity (Leverage)", "Value": _fmt_mult(row.get("assets_to_equity"))},
                    {"Bank Metric": "Net Margin (NI / Revenue)", "Value": _fmt_pct(row.get("bank_net_margin"))},
                    {"Bank Metric": "Price / Book (P/B)", "Value": _fmt_mult(row.get("pb_ratio"))},
                    {"Bank Metric": "Price / Earnings (P/E)", "Value": _fmt_mult(row.get("pe_ratio"))},
                ]
            )
            st.dataframe(bank_tbl, hide_index=True, width="stretch")
        with b2:
            st.plotly_chart(build_dupont_trend_chart(hist_df), width="stretch")

    else:
        st.info(
            "**Template Gating (`REAL_ESTATE_REIT`):** Evaluated via Funds From Operations proxy "
            "(`Net Income + D&A`), `Price/FFO`, `CFO Yield`, and balance-sheet leverage rather than "
            "industrial `EV/EBITDA` or operating `ΔNWC`."
        )
        r1, r2 = st.columns(2)
        with r1:
            reit_tbl = pd.DataFrame(
                [
                    {"REIT / Realty Metric": "FFO Proxy (Net Income + D&A)", "Value": _fmt_money(row.get("ffo_proxy"), currency)},
                    {"REIT / Realty Metric": "Price / FFO", "Value": _fmt_mult(row.get("price_to_ffo"))},
                    {"REIT / Realty Metric": "Operating Cash Flow Yield (CFO / Mkt Cap)", "Value": _fmt_pct(row.get("cfo_yield"))},
                    {"REIT / Realty Metric": "Net Debt / Total Assets", "Value": _fmt_pct(row.get("net_debt_to_total_assets"))},
                    {"REIT / Realty Metric": "Interest Coverage (EBIT / Gross Interest)", "Value": _fmt_mult(row.get("reit_interest_coverage"))},
                    {"REIT / Realty Metric": "Price / Book (P/B)", "Value": _fmt_mult(row.get("pb_ratio"))},
                    {"REIT / Realty Metric": "WACC (Country-Adjusted)", "Value": _fmt_pct(row.get("wacc"))},
                ]
            )
            st.dataframe(reit_tbl, hide_index=True, width="stretch")
        with r2:
            st.plotly_chart(build_dupont_trend_chart(hist_df), width="stretch")

    # Piotroski F-Score 9-Point Checklist
    st.markdown(f"#### Piotroski F-Score Checklist ({f_val} / {f_max})")
    checks = [
        ("Profitability", "Positive ROA (ROA > 0)", row.get("f_roa"), True),
        ("Profitability", "Positive Operating Cash Flow (CFO > 0)", row.get("f_cfo"), True),
        ("Profitability", "Improving ROA (ΔROA > 0)", row.get("f_delta_roa"), True),
        ("Profitability", "Cash Earnings Quality (CFO > Net Income)", row.get("f_accrual"), True),
        ("Leverage & Liquidity", "Lower Long-Term Debt / Assets YoY", row.get("f_delta_leverage"), True),
        ("Leverage & Liquidity", "Higher Current Ratio YoY", row.get("f_delta_liquidity"), template != "FINANCIAL_INSTITUTIONS"),
        ("Leverage & Liquidity", "No Share Dilution (ΔShares <= +1%)", row.get("f_no_dilution"), True),
        ("Operating Efficiency", "Higher Gross Margin YoY", row.get("f_delta_gross_margin"), template != "FINANCIAL_INSTITUTIONS"),
        ("Operating Efficiency", "Higher Asset Turnover YoY", row.get("f_delta_asset_turnover"), True),
    ]
    f_rows = [
        {
            "Pillar": pillar,
            "Signal": desc,
            "Status": ("N/A (Bank Gated)" if not applicable else ("PASS (1)" if val == 1 else "FAIL (0)")),
        }
        for pillar, desc, val, applicable in checks
    ]
    st.dataframe(pd.DataFrame(f_rows), hide_index=True, width="stretch")


# ---------------------------------------------------------------------------
# Tab 3: Peer Comparison & Interactive Valuation / Reverse-DCF Lab
# ---------------------------------------------------------------------------
def render_tab_peers_and_dcf(screener: pd.DataFrame) -> None:
    st.subheader("Cross-Border Peer Comparison")

    all_tickers = sorted(screener["ticker"].dropna().unique().tolist())

    # Quick cross-border peer presets
    p1, p2, p3, p4 = st.columns([1.2, 1.2, 1.2, 1.4])
    if "t3_peers" not in st.session_state:
        st.session_state["t3_peers"] = [t for t in ["MSFT", "TCS.NS", "INFY.NS", "ORCL"] if t in all_tickers]

    with p1:
        if st.button("Preset: IT (MSFT vs TCS.NS)", width="stretch"):
            st.session_state["t3_peers"] = [t for t in ["MSFT", "TCS.NS", "INFY.NS", "ORCL"] if t in all_tickers]
    with p2:
        if st.button("Preset: Banks (JPM vs HDFCBANK.NS)", width="stretch"):
            st.session_state["t3_peers"] = [t for t in ["JPM", "HDFCBANK.NS", "ICICIBANK.NS", "BAC"] if t in all_tickers]
    with p3:
        if st.button("Preset: Realty (PLD vs DLF.NS)", width="stretch"):
            st.session_state["t3_peers"] = [t for t in ["PLD", "DLF.NS", "GODREJPROP.NS", "AMT"] if t in all_tickers]
    with p4:
        currency_mode = st.radio(
            "Scale Currency",
            options=["USD-Normalized", "Local Currency"],
            horizontal=True,
            key="t3_currency_mode",
        )

    sel_peers = st.multiselect(
        "Select up to 6 Cross-Border Peers",
        options=all_tickers,
        max_selections=6,
        key="t3_peers",
    )

    if sel_peers:
        peers_df = screener[screener["ticker"].isin(sel_peers)].copy()
        peers_df["__order"] = peers_df["ticker"].map({t: i for i, t in enumerate(sel_peers)})
        peers_df = peers_df.sort_values("__order").drop(columns=["__order"])

        st.plotly_chart(build_peer_comparison_chart(peers_df), width="stretch")

        comp_rows = []
        for _, r in peers_df.iterrows():
            fx = float(r["usdinr_rate"]) if pd.notna(r.get("usdinr_rate")) and float(r["usdinr_rate"]) > 0 else 90.0
            div = fx if (currency_mode == "USD-Normalized" and r["market"] == "IN") else 1.0
            disp_ccy = "USD" if currency_mode == "USD-Normalized" else str(r["currency"])
            comp_rows.append(
                {
                    "Ticker": r["ticker"],
                    "Market": r["market"],
                    "Template": r["analysis_template"],
                    "TTM Method": r["ttm_method"],
                    f"Mkt Cap ({disp_ccy})": _fmt_money(
                        None if pd.isna(r.get("market_cap_local")) else float(r["market_cap_local"]) / div, disp_ccy
                    ),
                    f"Revenue ({disp_ccy})": _fmt_money(
                        None if pd.isna(r.get("revenue")) else float(r["revenue"]) / div, disp_ccy
                    ),
                    f"Net Income ({disp_ccy})": _fmt_money(
                        None if pd.isna(r.get("net_income")) else float(r["net_income"]) / div, disp_ccy
                    ),
                    "Blume Beta": _fmt_mult(r.get("beta_blume"), suffix=""),
                    "WACC": _fmt_pct(r.get("wacc")),
                    "ROIC": _fmt_pct(r.get("roic")),
                    "ROIC − WACC": _fmt_pct(r.get("roic_minus_wacc")),
                    "ROE − Ke": _fmt_pct(r.get("roe_minus_ke")),
                    "EV/EBITDA": _fmt_mult(r.get("ev_to_ebitda")),
                    "P/B": _fmt_mult(r.get("pb_ratio")),
                    "P/FFO": _fmt_mult(r.get("price_to_ffo")),
                    "F-Score": int(r["piotroski_f_score"]) if pd.notna(r.get("piotroski_f_score")) else None,
                }
            )
        st.dataframe(pd.DataFrame(comp_rows), hide_index=True, width="stretch")

    # ------------------------------------------------------------------
    # Interactive 2-Stage FCFF DCF & Reverse-DCF Lab (CORPORATE_NON_FIN)
    # ------------------------------------------------------------------
    st.divider()
    st.subheader("Interactive 2-Stage FCFF DCF & Reverse-DCF Lab")
    st.caption(
        "Scoped strictly to `CORPORATE_NON_FIN`. Switch Base FCFF between **Latest TTM FCFF** "
        "and **3-Year Normalized FCFF Margin** to evaluate heavy-CapEx investment cycles (e.g., MSFT) fairly."
    )

    corp_df = (
        screener[
            (screener["analysis_template"] == "CORPORATE_NON_FIN")
            & screener["enterprise_value"].notna()
            & (screener["enterprise_value"] > 0)
        ]
        .sort_values(["market", "ticker"])
        .reset_index(drop=True)
    )
    if corp_df.empty:
        st.warning("No corporate equities with valid Enterprise Value available.")
        return

    corp_labels = [f"{r.ticker} — {r.company_name} ({r.market})" for r in corp_df.itertuples()]
    msft_idx = next((i for i, r in enumerate(corp_df.itertuples()) if r.ticker == "MSFT"), 0)

    l1, l2 = st.columns([1.4, 1.6])
    with l1:
        dcf_label = st.selectbox("Target Corporate Equity", options=corp_labels, index=msft_idx, key="t3_dcf_ticker")
    target = corp_df.iloc[corp_labels.index(dcf_label)]

    with l2:
        base_source = st.radio(
            "Base FCFF Source",
            options=["Latest TTM FCFF", "3-Year Normalized FCFF Margin"],
            horizontal=True,
            key="t3_fcff_source",
        )

    sec_id = str(target["security_id"])
    market = str(target["market"])
    currency = str(target["currency"])
    current_ev = float(target["enterprise_value"])
    ttm_fcff = None if pd.isna(target.get("fcff_cfo")) else float(target["fcff_cfo"])
    ttm_rev = None if pd.isna(target.get("revenue")) else float(target["revenue"])

    fy_hist = load_peer_fy_histories((sec_id,))
    norm_fcff, norm_margin, norm_yrs = _compute_3y_normalized_fcff(fy_hist, ttm_rev, market)

    if base_source == "3-Year Normalized FCFF Margin" and norm_fcff is not None:
        base_fcff = norm_fcff
        source_note = f"{norm_yrs}Y Avg FCFF Margin ({norm_margin*100:.1f}%) × TTM Revenue"
    else:
        base_fcff = ttm_fcff
        source_note = "Latest TTM FCFF (CFO + Int(1−t) − CapEx)"

    default_wacc = float(target["wacc"]) * 100.0 if pd.notna(target.get("wacc")) else (9.5 if market == "US" else 12.5)
    default_wacc = float(np.clip(default_wacc, 5.0, 22.0))
    default_tg = DEFAULT_TERMINAL_G.get(market, 0.025) * 100.0
    default_tg = min(default_tg, default_wacc - 1.5)

    s1, s2, s3 = st.columns(3)
    with s1:
        wacc_pct = st.slider(
            "WACC (%)",
            min_value=5.0,
            max_value=22.0,
            value=round(default_wacc, 2),
            step=0.25,
            key=f"wacc_{sec_id}",
        )
    with s2:
        tg_max = max(1.0, round(wacc_pct - 1.0, 2))
        tg_pct = st.slider(
            "Terminal Growth Rate (%)",
            min_value=0.5,
            max_value=tg_max,
            value=min(round(default_tg, 2), tg_max),
            step=0.25,
            key=f"tg_{sec_id}",
        )
    with s3:
        fwd_g_pct = st.slider(
            "Forward 5-Yr FCF Growth Assumption (%)",
            min_value=-15.0,
            max_value=45.0,
            value=12.0 if market == "IN" else 10.0,
            step=0.5,
            key=f"fwdg_{sec_id}",
        )

    wacc_dec = wacc_pct / 100.0
    tg_dec = tg_pct / 100.0
    fwd_g_dec = fwd_g_pct / 100.0

    if base_fcff is None or base_fcff <= 0:
        st.warning(
            f"Base FCFF is non-positive ({_fmt_money(base_fcff, currency)}) under `{base_source}`. "
            "Switch to **3-Year Normalized FCFF Margin** or choose a positive-FCFF company."
        )
        return

    implied_cagr = solve_reverse_dcf_cagr(current_ev, base_fcff, wacc_dec, tg_dec, horizon=5)
    dcf_ev = compute_two_stage_dcf(base_fcff, fwd_g_dec, wacc_dec, tg_dec, horizon=5)
    upside_pct = ((dcf_ev / current_ev) - 1.0) * 100.0

    k1, k2, k3, k4 = st.columns(4)
    k1.metric(f"Current Enterprise Value ({currency})", _fmt_money(current_ev, currency), f"Price Date: {target.get('price_date')}")
    k2.metric(f"Base FCFF Used ({currency})", _fmt_money(base_fcff, currency), source_note)
    k3.metric(
        "Reverse-DCF Implied 5Y FCF CAGR",
        f"{implied_cagr * 100:.2f}%" if implied_cagr is not None else "Out of Bounds",
        f"Solved via Brentq @ WACC {wacc_pct:.2f}% / g {tg_pct:.2f}%",
    )
    k4.metric(
        f"Forward DCF Implied EV (@ {fwd_g_pct:.1f}% CAGR)",
        _fmt_money(dcf_ev, currency),
        f"{upside_pct:+.1f}% vs. Current EV",
    )

    fig_heat = build_dcf_sensitivity_heatmap(
        base_fcff=base_fcff,
        growth_5yr=fwd_g_dec,
        wacc_center=wacc_dec,
        term_g_center=tg_dec,
        current_ev=current_ev,
        currency=currency,
    )
    st.plotly_chart(fig_heat, width="stretch")


# ---------------------------------------------------------------------------
# Tab 4: Warehouse Health, DQ Audit & Power BI Lineage
# ---------------------------------------------------------------------------
def render_tab_health(snapshot: dict[str, pd.DataFrame], health: dict) -> None:
    st.subheader("Warehouse Health, DQ Audit & Power BI Lineage")
    settings = RuntimeSettings()

    run_log = health["run_log"]
    dq_summary = health["dq_summary"]
    dq_exc = health["dq_exceptions"]
    freshness = health["freshness"]
    row_counts = health["row_counts"]

    # Top Operational KPI Strip
    k1, k2, k3, k4, k5 = st.columns(5)
    if not run_log.empty:
        lr = run_log.iloc[0]
        k1.metric("Latest ETL Status", str(lr["status"]), f"Mode: {lr['mode']}")
        k2.metric("Latest Run Duration", f"{float(lr['duration_sec']):.1f}s", f"US {int(lr['us_tickers_ok'])} / IN {int(lr['in_tickers_ok'])}")
    else:
        k1.metric("Latest ETL Status", "—")
        k2.metric("Latest Run Duration", "—")

    if not dq_summary.empty:
        bs_row = dq_summary[dq_summary["rule_name"] == "bs_identity_check"]
        bs_rate = f"{float(bs_row.iloc[0]['pass_rate_pct']):.2f}%" if not bs_row.empty else "—"
        tot_checks = int(dq_summary["total_checks"].sum())
        tot_pass = int(dq_summary["passed_checks"].sum())
        k3.metric("BS Identity Pass Rate (<=1%)", bs_rate, f"Overall: {tot_pass}/{tot_checks} ({100*tot_pass/max(tot_checks,1):.2f}%)")
    else:
        k3.metric("BS Identity Pass Rate (<=1%)", "—")

    if not freshness.empty:
        fr = freshness.iloc[0]
        k4.metric("Latest Price / Filing Date", str(fr.get("latest_price_date", "—")), f"Filing: {fr.get('latest_filing_date', '—')}")
        k5.metric(
            "Backfill / Fallback Rows",
            f"{int(fr.get('backfill_rows', 0))} / {int(fr.get('us_fallback_rows', 0))}",
            f"FX: {fr.get('latest_fx_date', '—')} | Rf: {fr.get('latest_us_rf_date', '—')}",
        )

    c_left, c_right = st.columns([1.15, 1.0])
    with c_left:
        st.markdown("#### Live BigQuery Row Counts (`equity_core`, `equity_marts`, `equity_raw`)")
        st.dataframe(row_counts, hide_index=True, width="stretch")

        st.markdown("#### Automated DQ Rule Pass Rates (Latest Run)")
        st.dataframe(dq_summary, hide_index=True, width="stretch")

    with c_right:
        st.plotly_chart(build_ttm_coverage_chart(snapshot["mart_ttm"]), width="stretch")
        ttm_tbl = (
            snapshot["mart_ttm"]
            .groupby(["market", "ttm_method"], as_index=False)
            .size()
            .rename(columns={"size": "equities"})
        )
        st.dataframe(ttm_tbl, hide_index=True, width="stretch")

    st.markdown("#### Quarantined DQ Exceptions (Latest Run)")
    if dq_exc.empty:
        st.success("Zero DQ exceptions in the latest ETL run.")
    else:
        st.dataframe(dq_exc, hide_index=True, width="stretch", height=260)

    st.markdown("#### Recent ETL Run History (`equity_raw.etl_run_log`)")
    st.dataframe(run_log, hide_index=True, width="stretch")

    # Lineage Cards: Power BI Star-Schema + Priority-1 Manual Backfill Adapter
    st.divider()
    pbi_col, bf_col = st.columns(2)
    with pbi_col:
        st.markdown("#### Power BI Desktop Star-Schema Connection Card")
        st.info(
            f"**BigQuery Project:** `{settings.gcp_project_id}` (`location = {settings.bq_location}`)\n\n"
            "Connect via **Power BI Desktop → Get Data → Google BigQuery** and import these "
            "standard materialized tables with **zero Power Query remodeling** (BigQuery Materialized "
            "Views are intentionally avoided):"
        )
        pbi_schema = pd.DataFrame(
            [
                {"Role": "Dimension", "BigQuery Table": "equity_core.dim_security", "Join Key": "security_id (PK), canonical_sector (FK)", "Relationship": "1 → * to all mart_*"},
                {"Role": "Dimension", "BigQuery Table": "equity_core.dim_sector_map", "Join Key": "canonical_sector", "Relationship": "1 → * sector slicer bridge"},
                {"Role": "Fact Mart", "BigQuery Table": "equity_marts.mart_ttm_financials", "Join Key": "security_id (FK)", "Relationship": "* → 1 dim_security"},
                {"Role": "Fact Mart", "BigQuery Table": "equity_marts.mart_fcff_reconciliation", "Join Key": "security_id (FK)", "Relationship": "* → 1 dim_security"},
                {"Role": "Fact Mart", "BigQuery Table": "equity_marts.mart_quality_dupont", "Join Key": "security_id (FK)", "Relationship": "* → 1 dim_security"},
                {"Role": "Fact Mart", "BigQuery Table": "equity_marts.mart_cross_border_valuation", "Join Key": "security_id (FK)", "Relationship": "* → 1 dim_security"},
            ]
        )
        st.dataframe(pbi_schema, hide_index=True, width="stretch")

    with bf_col:
        st.markdown("#### Pluggable India Historical Backfill Adapter (`src/backfill.py`)")
        st.markdown(
            """
            Yahoo Finance exposes a rolling 4–5 year window for Indian `.NS` equities.
            While BigQuery `MERGE` is **accumulate-only** (older periods never disappear),
            you can enrich 10-year history anytime with zero SQL changes:

            1. Export historical annual/quarterly statements (Screener.in, CMIE Prowess, or MCA XBRL)
               to `.csv` or `.parquet` containing `ticker`, `period_end_date`, `period_type` (`FY`/`Q1`–`Q4`),
               and canonical primitive columns (`revenue`, `ebit`, `cfo`, `capex`, `total_assets`, etc.).
            2. Place files in `data/backfill/` (or set `BACKFILL_DIR`).
            3. Run `python -m src.etl_pipeline`: `src/backfill.py` normalizes `capex >= 0` and tags rows
               with **`source_priority = 1`** (`> yfinance = 2`), automatically overriding lower-priority
               overlapping periods and refreshing all four `equity_marts.mart_*` tables.
            """
        )


# ---------------------------------------------------------------------------
# Tab 5: Global Macro ETFs (Read-Only `signals_market.v1_etf_universe`)
# ---------------------------------------------------------------------------
def render_tab_global_etfs(etf_df: pd.DataFrame) -> None:
    st.subheader("Global Macro ETFs — Cross-Asset Comparison")
    st.caption(
        "Read-only Gold lane (`an8rok-labs.signals_market.v1_etf_universe`) covering 28 liquid US-listed Core ETFs "
        "across Equities (all 13 `signals_macro` regions), Fixed Income & Rates, and Real Assets."
    )

    if etf_df.empty:
        st.info(
            "No rows found in `signals_market.v1_etf_universe`. "
            "Run `python -m src.etf_pipeline` to populate the Global Macro ETF lane."
        )
        return

    f1, f2 = st.columns([1.2, 2.0])
    avail_classes = sorted(etf_df["asset_class"].dropna().unique().tolist())
    with f1:
        sel_classes = st.multiselect(
            "Asset Class",
            options=avail_classes,
            default=avail_classes,
            key="t5_etf_asset_class",
        )

    filtered = etf_df[etf_df["asset_class"].isin(sel_classes)].copy() if sel_classes else etf_df.iloc[0:0].copy()
    avail_regions = sorted(filtered["region_code"].dropna().unique().tolist())
    with f2:
        sel_regions = st.multiselect(
            "Macro Region Code (`signals_macro` aligned)",
            options=avail_regions,
            default=[],
            placeholder="All regions in selected asset classes",
            key="t5_etf_region",
        )
    if sel_regions:
        filtered = filtered[filtered["region_code"].isin(sel_regions)]

    # Summary KPI strip
    k1, k2, k3, k4 = st.columns(4)
    as_of_val = str(filtered["as_of_date"].dropna().iloc[0]) if not filtered.empty and filtered["as_of_date"].notna().any() else "—"
    med_ret1y = filtered["return_1y"].median() if not filtered.empty else np.nan
    med_er = filtered["expense_ratio"].median() if not filtered.empty else np.nan
    dq_ok = int(filtered["dq_passed"].sum()) if not filtered.empty and "dq_passed" in filtered.columns else 0

    k1.metric("ETFs Displayed", f"{len(filtered)} / {len(etf_df)}", f"As-Of: {as_of_val}")
    k2.metric("Median 1Y Return", _fmt_pct(med_ret1y), "Dividend-Adjusted")
    k3.metric("Median Expense Ratio", f"{med_er * 10000:.1f} bps" if pd.notna(med_er) else "—", _fmt_pct(med_er))
    k4.metric("DQ Passed", f"{dq_ok} / {len(filtered)}", "Valid adj_close, >=252d, ER")

    # Risk vs. Return Scatter Plot
    st.plotly_chart(build_etf_risk_return_chart(filtered), width="stretch")

    # Sortable Comparison Table (numeric columns for accurate sorting)
    st.markdown("#### Cross-Asset Comparison Table")
    if filtered.empty:
        st.info("No ETFs match the active filters.")
        return

    tbl = pd.DataFrame(
        {
            "Ticker": filtered["ticker"],
            "Name": filtered["name"],
            "Asset Class": filtered["asset_class"],
            "Sub-Class": filtered["sub_class"],
            "Region": filtered["region_code"],
            "Blume Beta": filtered["beta_blume"],
            "10Y Rate Beta": filtered["rate_beta_10y"],
            "1Y Return (%)": filtered["return_1y"] * 100.0,
            "3Y CAGR (%)": filtered["return_3y_cagr"] * 100.0,
            "Vol 252d (%)": filtered["vol_252d"] * 100.0,
            "Sharpe (1Y)": filtered["sharpe_1y"],
            "Max DD 1Y (%)": filtered["max_drawdown_1y"] * 100.0,
            "Max DD 3Y (%)": filtered["max_drawdown_3y"] * 100.0,
            "Exp Ratio (%)": filtered["expense_ratio"] * 100.0,
            "P/E": filtered["pe_ratio"],
            "P/B": filtered["pb_ratio"],
            "Yield (%)": filtered["dividend_yield"] * 100.0,
            "AUM ($B)": filtered["aum_usd"] / 1e9,
            "Top Sector": filtered["top_sector"],
            "IG Bond (%)": filtered["ig_bond_pct"] * 100.0,
        }
    ).sort_values(["Asset Class", "1Y Return (%)"], ascending=[True, False], na_position="last")

    st.dataframe(
        tbl,
        hide_index=True,
        width="stretch",
        height=480,
        column_config={
            "Blume Beta": st.column_config.NumberColumn(format="%.2f"),
            "10Y Rate Beta": st.column_config.NumberColumn(format="%.2f"),
            "1Y Return (%)": st.column_config.NumberColumn(format="%.2f%%"),
            "3Y CAGR (%)": st.column_config.NumberColumn(format="%.2f%%"),
            "Vol 252d (%)": st.column_config.NumberColumn(format="%.2f%%"),
            "Sharpe (1Y)": st.column_config.NumberColumn(format="%.2f"),
            "Max DD 1Y (%)": st.column_config.NumberColumn(format="%.2f%%"),
            "Max DD 3Y (%)": st.column_config.NumberColumn(format="%.2f%%"),
            "Exp Ratio (%)": st.column_config.NumberColumn(format="%.3f%%"),
            "P/E": st.column_config.NumberColumn(format="%.2f"),
            "P/B": st.column_config.NumberColumn(format="%.2f"),
            "Yield (%)": st.column_config.NumberColumn(format="%.2f%%"),
            "AUM ($B)": st.column_config.NumberColumn(format="$%.1fB"),
            "IG Bond (%)": st.column_config.NumberColumn(format="%.1f%%"),
        },
    )


POWERBI_DASHBOARD_URL = (
    "https://app.powerbi.com/view?r="
    "eyJrIjoiMjdjNTZkYTUtNTFlOC00MmQ0LWIyZjctOGVkZTMyNzY2MmQ4IiwidCI6ImE3Mzc4Zjk2LTExZjUtNDQwMC04NWI3LTg4MjAzNmEwN2E4NiJ9"
)


# ---------------------------------------------------------------------------
# App Entrypoint
# ---------------------------------------------------------------------------
def main() -> None:
    header_left, header_right = st.columns([4, 1], vertical_alignment="center")
    with header_left:
        st.title("Cross-Border Equity Fundamentals Warehouse & Research Workbench")
    with header_right:
        st.link_button(
            "Open Power BI Dashboard ↗",
            POWERBI_DASHBOARD_URL,
            type="primary",
            use_container_width=True,
        )
    st.caption(
        "US (SEC EDGAR XBRL) & India NSE (`.NS`) | Two-Layer Google BigQuery Architecture (`an8rok-labs`) | "
        "Template-Gated Valuation, Two-Way FCFF & Empirical Blume Beta"
    )

    with st.spinner("Loading cached BigQuery Layer 2 marts..."):
        snapshot = load_warehouse_snapshot()
        screener = snapshot["screener"]

    if screener.empty:
        st.error("No rows found in `equity_marts.mart_cross_border_valuation`. Run `python -m src.etl_pipeline` first.")
        return

    # Global Macro KPI Strip
    us_cnt = int((screener["market"] == "US").sum())
    in_cnt = int((screener["market"] == "IN").sum())
    fx_val = screener["usdinr_rate"].dropna().iloc[0] if screener["usdinr_rate"].notna().any() else np.nan
    rf_us = screener.loc[screener["market"] == "US", "risk_free_rate"].dropna()
    rf_in = screener.loc[screener["market"] == "IN", "risk_free_rate"].dropna()

    g1, g2, g3, g4, g5 = st.columns(5)
    g1.metric("Active Universe", f"{len(screener)} Equities", f"US: {us_cnt} | India .NS: {in_cnt}")
    g2.metric("Canonical Sectors", f"{screener['canonical_sector'].nunique()} / 11", "GICS ↔ NSE Crosswalk")
    g3.metric("USD / INR Spot", f"₹{fx_val:.2f}" if pd.notna(fx_val) else "—", "USDINR=X")
    g4.metric("US 10Y Risk-Free (DGS10)", _fmt_pct(rf_us.iloc[0] if not rf_us.empty else None), "ERP: 4.50%")
    g5.metric("India 10Y Risk-Free", _fmt_pct(rf_in.iloc[0] if not rf_in.empty else None), "ERP: 6.25%")

    tab1, tab2, tab3, tab4, tab5 = st.tabs(
        [
            "1. Cross-Border Screener & Sector Matrix",
            "2. Company Deep-Dive & FCFF Bridge",
            "3. Peer Comparison & Reverse-DCF Lab",
            "4. Warehouse Health, DQ & Power BI",
            "5. Global Macro ETFs",
        ]
    )

    with tab1:
        render_tab_screener(screener)
    with tab2:
        render_tab_deep_dive(screener)
    with tab3:
        render_tab_peers_and_dcf(screener)
    with tab4:
        health = load_warehouse_health()
        render_tab_health(snapshot, health)
    with tab5:
        try:
            etf_df = load_etf_universe()
        except Exception as exc:  # noqa: BLE001
            st.warning(f"Unable to load `signals_market.v1_etf_universe`: {exc}")
            etf_df = pd.DataFrame()
        render_tab_global_etfs(etf_df)


if __name__ == "__main__":
    main()
