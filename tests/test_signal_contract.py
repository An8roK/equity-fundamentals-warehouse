"""Live verification suite for the Gold signal contract:
an8rok-labs.signals_equity.v1_fundamental_factors (location: US).

Validates grain, schema contract, z-score bounds, finite values, TTM-scoped DQ
isolation (US:MSFT), and zero-copy cross-dataset joins with signals_macro.
Run directly (`python tests/test_signal_contract.py`) or via pytest.
"""

from __future__ import annotations

import os
from typing import Final

import numpy as np
import pandas as pd
from google.cloud import bigquery

PROJECT_ID: Final[str] = os.getenv("GCP_PROJECT_ID", "an8rok-labs")
BQ_LOCATION: Final[str] = os.getenv("BQ_LOCATION", "US")
SIGNAL_VIEW: Final[str] = f"{PROJECT_ID}.signals_equity.v1_fundamental_factors"
MACRO_VIEW: Final[str] = f"{PROJECT_ID}.signals_macro.v1_cycle_phase_monthly"

EXPECTED_COLUMNS: Final[list[str]] = [
    "as_of_date",
    "price_date",
    "ttm_period_end_date",
    "latest_filing_date",
    "security_id",
    "ticker",
    "company_name",
    "market",
    "exchange",
    "currency",
    "canonical_sector",
    "analysis_template",
    "global_usd_cap_tier",
    "ttm_method",
    "market_cap_usd",
    "close_price",
    "beta_blume",
    "beta_raw",
    "beta_r_squared",
    "cost_of_equity",
    "wacc",
    "pe_ratio",
    "pb_ratio",
    "ev_to_ebitda",
    "ev_to_fcff",
    "roic_minus_wacc",
    "roe_minus_ke",
    "piotroski_pct",
    "sloan_accruals_ratio",
    "cfo_to_ebitda",
    "reconciliation_gap_pct",
    "value_z",
    "quality_z",
    "fcf_integrity_z",
    "composite_alpha_z",
    "composite_alpha_pct_rank",
    "factor_coverage_pct",
    "dq_passed",
    "dq_ttm_error_count",
    "dq_ttm_warning_count",
    "contract_version",
    "view_evaluated_at",
]

Z_SCORE_COLUMNS: Final[list[str]] = [
    "value_z",
    "quality_z",
    "fcf_integrity_z",
    "composite_alpha_z",
]


def _get_bq_client() -> bigquery.Client:
    return bigquery.Client(project=PROJECT_ID, location=BQ_LOCATION)


def _query_df(client: bigquery.Client, sql: str) -> pd.DataFrame:
    job_config = bigquery.QueryJobConfig(labels={"datacloud": "antigravity"})
    job = client.query(sql, job_config=job_config, location=BQ_LOCATION)
    return job.to_dataframe(create_bqstorage_client=False)


def fetch_signal_snapshot(client: bigquery.Client | None = None) -> pd.DataFrame:
    bq = client or _get_bq_client()
    return _query_df(bq, f"SELECT * FROM `{SIGNAL_VIEW}`")


def test_signal_schema_and_grain(df: pd.DataFrame | None = None) -> None:
    """Verify exact 42-column contract and strictly 192 unique securities (no join fan-out)."""
    data = df if df is not None else fetch_signal_snapshot()
    assert list(data.columns) == EXPECTED_COLUMNS, (
        f"Column mismatch.\nExpected: {EXPECTED_COLUMNS}\nGot:      {list(data.columns)}"
    )
    assert len(data) == 192, f"Expected 192 rows, got {len(data)}"
    assert data["security_id"].nunique() == 192, (
        f"Expected 192 distinct security_id, got {data['security_id'].nunique()}"
    )
    assert data["as_of_date"].nunique() == 1, "as_of_date must be uniform across the snapshot"
    assert set(data["contract_version"].dropna().unique()) == {"v1"}


def test_signal_bounds_and_finiteness(df: pd.DataFrame | None = None) -> None:
    """Verify all z-scores lie in [-3, 3], zero NaN/Inf, and coverage/rank lie in [0, 1]."""
    data = df if df is not None else fetch_signal_snapshot()

    # Check every float column for +/-Inf (pandas represents NULL as NaN, so verify
    # explicit BigQuery NaN/Inf via SQL as well in test_no_bq_nan_or_inf).
    for col in Z_SCORE_COLUMNS:
        non_null = data[col].dropna().astype(float)
        assert np.isfinite(non_null).all(), f"Non-finite values found in {col}"
        assert (non_null >= -3.0 - 1e-9).all() and (non_null <= 3.0 + 1e-9).all(), (
            f"{col} out of [-3.0, 3.0]: min={non_null.min()}, max={non_null.max()}"
        )

    cov = data["factor_coverage_pct"].dropna().astype(float)
    assert len(cov) == 192, "factor_coverage_pct must be populated for all 192 securities"
    assert (cov >= 0.0).all() and (cov <= 1.0 + 1e-9).all(), (
        f"factor_coverage_pct out of [0, 1]: min={cov.min()}, max={cov.max()}"
    )

    pct_rank = data["composite_alpha_pct_rank"].dropna().astype(float)
    assert (pct_rank >= 0.0).all() and (pct_rank <= 1.0 + 1e-9).all(), (
        f"composite_alpha_pct_rank out of [0, 1]: min={pct_rank.min()}, max={pct_rank.max()}"
    )


def test_no_bq_nan_or_inf(client: bigquery.Client | None = None) -> None:
    """Verify BigQuery-native IS_NAN / IS_INF checks return zero across all factor columns."""
    bq = client or _get_bq_client()
    sql = f"""
    SELECT
      COUNTIF(IS_NAN(value_z) OR IS_INF(value_z)) AS bad_value_z,
      COUNTIF(IS_NAN(quality_z) OR IS_INF(quality_z)) AS bad_quality_z,
      COUNTIF(IS_NAN(fcf_integrity_z) OR IS_INF(fcf_integrity_z)) AS bad_fcf_z,
      COUNTIF(IS_NAN(composite_alpha_z) OR IS_INF(composite_alpha_z)) AS bad_comp_z,
      COUNTIF(IS_NAN(composite_alpha_pct_rank) OR IS_INF(composite_alpha_pct_rank)) AS bad_rank,
      COUNTIF(IS_NAN(factor_coverage_pct) OR IS_INF(factor_coverage_pct)) AS bad_cov
    FROM `{SIGNAL_VIEW}`
    """
    res = _query_df(bq, sql).iloc[0]
    for col, val in res.items():
        assert int(val) == 0, f"BigQuery NaN/Inf detected in {col}: {val}"


def test_msft_ttm_dq_isolation(df: pd.DataFrame | None = None) -> None:
    """Confirm quarantined 2016-2017 MSFT filings do not leak into the TTM DQ gate."""
    data = df if df is not None else fetch_signal_snapshot()
    msft = data.loc[data["security_id"] == "US:MSFT"]
    assert len(msft) == 1, "US:MSFT row missing from signal view"
    row = msft.iloc[0]
    assert bool(row["dq_passed"]) is True, (
        f"Expected US:MSFT dq_passed=TRUE, got {row['dq_passed']} "
        f"(errors={row['dq_ttm_error_count']})"
    )
    assert int(row["dq_ttm_error_count"]) == 0


def test_cross_dataset_join_with_signals_macro(client: bigquery.Client | None = None) -> None:
    """Verify zero-copy cross-dataset join in US between signals_equity and signals_macro."""
    bq = client or _get_bq_client()
    sql = f"""
    WITH latest_macro AS (
      SELECT
        region_code,
        as_of_date AS macro_as_of_date,
        phase_label,
        recession_prob
      FROM `{MACRO_VIEW}`
      QUALIFY ROW_NUMBER() OVER (PARTITION BY region_code ORDER BY as_of_date DESC) = 1
    )
    SELECT
      f.market,
      m.region_code,
      m.macro_as_of_date,
      m.phase_label,
      COUNT(*) AS matched_equities,
      ROUND(AVG(f.composite_alpha_z), 4) AS avg_composite_alpha_z
    FROM `{SIGNAL_VIEW}` f
    JOIN latest_macro m
      ON m.region_code = CASE f.market
        WHEN 'US' THEN 'USA'
        WHEN 'IN' THEN 'IND'
        ELSE f.market
      END
    GROUP BY 1, 2, 3, 4
    ORDER BY 1
    """
    joined = _query_df(bq, sql)
    assert len(joined) == 2, f"Expected both US (USA) and IN (IND) macro matches, got:\n{joined}"
    assert int(joined["matched_equities"].sum()) == 192, (
        f"Expected all 192 equities to join cleanly with signals_macro, got:\n{joined}"
    )


def print_audit_summary(df: pd.DataFrame) -> None:
    """Print concise live diagnostics and US/IN Top-5 / Bottom-5 sanity tables."""
    print("\n=== Gold Signal Contract Summary: signals_equity.v1_fundamental_factors ===")
    print(f"Snapshot as_of_date : {df['as_of_date'].iloc[0]}")
    print(f"Total rows          : {len(df)} (distinct security_id: {df['security_id'].nunique()})")
    print(
        f"DQ Passed           : {int(df['dq_passed'].sum())}/{len(df)} "
        f"(TTM errors > 0: {int((df['dq_ttm_error_count'] > 0).sum())}, "
        f"TTM warnings > 0: {int((df['dq_ttm_warning_count'] > 0).sum())})"
    )

    nulls = {c: int(df[c].isna().sum()) for c in Z_SCORE_COLUMNS}
    print(f"Null counts         : {nulls}")

    print("\nCohort counts by (market, analysis_template):")
    cohorts = (
        df.groupby(["market", "analysis_template"], as_index=False)
        .agg(
            n=("security_id", "count"),
            dq_pass=("dq_passed", "sum"),
            null_val=("value_z", lambda s: int(s.isna().sum())),
            null_qual=("quality_z", lambda s: int(s.isna().sum())),
            null_fcf=("fcf_integrity_z", lambda s: int(s.isna().sum())),
            null_comp=("composite_alpha_z", lambda s: int(s.isna().sum())),
            avg_cov=("factor_coverage_pct", "mean"),
        )
        .round(3)
    )
    print(cohorts.to_string(index=False))

    disp_cols = [
        "ticker",
        "canonical_sector",
        "analysis_template",
        "value_z",
        "quality_z",
        "fcf_integrity_z",
        "composite_alpha_z",
        "composite_alpha_pct_rank",
        "factor_coverage_pct",
        "dq_passed",
    ]
    for mkt in ("US", "IN"):
        sub = df.loc[df["market"] == mkt].sort_values("composite_alpha_z", ascending=False)
        print(f"\n--- {mkt}: Top 5 by composite_alpha_z ---")
        print(sub[disp_cols].head(5).round(3).to_string(index=False))
        print(f"\n--- {mkt}: Bottom 5 by composite_alpha_z ---")
        print(sub[disp_cols].tail(5).sort_values("composite_alpha_z", ascending=True).round(3).to_string(index=False))


def main() -> None:
    client = _get_bq_client()
    df = fetch_signal_snapshot(client)
    checks = [
        ("1. Schema & 192-row Grain", lambda: test_signal_schema_and_grain(df)),
        ("2. Z-Score Bounds & Coverage [0,1]", lambda: test_signal_bounds_and_finiteness(df)),
        ("3. Zero BigQuery NaN/Inf", lambda: test_no_bq_nan_or_inf(client)),
        ("4. US:MSFT TTM DQ Isolation", lambda: test_msft_ttm_dq_isolation(df)),
        ("5. Cross-Dataset Join with signals_macro (US)", lambda: test_cross_dataset_join_with_signals_macro(client)),
    ]
    for name, fn in checks:
        fn()
        print(f"[PASS] {name}")
    print_audit_summary(df)


if __name__ == "__main__":
    main()
