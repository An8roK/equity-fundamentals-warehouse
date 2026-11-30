"""Automated Data-Quality (DQ) gates for equity_raw.dq_audit_results.

Validates canonical fundamentals, sign conventions, accounting identities, and
market/macro freshness BEFORE merging into equity_core and refreshing Layer 2 marts.
"""

from __future__ import annotations

from datetime import date, datetime, timezone

import numpy as np
import pandas as pd

BS_IDENTITY_MAX_DIFF = 0.01  # 1.0% tolerance for A == L + E_total
PRICE_FRESHNESS_MAX_DAYS = 5
FRED_US_FRESHNESS_MAX_DAYS = 10
FRED_IN_FRESHNESS_MAX_DAYS = 75

DQ_AUDIT_COLUMNS = [
    "run_id",
    "checked_at",
    "security_id",
    "ticker",
    "market",
    "period_end_date",
    "period_type",
    "rule_name",
    "severity",
    "passed",
    "observed_value",
    "threshold",
    "details",
]


def run_financials_dq(
    financials_df: pd.DataFrame,
    run_id: str,
    bs_tolerance: float = BS_IDENTITY_MAX_DIFF,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Run row-level DQ gates on staged financials.

    Returns:
        (clean_df, audit_df): Rows failing ERROR-severity gates are quarantined
        from clean_df while every check outcome is logged to audit_df.
    """
    now = datetime.now(timezone.utc)
    if financials_df.empty:
        return financials_df.copy(), pd.DataFrame(columns=DQ_AUDIT_COLUMNS)

    audit_rows: list[dict] = []
    keep_mask = np.ones(len(financials_df), dtype=bool)

    for idx, row in financials_df.iterrows():
        row_ok = True
        sec_id = row["security_id"]
        ticker = row["ticker"]
        market = row["market"]
        p_date = row["period_end_date"]
        p_type = row["period_type"]

        # 1. Balance-sheet identity: |A - (L + E_total)| / A <= 1.0%
        assets = row.get("total_assets")
        liab = row.get("total_liabilities")
        eq_tot = row.get("total_equity_total")
        if pd.notna(assets) and pd.notna(liab) and pd.notna(eq_tot) and float(assets) > 0:
            diff_ratio = abs(float(assets) - (float(liab) + float(eq_tot))) / float(assets)
            passed = diff_ratio <= bs_tolerance
            if not passed:
                row_ok = False
            audit_rows.append(
                {
                    "run_id": run_id,
                    "checked_at": now,
                    "security_id": sec_id,
                    "ticker": ticker,
                    "market": market,
                    "period_end_date": p_date,
                    "period_type": p_type,
                    "rule_name": "bs_identity_check",
                    "severity": "ERROR",
                    "passed": passed,
                    "observed_value": float(diff_ratio),
                    "threshold": float(bs_tolerance),
                    "details": f"A={float(assets):.2e}, L+E_total={float(liab)+float(eq_tot):.2e}",
                }
            )

        # 2. Positive revenue & total_assets when populated
        rev = row.get("revenue")
        if pd.notna(rev):
            passed = float(rev) > 0
            if not passed:
                row_ok = False
            audit_rows.append(
                {
                    "run_id": run_id,
                    "checked_at": now,
                    "security_id": sec_id,
                    "ticker": ticker,
                    "market": market,
                    "period_end_date": p_date,
                    "period_type": p_type,
                    "rule_name": "positive_revenue",
                    "severity": "ERROR",
                    "passed": passed,
                    "observed_value": float(rev),
                    "threshold": 0.0,
                    "details": "Revenue must be strictly positive",
                }
            )

        if pd.notna(assets):
            passed = float(assets) > 0
            if not passed:
                row_ok = False
            audit_rows.append(
                {
                    "run_id": run_id,
                    "checked_at": now,
                    "security_id": sec_id,
                    "ticker": ticker,
                    "market": market,
                    "period_end_date": p_date,
                    "period_type": p_type,
                    "rule_name": "positive_total_assets",
                    "severity": "ERROR",
                    "passed": passed,
                    "observed_value": float(assets),
                    "threshold": 0.0,
                    "details": "Total assets must be strictly positive",
                }
            )

        # 3. Non-negative canonical CapEx (>= 0)
        capex = row.get("capex")
        if pd.notna(capex):
            passed = float(capex) >= 0.0
            if not passed:
                row_ok = False
            audit_rows.append(
                {
                    "run_id": run_id,
                    "checked_at": now,
                    "security_id": sec_id,
                    "ticker": ticker,
                    "market": market,
                    "period_end_date": p_date,
                    "period_type": p_type,
                    "rule_name": "non_negative_capex",
                    "severity": "ERROR",
                    "passed": passed,
                    "observed_value": float(capex),
                    "threshold": 0.0,
                    "details": "Canonical capex must be stored as positive outflow (>= 0)",
                }
            )

        pos = financials_df.index.get_loc(idx)
        keep_mask[pos] = row_ok

    clean_df = financials_df.loc[keep_mask].reset_index(drop=True)
    audit_df = pd.DataFrame(audit_rows, columns=DQ_AUDIT_COLUMNS)
    return clean_df, audit_df


def run_freshness_dq(
    market_df: pd.DataFrame,
    macro_df: pd.DataFrame,
    run_id: str,
    as_of_date: date | None = None,
) -> pd.DataFrame:
    """Audit freshness of daily equity prices, FX, and FRED sovereign yield feeds."""
    today = as_of_date or date.today()
    now = datetime.now(timezone.utc)
    rows: list[dict] = []

    if not market_df.empty and "trade_date" in market_df.columns:
        for market_code, grp in market_df.groupby("market"):
            latest_dt = pd.to_datetime(grp["trade_date"]).max().date()
            lag_days = (today - latest_dt).days
            passed = lag_days <= PRICE_FRESHNESS_MAX_DAYS
            rows.append(
                {
                    "run_id": run_id,
                    "checked_at": now,
                    "security_id": None,
                    "ticker": f"MARKET:{market_code}",
                    "market": str(market_code),
                    "period_end_date": latest_dt,
                    "period_type": "DAILY",
                    "rule_name": "freshness_prices",
                    "severity": "WARN",
                    "passed": passed,
                    "observed_value": float(lag_days),
                    "threshold": float(PRICE_FRESHNESS_MAX_DAYS),
                    "details": f"Latest {market_code} trade_date={latest_dt} (lag={lag_days}d)",
                }
            )

    macro_thresholds = {
        "USDINR=X": PRICE_FRESHNESS_MAX_DAYS,
        "^GSPC": PRICE_FRESHNESS_MAX_DAYS,
        "^NSEI": PRICE_FRESHNESS_MAX_DAYS,
        "DGS10": FRED_US_FRESHNESS_MAX_DAYS,
        "INDIRLTLT01STM": FRED_IN_FRESHNESS_MAX_DAYS,
    }
    if not macro_df.empty and "series_id" in macro_df.columns:
        for series_id, max_lag in macro_thresholds.items():
            sub = macro_df[macro_df["series_id"] == series_id]
            if sub.empty:
                rows.append(
                    {
                        "run_id": run_id,
                        "checked_at": now,
                        "security_id": None,
                        "ticker": series_id,
                        "market": "MACRO",
                        "period_end_date": None,
                        "period_type": "MACRO",
                        "rule_name": "freshness_macro",
                        "severity": "WARN",
                        "passed": False,
                        "observed_value": None,
                        "threshold": float(max_lag),
                        "details": f"Series {series_id} missing from batch",
                    }
                )
                continue
            latest_dt = pd.to_datetime(sub["obs_date"]).max().date()
            lag_days = (today - latest_dt).days
            rows.append(
                {
                    "run_id": run_id,
                    "checked_at": now,
                    "security_id": None,
                    "ticker": series_id,
                    "market": "MACRO",
                    "period_end_date": latest_dt,
                    "period_type": "MACRO",
                    "rule_name": "freshness_macro",
                    "severity": "WARN",
                    "passed": lag_days <= max_lag,
                    "observed_value": float(lag_days),
                    "threshold": float(max_lag),
                    "details": f"Series {series_id} latest obs_date={latest_dt} (lag={lag_days}d)",
                }
            )

    return pd.DataFrame(rows, columns=DQ_AUDIT_COLUMNS)
