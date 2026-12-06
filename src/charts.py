"""Reusable Plotly chart factories for the 4-Tab Equity Research Workbench."""

from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd
import plotly.express as px
import plotly.graph_objects as go
from plotly.subplots import make_subplots

from src.valuation import compute_effective_tax_rate, compute_two_stage_dcf

MARKET_COLORS = {"US": "#2563EB", "IN": "#EA580C"}
PALETTE = {
    "primary": "#2563EB",
    "secondary": "#0EA5E9",
    "accent": "#EA580C",
    "positive": "#16A34A",
    "negative": "#DC2626",
    "neutral": "#64748B",
    "total": "#1E293B",
}


def _currency_scale(values: pd.Series | list[float], currency: str) -> tuple[float, str]:
    """Choose a clean human-readable scale factor (B or M) for chart labels."""
    arr = np.asarray([v for v in values if v is not None and np.isfinite(v)], dtype=float)
    max_abs = float(np.max(np.abs(arr))) if len(arr) else 0.0
    sym = "$" if currency == "USD" else "₹"
    if max_abs >= 1e9:
        return 1e9, f"{sym}B"
    if max_abs >= 1e6:
        return 1e6, f"{sym}M"
    return 1.0, sym


def _apply_clean_layout(fig: go.Figure, title: str, height: int = 440) -> go.Figure:
    fig.update_layout(
        title=dict(text=title, font=dict(size=15)),
        height=height,
        margin=dict(l=48, r=28, t=54, b=46),
        legend=dict(orientation="h", yanchor="bottom", y=1.02, xanchor="right", x=1.0),
        hovermode="closest",
        template="plotly_white",
    )
    return fig


# ---------------------------------------------------------------------------
# Tab 1: Value Creation vs. Valuation Quadrant Scatter
# ---------------------------------------------------------------------------
def build_value_quadrant_chart(
    df: pd.DataFrame,
    template: str,
    cap_tier_col: str = "global_usd_cap_tier",
    color_by: str = "market",
    clip_outliers: bool = True,
) -> go.Figure:
    """Build template-adapted Value Creation vs. Valuation scatter across US & India."""
    if template == "CORPORATE_NON_FIN":
        x_col, y_col = "roic_minus_wacc", "ev_to_ebitda"
        x_label, y_label = "ROIC − WACC Spread (%)", "EV / EBITDA (x)"
        x_scale, zero_ref = 100.0, 0.0
        title = "Corporate Value Creation vs. Valuation (ROIC − WACC vs. EV/EBITDA)"
        x_clip, y_clip = (-30.0, 60.0), (0.0, 50.0)
    elif template == "FINANCIAL_INSTITUTIONS":
        x_col, y_col = "roe_minus_ke", "pb_ratio"
        x_label, y_label = "ROE − Cost of Equity Spread (%)", "Price / Book (x)"
        x_scale, zero_ref = 100.0, 0.0
        title = "Financial Institutions: ROE − Ke Spread vs. Price / Book"
        x_clip, y_clip = (-20.0, 30.0), (0.0, 8.0)
    else:
        x_col, y_col = "cfo_yield", "price_to_ffo"
        x_label, y_label = "CFO Yield (%)", "Price / FFO Proxy (x)"
        x_scale, zero_ref = 100.0, None
        title = "Real Estate & REITs: CFO Yield vs. Price / FFO"
        x_clip, y_clip = (-10.0, 25.0), (0.0, 65.0)

    plot_df = df.dropna(subset=[x_col, y_col]).copy()
    if plot_df.empty:
        fig = go.Figure()
        fig.add_annotation(
            text="No equities match the current filter criteria with valid valuation data.",
            showarrow=False,
            font=dict(size=14, color=PALETTE["neutral"]),
        )
        return _apply_clean_layout(fig, title, height=440)

    plot_df["_x"] = plot_df[x_col].astype(float) * x_scale
    plot_df["_y"] = plot_df[y_col].astype(float)
    plot_df["_size"] = np.clip(
        np.log10(np.maximum(plot_df["market_cap_usd"].fillna(1e9).astype(float), 1e8)) - 7.5,
        0.6,
        5.0,
    )
    plot_df["_mcap_usd_b"] = plot_df["market_cap_usd"].astype(float) / 1e9

    if clip_outliers:
        plot_df = plot_df[
            plot_df["_x"].between(x_clip[0], x_clip[1])
            & plot_df["_y"].between(y_clip[0], y_clip[1])
        ]

    color_map = MARKET_COLORS if color_by == "market" else None
    fig = px.scatter(
        plot_df,
        x="_x",
        y="_y",
        size="_size",
        color=color_by,
        color_discrete_map=color_map,
        text="ticker" if len(plot_df) <= 35 else None,
        hover_name="ticker",
        hover_data={
            "company_name": True,
            "market": True,
            "canonical_sector": True,
            cap_tier_col: True,
            "ttm_method": True,
            "_mcap_usd_b": ":.1f",
            "_x": ":.2f",
            "_y": ":.2f",
            "_size": False,
        },
        labels={
            "_x": x_label,
            "_y": y_label,
            "_mcap_usd_b": "Mkt Cap ($B)",
            cap_tier_col: "Cap Tier",
        },
        size_max=22,
    )
    if len(plot_df) <= 35:
        fig.update_traces(textposition="top center", textfont=dict(size=10))
    fig.update_traces(marker=dict(opacity=0.82, line=dict(width=0.8, color="#FFFFFF")))

    # Quadrant reference lines
    if zero_ref is not None:
        fig.add_vline(
            x=zero_ref,
            line_dash="dash",
            line_color="#475569",
            annotation_text="Economic Breakeven (0%)",
            annotation_position="top right",
        )
    if not plot_df.empty:
        med_y = float(plot_df["_y"].median())
        fig.add_hline(
            y=med_y,
            line_dash="dot",
            line_color="#94A3B8",
            annotation_text=f"Median {y_label}: {med_y:.1f}x",
            annotation_position="bottom right",
        )

    return _apply_clean_layout(fig, title, height=480)


# ---------------------------------------------------------------------------
# Tab 2: Company Deep-Dive Trends, Two-Way FCFF Waterfall & 5-Factor DuPont
# ---------------------------------------------------------------------------
def build_company_trend_chart(
    hist_df: pd.DataFrame,
    template: str,
    currency: str,
) -> go.Figure:
    """Multi-year FY trend chart adapted to CORPORATE_NON_FIN, FINANCIALS, or REIT."""
    if hist_df.empty:
        fig = go.Figure()
        fig.add_annotation(text="No multi-year FY history available.", showarrow=False)
        return _apply_clean_layout(fig, "Multi-Year Financial Trajectory", height=390)

    df = hist_df.sort_values("period_end_date").copy()
    labels = [d.strftime("FY%Y") for d in df["period_end_date"]]
    scale, unit = _currency_scale(df["revenue"].dropna(), currency)

    fig = make_subplots(specs=[[{"secondary_y": True}]])

    if template == "CORPORATE_NON_FIN":
        rev_s = df["revenue"].astype(float) / scale
        ebit_s = df["ebit"].astype(float) / scale
        # CFO-based annual FCFF = CFO + gross_int*(1-t) - CapEx
        fcff_vals = []
        for _, r in df.iterrows():
            cfo = r.get("cfo")
            capex = r.get("capex")
            if pd.isna(cfo):
                fcff_vals.append(np.nan)
                continue
            t_eff = compute_effective_tax_rate(
                None if pd.isna(r.get("tax_expense")) else float(r["tax_expense"]),
                None if pd.isna(r.get("pretax_income")) else float(r["pretax_income"]),
                market=str(r.get("market", "US")),
            )
            gross_int = max(0.0, 0.0 if pd.isna(r.get("interest_expense")) else float(r["interest_expense"]))
            capex_pos = 0.0 if pd.isna(capex) else abs(float(capex))
            fcff_vals.append((float(cfo) + gross_int * (1.0 - t_eff) - capex_pos) / scale)

        ebit_margin = np.where(df["revenue"] > 0, 100.0 * df["ebit"] / df["revenue"], np.nan)

        fig.add_trace(
            go.Bar(name=f"Revenue ({unit})", x=labels, y=rev_s, marker_color="#CBD5E1"),
            secondary_y=False,
        )
        fig.add_trace(
            go.Scatter(
                name=f"EBIT ({unit})",
                x=labels,
                y=ebit_s,
                mode="lines+markers",
                line=dict(color=PALETTE["primary"], width=2.5),
            ),
            secondary_y=False,
        )
        fig.add_trace(
            go.Scatter(
                name=f"FCFF (CFO Method, {unit})",
                x=labels,
                y=fcff_vals,
                mode="lines+markers",
                line=dict(color=PALETTE["positive"], width=2.5, dash="dot"),
            ),
            secondary_y=False,
        )
        fig.add_trace(
            go.Scatter(
                name="EBIT Margin (%)",
                x=labels,
                y=ebit_margin,
                mode="lines+markers",
                line=dict(color=PALETTE["accent"], width=2),
            ),
            secondary_y=True,
        )
        fig.update_yaxes(title_text=f"Amount ({unit})", secondary_y=False)
        fig.update_yaxes(title_text="EBIT Margin (%)", secondary_y=True)
        title = f"Multi-Year Revenue, EBIT & FCFF Trajectory ({unit})"

    elif template == "FINANCIAL_INSTITUTIONS":
        rev_s = df["revenue"].astype(float) / scale
        ni_s = df["net_income"].astype(float) / scale
        roe_s = np.where(
            df["total_equity_parent"] > 0,
            100.0 * df["net_income"] / df["total_equity_parent"],
            np.nan,
        )
        fig.add_trace(
            go.Bar(name=f"Total Revenue ({unit})", x=labels, y=rev_s, marker_color="#CBD5E1"),
            secondary_y=False,
        )
        fig.add_trace(
            go.Bar(name=f"Net Income ({unit})", x=labels, y=ni_s, marker_color=PALETTE["primary"]),
            secondary_y=False,
        )
        fig.add_trace(
            go.Scatter(
                name="ROE (%)",
                x=labels,
                y=roe_s,
                mode="lines+markers",
                line=dict(color=PALETTE["accent"], width=2.5),
            ),
            secondary_y=True,
        )
        fig.update_yaxes(title_text=f"Amount ({unit})", secondary_y=False)
        fig.update_yaxes(title_text="ROE (%)", secondary_y=True)
        title = f"Bank Multi-Year Revenue, Net Income & ROE ({unit})"

    else:
        rev_s = df["revenue"].astype(float) / scale
        ffo_s = (df["net_income"].fillna(0) + df["da"].fillna(0)).astype(float) / scale
        cfo_s = df["cfo"].astype(float) / scale
        fig.add_trace(
            go.Bar(name=f"Revenue ({unit})", x=labels, y=rev_s, marker_color="#CBD5E1"),
            secondary_y=False,
        )
        fig.add_trace(
            go.Scatter(
                name=f"FFO Proxy (NI + D&A, {unit})",
                x=labels,
                y=ffo_s,
                mode="lines+markers",
                line=dict(color=PALETTE["primary"], width=2.5),
            ),
            secondary_y=False,
        )
        fig.add_trace(
            go.Scatter(
                name=f"Operating Cash Flow ({unit})",
                x=labels,
                y=cfo_s,
                mode="lines+markers",
                line=dict(color=PALETTE["positive"], width=2.5, dash="dot"),
            ),
            secondary_y=False,
        )
        fig.update_yaxes(title_text=f"Amount ({unit})", secondary_y=False)
        title = f"REIT / Realty Multi-Year Revenue, FFO Proxy & CFO ({unit})"

    return _apply_clean_layout(fig, title, height=400)


def build_fcff_waterfall_chart(row: pd.Series, currency: str) -> go.Figure:
    """Two-Way FCFF Reconciliation Waterfall: NOPAT Operating Build vs. CFO Build."""
    vals = [
        row.get("nopat"),
        row.get("da"),
        row.get("capex"),
        row.get("delta_nwc"),
        row.get("fcff_nopat"),
        row.get("cfo"),
        row.get("after_tax_interest"),
        row.get("fcff_cfo"),
    ]
    scale, unit = _currency_scale(vals, currency)

    def _v(key: str, negate: bool = False) -> float:
        raw = row.get(key)
        if raw is None or pd.isna(raw):
            return 0.0
        val = float(raw) / scale
        return -val if negate else val

    fig = make_subplots(
        rows=1,
        cols=2,
        subplot_titles=(
            f"Method A: Operating Build ({unit})",
            f"Method B: Cash-Flow Build ({unit})",
        ),
        horizontal_spacing=0.10,
    )

    m_a_x = ["NOPAT", "+ D&A", "− CapEx", "− ΔNWC", "FCFF (NOPAT)"]
    m_a_y = [
        _v("nopat"),
        _v("da"),
        -_v("capex"),
        -_v("delta_nwc"),
        _v("fcff_nopat"),
    ]
    fig.add_trace(
        go.Waterfall(
            x=m_a_x,
            y=m_a_y,
            measure=["absolute", "relative", "relative", "relative", "total"],
            text=[f"{v:+.2f}" if i in (1, 2, 3) else f"{v:.2f}" for i, v in enumerate(m_a_y)],
            textposition="outside",
            increasing=dict(marker=dict(color=PALETTE["positive"])),
            decreasing=dict(marker=dict(color=PALETTE["negative"])),
            totals=dict(marker=dict(color=PALETTE["primary"])),
            showlegend=False,
        ),
        row=1,
        col=1,
    )

    m_b_x = ["CFO", "+ Int(1−t)", "− CapEx", "FCFF (CFO)"]
    m_b_y = [
        _v("cfo"),
        _v("after_tax_interest"),
        -_v("capex"),
        _v("fcff_cfo"),
    ]
    fig.add_trace(
        go.Waterfall(
            x=m_b_x,
            y=m_b_y,
            measure=["absolute", "relative", "relative", "total"],
            text=[f"{v:+.2f}" if i in (1, 2) else f"{v:.2f}" for i, v in enumerate(m_b_y)],
            textposition="outside",
            increasing=dict(marker=dict(color=PALETTE["positive"])),
            decreasing=dict(marker=dict(color=PALETTE["negative"])),
            totals=dict(marker=dict(color=PALETTE["accent"])),
            showlegend=False,
        ),
        row=1,
        col=2,
    )

    gap = row.get("reconciliation_gap_pct")
    gap_txt = f" | Reconciliation Gap: {float(gap)*100:.1f}%" if pd.notna(gap) else ""
    fig.update_yaxes(title_text=unit, row=1, col=1)
    return _apply_clean_layout(fig, f"Two-Way FCFF Bridge{gap_txt}", height=410)


def build_dupont_trend_chart(hist_df: pd.DataFrame) -> go.Figure:
    """Multi-year 5-Factor DuPont breakdown (Margins, Burdens, Turnover, Leverage & ROE)."""
    if hist_df.empty:
        fig = go.Figure()
        fig.add_annotation(text="Insufficient history for 5-Factor DuPont trend.", showarrow=False)
        return _apply_clean_layout(fig, "5-Factor DuPont Decomposition", height=390)

    df = hist_df.sort_values("period_end_date").copy()
    df["avg_assets"] = (df["total_assets"] + df["total_assets"].shift(1)) / 2.0
    df["avg_assets"] = df["avg_assets"].fillna(df["total_assets"])
    df["avg_eq"] = (df["total_equity_parent"] + df["total_equity_parent"].shift(1)) / 2.0
    df["avg_eq"] = df["avg_eq"].fillna(df["total_equity_parent"])
    df["ebt_eff"] = df["pretax_income"].fillna(df["ebit"] - df["interest_expense"].fillna(0.0))

    labels = [d.strftime("FY%Y") for d in df["period_end_date"]]
    tax_b = np.where(df["ebt_eff"] > 0, df["net_income"] / df["ebt_eff"], np.nan)
    int_b = np.where(df["ebit"] > 0, df["ebt_eff"] / df["ebit"], np.nan)
    ebit_m = np.where(df["revenue"] > 0, 100.0 * df["ebit"] / df["revenue"], np.nan)
    turn = np.where(df["avg_assets"] > 0, df["revenue"] / df["avg_assets"], np.nan)
    lev = np.where(df["avg_eq"] > 0, df["avg_assets"] / df["avg_eq"], np.nan)
    roe = np.where(df["avg_eq"] > 0, 100.0 * df["net_income"] / df["avg_eq"], np.nan)

    fig = make_subplots(
        rows=1,
        cols=2,
        subplot_titles=("Profitability & ROE (%)", "Burdens, Asset Turnover & Leverage (x)"),
        horizontal_spacing=0.10,
    )
    fig.add_trace(
        go.Scatter(name="ROE (%)", x=labels, y=roe, mode="lines+markers", line=dict(color=PALETTE["primary"], width=2.8)),
        row=1,
        col=1,
    )
    fig.add_trace(
        go.Scatter(name="EBIT Margin (%)", x=labels, y=ebit_m, mode="lines+markers", line=dict(color=PALETTE["accent"], width=2.2)),
        row=1,
        col=1,
    )

    fig.add_trace(
        go.Scatter(name="Tax Burden (x)", x=labels, y=tax_b, mode="lines+markers", line=dict(color="#10B981")),
        row=1,
        col=2,
    )
    fig.add_trace(
        go.Scatter(name="Interest Burden (x)", x=labels, y=int_b, mode="lines+markers", line=dict(color="#8B5CF6")),
        row=1,
        col=2,
    )
    fig.add_trace(
        go.Scatter(name="Asset Turnover (x)", x=labels, y=turn, mode="lines+markers", line=dict(color="#0EA5E9")),
        row=1,
        col=2,
    )
    fig.add_trace(
        go.Scatter(name="Financial Leverage (x)", x=labels, y=lev, mode="lines+markers", line=dict(color="#F59E0B")),
        row=1,
        col=2,
    )
    return _apply_clean_layout(fig, "5-Factor DuPont Historical Drivers", height=390)


# ---------------------------------------------------------------------------
# Tab 3: Peer Comparison & Interactive WACC x Terminal Growth Sensitivity Heatmap
# ---------------------------------------------------------------------------
def build_peer_comparison_chart(peers_df: pd.DataFrame) -> go.Figure:
    """Compare selected cross-border peers on Returns vs. Cost of Capital & USD Scale."""
    if peers_df.empty:
        fig = go.Figure()
        fig.add_annotation(text="Select peers to compare.", showarrow=False)
        return _apply_clean_layout(fig, "Peer Return vs. Hurdle Rate", height=390)

    df = peers_df.copy()
    # Pick primary return metric adapted per template
    prim_ret = np.where(
        df["analysis_template"] == "CORPORATE_NON_FIN",
        df["roic"] * 100.0,
        df["roe"] * 100.0,
    )
    hurdle = np.where(
        df["analysis_template"] == "FINANCIAL_INSTITUTIONS",
        df["cost_of_equity"] * 100.0,
        df["wacc"] * 100.0,
    )

    fig = make_subplots(
        rows=1,
        cols=2,
        subplot_titles=("Return (ROIC / ROE) vs. Hurdle (WACC / Ke) %", "Market Cap (USD Billions)"),
        horizontal_spacing=0.10,
    )
    fig.add_trace(
        go.Bar(name="ROIC / ROE (%)", x=df["ticker"], y=prim_ret, marker_color=PALETTE["primary"]),
        row=1,
        col=1,
    )
    fig.add_trace(
        go.Bar(name="WACC / Ke (%)", x=df["ticker"], y=hurdle, marker_color=PALETTE["accent"]),
        row=1,
        col=1,
    )
    fig.add_trace(
        go.Bar(
            name="Market Cap ($B)",
            x=df["ticker"],
            y=df["market_cap_usd"].astype(float) / 1e9,
            marker_color=[MARKET_COLORS.get(m, "#64748B") for m in df["market"]],
            showlegend=False,
        ),
        row=1,
        col=2,
    )
    fig.update_layout(barmode="group")
    return _apply_clean_layout(fig, "Cross-Border Peer Benchmarking", height=390)


def build_dcf_sensitivity_heatmap(
    base_fcff: float,
    growth_5yr: float,
    wacc_center: float,
    term_g_center: float,
    current_ev: float,
    currency: str,
) -> go.Figure:
    """5x5 WACC x Terminal Growth DCF sensitivity heatmap (% Upside/Downside vs. Current EV)."""
    wacc_grid = [round(wacc_center + d, 4) for d in (-0.015, -0.0075, 0.0, 0.0075, 0.015)]
    tg_grid = [round(term_g_center + d, 4) for d in (-0.010, -0.005, 0.0, 0.005, 0.010)]

    scale, unit = _currency_scale([current_ev, base_fcff * 15.0], currency)
    z_upside = []
    text_cells = []

    for w in wacc_grid:
        row_z = []
        row_t = []
        for tg in tg_grid:
            if w <= tg + 0.005 or base_fcff <= 0 or current_ev <= 0:
                row_z.append(np.nan)
                row_t.append("N/A")
            else:
                ev_imp = compute_two_stage_dcf(base_fcff, growth_5yr, w, tg, horizon=5)
                upside_pct = ((ev_imp / current_ev) - 1.0) * 100.0
                row_z.append(upside_pct)
                row_t.append(f"{ev_imp/scale:.1f}{unit}<br>({upside_pct:+.0f}%)")
        z_upside.append(row_z)
        text_cells.append(row_t)

    fig = go.Figure(
        data=go.Heatmap(
            z=z_upside,
            x=[f"{tg*100:.2f}%" for tg in tg_grid],
            y=[f"{w*100:.2f}%" for w in wacc_grid],
            text=text_cells,
            texttemplate="%{text}",
            textfont=dict(size=11),
            colorscale="RdYlGn",
            zmid=0.0,
            zmin=-50.0,
            zmax=50.0,
            colorbar=dict(title="EV Upside (%)"),
        )
    )
    fig.update_xaxes(title_text="Terminal Growth Rate (g)")
    fig.update_yaxes(title_text="WACC", autorange="reversed")
    return _apply_clean_layout(
        fig,
        f"DCF Implied Enterprise Value Sensitivity ({unit} & % vs. Current EV)",
        height=400,
    )


# ---------------------------------------------------------------------------
# Tab 4: Warehouse Health & TTM Method Coverage
# ---------------------------------------------------------------------------
def build_ttm_coverage_chart(mart_ttm_df: pd.DataFrame) -> go.Figure:
    """Stacked bar chart showing QUARTERLY_SUM vs. FY_FALLBACK coverage by market."""
    if mart_ttm_df.empty:
        return _apply_clean_layout(go.Figure(), "TTM Calculation Method Coverage", height=320)

    counts = (
        mart_ttm_df.groupby(["market", "ttm_method"])
        .size()
        .reset_index(name="equities")
    )
    fig = px.bar(
        counts,
        x="market",
        y="equities",
        color="ttm_method",
        barmode="stack",
        text="equities",
        color_discrete_map={
            "QUARTERLY_SUM": PALETTE["positive"],
            "FY_FALLBACK": PALETTE["accent"],
        },
        labels={"market": "Market", "equities": "Equities", "ttm_method": "TTM Method"},
    )
    fig.update_traces(textposition="inside")
    return _apply_clean_layout(fig, "TTM Method Coverage by Market (QUARTERLY_SUM vs. FY_FALLBACK)", height=330)


# ---------------------------------------------------------------------------
# Tab 5: Global Macro ETFs — Risk vs. Return Scatter
# ---------------------------------------------------------------------------
ETF_ASSET_CLASS_COLORS = {
    "Equity": "#2563EB",
    "Fixed Income": "#16A34A",
    "Real Assets": "#D97706",
}


def build_etf_risk_return_chart(df: pd.DataFrame) -> go.Figure:
    """Build 1Y Risk (vol_252d) vs. Return (return_1y) scatter colored by asset_class."""
    title = "Global Macro ETFs: 1Y Risk vs. Return (Annualized Volatility vs. 1Y Total Return)"
    if df.empty:
        fig = go.Figure()
        fig.add_annotation(
            text="No ETFs match the selected filters.",
            showarrow=False,
            font=dict(size=14, color=PALETTE["neutral"]),
        )
        return _apply_clean_layout(fig, title, height=450)

    plot_df = df.dropna(subset=["vol_252d", "return_1y"]).copy()
    if plot_df.empty:
        fig = go.Figure()
        fig.add_annotation(
            text="No ETFs with valid volatility and 1Y return data.",
            showarrow=False,
            font=dict(size=14, color=PALETTE["neutral"]),
        )
        return _apply_clean_layout(fig, title, height=450)

    plot_df["_vol_pct"] = plot_df["vol_252d"].astype(float) * 100.0
    plot_df["_ret_1y_pct"] = plot_df["return_1y"].astype(float) * 100.0
    plot_df["_er_bps"] = plot_df["expense_ratio"].astype(float) * 10000.0
    plot_df["_aum_b"] = plot_df["aum_usd"].astype(float) / 1e9
    plot_df["_size"] = np.clip(
        np.log10(np.maximum(plot_df["aum_usd"].fillna(5e9).astype(float), 1e8)) - 7.5,
        0.8,
        4.5,
    )

    fig = px.scatter(
        plot_df,
        x="_vol_pct",
        y="_ret_1y_pct",
        size="_size",
        color="asset_class",
        color_discrete_map=ETF_ASSET_CLASS_COLORS,
        text="ticker",
        hover_name="ticker",
        hover_data={
            "name": True,
            "sub_class": True,
            "region_code": True,
            "_vol_pct": ":.2f",
            "_ret_1y_pct": ":.2f",
            "sharpe_1y": ":.2f",
            "beta_blume": ":.2f",
            "rate_beta_10y": ":.2f",
            "_er_bps": ":.1f",
            "_aum_b": ":.1f",
            "_size": False,
        },
        labels={
            "_vol_pct": "1Y Annualized Volatility (%)",
            "_ret_1y_pct": "1Y Total Return (%)",
            "asset_class": "Asset Class",
            "sharpe_1y": "Sharpe (1Y)",
            "beta_blume": "Blume Beta",
            "rate_beta_10y": "10Y Rate Beta",
            "_er_bps": "Expense Ratio (bps)",
            "_aum_b": "AUM ($B)",
        },
        size_max=22,
    )
    fig.update_traces(
        textposition="top center",
        textfont=dict(size=10),
        marker=dict(opacity=0.85, line=dict(width=0.9, color="#FFFFFF")),
    )
    fig.add_hline(y=0.0, line_dash="dash", line_color="#64748B", line_width=1)
    return _apply_clean_layout(fig, title, height=460)
