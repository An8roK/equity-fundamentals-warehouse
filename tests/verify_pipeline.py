"""Automated 6-pillar verification suite for Project 5: Equity Fundamentals Warehouse.

Runs offline (zero GCP cost) to verify all accounting, quantitative, DQ, and
template-gating invariants defined in docs/ARCHITECTURE.md.
"""

from __future__ import annotations

import math
import sys
import tempfile
from datetime import date, datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from src.backfill import load_manual_backfill
from src.config import (
    CANONICAL_FINANCIAL_COLUMNS,
    SQL_DIR,
    load_sector_map,
    load_universe,
    load_xbrl_mappings,
)
from src.dq import run_financials_dq
from src.edgar import FlowObservation, classify_flow_duration, decumulate_flow_observations
from src.valuation import (
    compute_blume_beta,
    compute_five_factor_dupont,
    compute_two_stage_dcf,
    compute_two_way_fcff,
    compute_wacc,
    solve_reverse_dcf_cagr,
)


# ---------------------------------------------------------------------------
# Pillar 1: XBRL YTD Flow De-Cumulation (6M - Q1, 9M - 6M, FY - 9M)
# ---------------------------------------------------------------------------
def test_1_xbrl_ytd_decumulation() -> None:
    fy_start = date(2025, 1, 1)
    q1_end = date(2025, 3, 31)
    q2_end = date(2025, 6, 30)
    q3_end = date(2025, 9, 30)
    fy_end = date(2025, 12, 31)

    assert classify_flow_duration(fy_start, q1_end) == "Q"
    assert classify_flow_duration(fy_start, q2_end) == "YTD_6M"
    assert classify_flow_duration(fy_start, q3_end) == "YTD_9M"
    assert classify_flow_duration(fy_start, fy_end) == "FY"

    # Realistic 10-Q/10-K cash flow filing pattern: Q1 (3M), 6M YTD, 9M YTD, FY (12M)
    obs = [
        FlowObservation(fy_start, q1_end, "Q", 100.0, date(2025, 5, 1), tag_rank=0),
        FlowObservation(fy_start, q2_end, "YTD_6M", 250.0, date(2025, 8, 2), tag_rank=0),
        FlowObservation(fy_start, q3_end, "YTD_9M", 430.0, date(2025, 11, 3), tag_rank=0),
        FlowObservation(fy_start, fy_end, "FY", 650.0, date(2026, 2, 15), tag_rank=0),
    ]
    res = decumulate_flow_observations(obs)

    # Check exact standalone quarter math: Q1=100, Q2=150, Q3=180, Q4=220
    assert math.isclose(res[(q1_end, "Q")].value, 100.0, rel_tol=1e-9)
    assert res[(q1_end, "Q")].is_decumulated is False

    assert math.isclose(res[(q2_end, "Q")].value, 150.0, rel_tol=1e-9)
    assert res[(q2_end, "Q")].is_decumulated is True
    assert res[(q2_end, "Q")].filing_date == date(2025, 8, 2)

    assert math.isclose(res[(q3_end, "Q")].value, 180.0, rel_tol=1e-9)
    assert res[(q3_end, "Q")].is_decumulated is True
    assert res[(q3_end, "Q")].filing_date == date(2025, 11, 3)

    assert math.isclose(res[(fy_end, "Q")].value, 220.0, rel_tol=1e-9)
    assert res[(fy_end, "Q")].is_decumulated is True
    assert res[(fy_end, "Q")].filing_date == date(2026, 2, 15)

    # Sum of standalone Q1..Q4 must exactly equal FY
    q_sum = sum(res[(d, "Q")].value for d in (q1_end, q2_end, q3_end, fy_end))
    assert math.isclose(q_sum, res[(fy_end, "FY")].value, rel_tol=1e-9)


# ---------------------------------------------------------------------------
# Pillar 2: CapEx Sign Unification, Balance-Sheet Identity Gate & Backfill
# ---------------------------------------------------------------------------
def test_2_capex_sign_and_bs_identity_gate() -> None:
    now = datetime.now(timezone.utc)

    def _row(**overrides):
        base = {col: None for col in CANONICAL_FINANCIAL_COLUMNS}
        base.update(
            {
                "security_id": "IN:TCS.NS",
                "ticker": "TCS.NS",
                "market": "IN",
                "currency": "INR",
                "period_end_date": date(2026, 3, 31),
                "period_type": "FY",
                "fiscal_year": 2026,
                "filing_date": date(2026, 3, 31),
                "source_system": "yfinance",
                "source_priority": 2,
                "is_decumulated": False,
                "revenue": 2500.0,
                "total_assets": 1823.72,
                "total_liabilities": 738.94,
                "total_equity_parent": 1070.00,  # Excludes minority interest (14.78)
                "total_equity_total": 1084.78,   # Gross of minority interest -> exact identity
                "capex": 41.46,                  # Normalized positive outflow
                "ingested_at": now,
            }
        )
        base.update(overrides)
        return base

    df = pd.DataFrame(
        [
            # Row 0: Valid (0.000% BS diff using total_equity_total, positive capex)
            _row(),
            # Row 1: Fails BS identity (>1% mismatch -> 5.0% diff) -> must be quarantined
            _row(
                security_id="US:BADBS",
                ticker="BADBS",
                market="US",
                total_assets=1000.0,
                total_liabilities=500.0,
                total_equity_total=450.0,
            ),
            # Row 2: Fails non-negative capex (raw negative Yahoo sign leaked) -> quarantined
            _row(
                security_id="IN:BADCAPEX.NS",
                ticker="BADCAPEX.NS",
                capex=-41.46,
            ),
        ]
    )

    clean_df, audit_df = run_financials_dq(df, run_id="test_run")
    assert len(clean_df) == 1
    assert clean_df.iloc[0]["ticker"] == "TCS.NS"
    assert clean_df.iloc[0]["capex"] >= 0.0

    # Verify audit records capture both the BS failure and negative CapEx failure
    failed_rules = set(audit_df.loc[~audit_df["passed"], "rule_name"])
    assert "bs_identity_check" in failed_rules
    assert "non_negative_capex" in failed_rules

    # Verify priority-1 manual backfill adapter normalizes negative CapEx to positive
    equities = load_universe(smoke_only=True)
    with tempfile.TemporaryDirectory() as tmpdir:
        csv_path = Path(tmpdir) / "tcs_10yr.csv"
        pd.DataFrame(
            [
                {
                    "ticker": "TCS.NS",
                    "period_end_date": "2018-03-31",
                    "period_type": "FY",
                    "revenue": 1231.04e9,
                    "capex": -18.5e9,  # Raw negative cash outflow
                    "total_assets": 1062.96e9,
                    "total_liabilities": 211.68e9,
                    "total_equity_parent": 851.28e9,
                }
            ]
        ).to_csv(csv_path, index=False)
        bf_df = load_manual_backfill(Path(tmpdir), equities)
        assert len(bf_df) == 1
        assert int(bf_df.iloc[0]["source_priority"]) == 1
        assert bf_df.iloc[0]["source_system"] == "manual_backfill"
        assert math.isclose(bf_df.iloc[0]["capex"], 18.5e9, rel_tol=1e-9)


# ---------------------------------------------------------------------------
# Pillar 3: Exact Two-Way FCFF & Non-Cash ΔNWC Math
# ---------------------------------------------------------------------------
def test_3_two_way_fcff_and_delta_nwc() -> None:
    res = compute_two_way_fcff(
        ebit=1000.0,
        da=150.0,
        capex=200.0,
        cfo=865.0,
        gross_interest_expense=100.0,
        effective_tax_rate=0.25,
        receivables_cur=320.0,
        receivables_prev=280.0,  # ΔRec = +40
        inventory_cur=210.0,
        inventory_prev=190.0,    # ΔInv = +20
        payables_cur=170.0,
        payables_prev=150.0,     # ΔPay = +20
        revenue=5000.0,
        analysis_template="CORPORATE_NON_FIN",
    )
    # ΔNWC = 40 + 20 - 20 = +40
    assert math.isclose(res["delta_nwc"], 40.0, rel_tol=1e-12)
    # NOPAT = 1000 * 0.75 = 750
    assert math.isclose(res["nopat"], 750.0, rel_tol=1e-12)
    # Method A: FCFF_NOPAT = 750 + 150 - 200 - 40 = 660
    assert math.isclose(res["fcff_nopat"], 660.0, rel_tol=1e-12)
    # Method B: FCFF_CFO = 865 + 100*0.75 - 200 = 740
    assert math.isclose(res["fcff_cfo"], 740.0, rel_tol=1e-12)
    # Gap % = |660 - 740| / 740 = 80 / 740
    assert math.isclose(res["reconciliation_gap_pct"], 80.0 / 740.0, rel_tol=1e-12)


# ---------------------------------------------------------------------------
# Pillar 4: 5-Factor DuPont Product Identity
# ---------------------------------------------------------------------------
def test_4_five_factor_dupont_identity() -> None:
    cases = [
        # (net_income, pretax_income, ebit, revenue, avg_assets, avg_equity_parent)
        (88.1, 108.4, 109.4, 245.1, 512.2, 268.5),  # Mega-cap US IT
        (45.9, 61.2, 62.0, 240.9, 146.4, 90.5),     # Mega-cap India IT
        (1.2, 1.6, 2.4, 18.5, 22.0, 7.5),           # Leveraged Industrial
    ]
    for ni, ebt, ebit, rev, assets, eq in cases:
        d = compute_five_factor_dupont(ni, ebt, ebit, rev, assets, eq)
        assert abs(d["roe_product"] - d["roe_direct"]) < 1e-12, f"DuPont mismatch: {d}"


# ---------------------------------------------------------------------------
# Pillar 5: Blume Beta, WACC & Reverse-DCF Solver Accuracy
# ---------------------------------------------------------------------------
def test_5_blume_beta_wacc_and_reverse_dcf() -> None:
    rng = np.random.default_rng(42)
    mkt_ret = rng.normal(0.002, 0.02, size=104)
    # Exact noiseless beta_raw = 1.35 -> expected beta_blume = (2/3)*1.35 + 1/3 = 1.2333333...
    stock_ret = 0.001 + 1.35 * mkt_ret

    beta_res = compute_blume_beta(stock_ret, mkt_ret, min_obs=52)
    assert beta_res is not None
    assert math.isclose(beta_res.beta_raw, 1.35, rel_tol=1e-9)
    assert math.isclose(beta_res.beta_blume, (2.0 / 3.0) * 1.35 + (1.0 / 3.0), rel_tol=1e-9)
    assert beta_res.obs_weeks == 104

    # WACC & Net-Cash Safety: zero/negative gross interest must never produce Kd < Rf
    wacc_res = compute_wacc(
        risk_free_rate=0.0485,
        beta_blume=beta_res.beta_blume,
        market_cap=1000.0,
        total_debt=200.0,
        gross_interest_expense=0.0,  # Net-cash / zero gross interest
        effective_tax_rate=0.21,
        market="US",
    )
    assert wacc_res["cost_of_debt_pretax"] > wacc_res["risk_free_rate"]
    expected_ke = 0.0485 + beta_res.beta_blume * 0.045
    assert math.isclose(wacc_res["cost_of_equity"], expected_ke, rel_tol=1e-9)

    # Reverse-DCF Solver Round-Trip Accuracy (true 5Y FCF CAGR = 12.5%)
    true_g = 0.125
    base_fcff = 50.0
    wacc = 0.092
    term_g = 0.025
    ev = compute_two_stage_dcf(base_fcff, true_g, wacc, term_g, horizon=5)
    solved_g = solve_reverse_dcf_cagr(ev, base_fcff, wacc, term_g, horizon=5)
    assert solved_g is not None
    assert abs(solved_g - true_g) < 1e-8
    recomputed_ev = compute_two_stage_dcf(base_fcff, solved_g, wacc, term_g, horizon=5)
    assert abs(recomputed_ev - ev) / ev < 1e-8


# ---------------------------------------------------------------------------
# Pillar 6: analysis_template Gating & Universe / Taxonomy Integrity
# ---------------------------------------------------------------------------
def test_6_template_gating_and_config_integrity() -> None:
    # 6A. Banks and REITs must never receive corporate ΔNWC or corporate FCFF
    for tmpl in ("FINANCIAL_INSTITUTIONS", "REAL_ESTATE_REIT"):
        gated = compute_two_way_fcff(
            ebit=500.0,
            da=50.0,
            capex=20.0,
            cfo=400.0,
            gross_interest_expense=100.0,
            effective_tax_rate=0.21,
            receivables_cur=1000.0,
            receivables_prev=900.0,
            inventory_cur=0.0,
            inventory_prev=0.0,
            payables_cur=800.0,
            payables_prev=750.0,
            revenue=2000.0,
            analysis_template=tmpl,
        )
        assert gated["delta_nwc"] is None
        assert gated["fcff_nopat"] is None
        assert gated["fcff_cfo"] is None

    # 6B. Verify Layer 2 valuation SQL strictly gates EV/EBITDA, ROIC, FFO, and ROE-Ke
    val_sql = (SQL_DIR / "marts" / "04_v_cross_border_valuation.sql").read_text(encoding="utf-8")
    assert "IF(w.analysis_template = 'CORPORATE_NON_FIN' AND w.ebitda > 0" in val_sql
    assert "IF(w.analysis_template = 'FINANCIAL_INSTITUTIONS', w.roe - w.cost_of_equity, NULL) AS roe_minus_ke" in val_sql
    assert "IF(w.analysis_template = 'REAL_ESTATE_REIT'" in val_sql
    assert "AS price_to_ffo" in val_sql

    # 6C. Verify config/universe.yaml & config/sector_map.yaml completeness
    sector_map = load_sector_map()
    us_gics = {m["native_sector"] for m in sector_map["mappings"] if m["market"] == "US"}
    in_macro = {m["native_macro_sector"] for m in sector_map["mappings"] if m["market"] == "IN"}
    in_sectors = {m["native_sector"] for m in sector_map["mappings"] if m["market"] == "IN"}
    canonical = {m["canonical_sector"] for m in sector_map["mappings"]}

    assert len(canonical) == 11, f"Expected 11 canonical sectors, got {len(canonical)}"
    assert len(us_gics) == 11, f"Expected 11 US GICS sectors, got {len(us_gics)}"
    assert len(in_macro) == 12, f"Expected 12 NSE macro sectors, got {len(in_macro)}"
    assert len(in_sectors) == 22, f"Expected 22 NSE sectors, got {len(in_sectors)}"

    universe = load_universe()
    us_eq = [e for e in universe if e.market == "US"]
    in_eq = [e for e in universe if e.market == "IN"]
    smoke_eq = load_universe(smoke_only=True)

    assert 180 <= len(universe) <= 200, f"Universe size {len(universe)} outside 180-200 target"
    assert len(smoke_eq) == 12, f"Expected 12 smoke tickers, got {len(smoke_eq)}"
    # Every single one of the 22 NSE sectors must be populated in universe.yaml
    covered_in_sectors = {e.native_sector for e in in_eq}
    assert covered_in_sectors == in_sectors, f"Missing NSE sectors: {in_sectors - covered_in_sectors}"
    # Every canonical sector covered in both US and IN
    assert {e.canonical_sector for e in us_eq} == canonical
    assert {e.canonical_sector for e in in_eq} == canonical
    # XOM CIK aliases stitched
    xom = next(e for e in us_eq if e.ticker == "XOM")
    assert set(xom.cik_aliases) == {"0000034088", "0002115436"}
    # Bank XBRL mappings suppress CapEx and COGS
    xbrl = load_xbrl_mappings()
    assert xbrl["xbrl_templates"]["FINANCIAL_INSTITUTIONS"]["capex"] == []
    assert xbrl["xbrl_templates"]["FINANCIAL_INSTITUTIONS"]["cogs"] == []
    assert "PaymentsToAcquireRealEstate" in xbrl["xbrl_templates"]["REAL_ESTATE_REIT"]["capex"]


def main() -> None:
    suites = [
        ("1. XBRL YTD Flow De-Cumulation (6M-Q1, 9M-6M, FY-9M)", test_1_xbrl_ytd_decumulation),
        ("2. CapEx Sign Unification, BS Identity Gate & Backfill", test_2_capex_sign_and_bs_identity_gate),
        ("3. Exact Two-Way FCFF & Non-Cash ΔNWC Math", test_3_two_way_fcff_and_delta_nwc),
        ("4. 5-Factor DuPont Product Identity", test_4_five_factor_dupont_identity),
        ("5. Blume Beta, WACC & Reverse-DCF Solver Accuracy", test_5_blume_beta_wacc_and_reverse_dcf),
        ("6. analysis_template Gating & Universe/Taxonomy Integrity", test_6_template_gating_and_config_integrity),
    ]
    passed = 0
    for name, fn in suites:
        fn()
        passed += 1
        print(f"[PASS] {name}")
    print(f"\nVerification Summary: {passed}/{len(suites)} suites PASSED.")


if __name__ == "__main__":
    main()
