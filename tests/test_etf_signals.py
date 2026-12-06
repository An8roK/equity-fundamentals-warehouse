"""Live verification suite for the isolated Global Macro ETF Gold lane:
an8rok-labs.signals_market.v1_etf_universe & v1_etf_prices_daily (location: US).

Verifies:
  1. Schema, clustering, 28-ETF grain & DQ governance.
  2. Valid [0, 1] weights/expense ratios & drawdown/valuation bounds.
  3. Finite quantitative metrics (zero BigQuery NaN/Inf) & duration ordering.
  4. Zero schema impact on equity_marts and signals_equity.v1_fundamental_factors.
  5. Live zero-copy BigQuery join covering all 13 signals_macro regions.
  6. Offline guard ensuring empty/partial Yahoo frames never overwrite BigQuery.

Run directly (`python tests/test_etf_signals.py`) or via pytest.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Final

import numpy as np
import pandas as pd
from google.cloud import bigquery

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from src.etf_pipeline import (
    ETF_PRICES_COLUMNS,
    ETF_UNIVERSE_COLUMNS,
    load_etf_universe,
    publish_signals_market,
)
from tests.test_signal_contract import EXPECTED_COLUMNS as EQUITY_SIGNAL_COLUMNS

PROJECT_ID: Final[str] = os.getenv("GCP_PROJECT_ID", "an8rok-labs")
BQ_LOCATION: Final[str] = os.getenv("BQ_LOCATION", "US")
ETF_UNIVERSE_TABLE: Final[str] = f"{PROJECT_ID}.signals_market.v1_etf_universe"
ETF_PRICES_TABLE: Final[str] = f"{PROJECT_ID}.signals_market.v1_etf_prices_daily"
MACRO_VIEW: Final[str] = f"{PROJECT_ID}.signals_macro.v1_cycle_phase_monthly"
EQUITY_SIGNAL_VIEW: Final[str] = f"{PROJECT_ID}.signals_equity.v1_fundamental_factors"

UNIT_INTERVAL_COLUMNS: Final[list[str]] = [
    "expense_ratio",
    "dividend_yield",
    "top_sector_weight",
    "equity_weight",
    "bond_weight",
    "ig_bond_pct",
    "beta_r_squared",
]

FINITE_METRIC_COLUMNS: Final[list[str]] = [
    "latest_close",
    "latest_adj_close",
    "beta_raw",
    "beta_blume",
    "beta_r_squared",
    "rate_beta_10y",
    "vol_252d",
    "return_1m",
    "return_3m",
    "return_1y",
    "return_3y_cagr",
    "sharpe_1y",
    "max_drawdown_1y",
    "max_drawdown_3y",
    "expense_ratio",
    "aum_usd",
    "dividend_yield",
    "holdings_turnover",
    "pe_ratio",
    "pb_ratio",
    "top_sector_weight",
    "equity_weight",
    "bond_weight",
    "ig_bond_pct",
]


def _get_bq_client() -> bigquery.Client:
    return bigquery.Client(project=PROJECT_ID, location=BQ_LOCATION)


def _query_df(client: bigquery.Client, sql: str) -> pd.DataFrame:
    job_config = bigquery.QueryJobConfig(labels={"datacloud": "antigravity"})
    job = client.query(sql, job_config=job_config, location=BQ_LOCATION)
    return job.to_dataframe(create_bqstorage_client=False)


def fetch_etf_universe_snapshot(client: bigquery.Client | None = None) -> pd.DataFrame:
    bq = client or _get_bq_client()
    return _query_df(bq, f"SELECT * FROM `{ETF_UNIVERSE_TABLE}` ORDER BY ticker")


def test_etf_schema_clustering_and_grain(
    client: bigquery.Client | None = None,
    df: pd.DataFrame | None = None,
) -> None:
    """Verify exact schemas, clustering on v1_etf_prices_daily, and 28-ETF grain."""
    bq = client or _get_bq_client()
    data = df if df is not None else fetch_etf_universe_snapshot(bq)
    cfg_etfs = load_etf_universe()
    expected_tickers = {e.ticker for e in cfg_etfs}

    assert len(cfg_etfs) == 28, f"Expected 28 configured ETFs, got {len(cfg_etfs)}"
    assert list(data.columns) == ETF_UNIVERSE_COLUMNS, (
        f"v1_etf_universe schema mismatch.\nExpected: {ETF_UNIVERSE_COLUMNS}\nGot: {list(data.columns)}"
    )
    assert len(data) == 28, f"Expected 28 rows in v1_etf_universe, got {len(data)}"
    assert set(data["ticker"]) == expected_tickers
    assert data["as_of_date"].nunique() == 1, "as_of_date must be uniform across v1_etf_universe"
    assert set(data["contract_version"].dropna().unique()) == {"v1"}
    assert bool(data["dq_passed"].all()) is True, (
        f"All 28 core ETFs must pass DQ; failing: {data.loc[~data['dq_passed'], 'ticker'].tolist()}"
    )

    prices_tbl = bq.get_table(ETF_PRICES_TABLE)
    assert [f.name for f in prices_tbl.schema] == ETF_PRICES_COLUMNS
    assert list(prices_tbl.clustering_fields or []) == ["ticker", "trade_date"], (
        f"Expected clustering ['ticker', 'trade_date'], got {prices_tbl.clustering_fields}"
    )

    price_stats = _query_df(
        bq,
        f"""
        SELECT
          ticker,
          COUNT(*) AS row_count,
          MIN(close) AS min_close,
          MIN(adj_close) AS min_adj_close
        FROM `{ETF_PRICES_TABLE}`
        GROUP BY ticker
        """,
    )
    assert set(price_stats["ticker"]) == expected_tickers
    assert (price_stats["row_count"] >= 252).all(), "Every ETF must have >= 252 daily price rows"
    assert (price_stats["min_close"] > 0).all()
    assert (price_stats["min_adj_close"] > 0).all()


def test_etf_weights_expense_ratios_and_bounds(df: pd.DataFrame | None = None) -> None:
    """Verify valid [0, 1] weights/expense ratios, drawdowns in [-1, 0], and valuation bounds."""
    data = df if df is not None else fetch_etf_universe_snapshot()

    assert data["expense_ratio"].notna().all(), "expense_ratio must be non-null for all ETFs"
    assert (data["expense_ratio"].astype(float) < 0.05).all(), (
        "expense_ratio must be stored in decimal (e.g., 0.000945), not percent"
    )

    for col in UNIT_INTERVAL_COLUMNS:
        vals = data[col].dropna().astype(float)
        assert (vals >= 0.0 - 1e-9).all() and (vals <= 1.0 + 1e-9).all(), (
            f"{col} outside [0, 1]: min={vals.min()}, max={vals.max()}"
        )

    assert (data["vol_252d"].dropna().astype(float) > 0.0).all()

    for dd_col in ("max_drawdown_1y", "max_drawdown_3y"):
        dd = data[dd_col].dropna().astype(float)
        assert (dd >= -1.0 - 1e-9).all() and (dd <= 1e-9).all(), (
            f"{dd_col} outside [-1, 0]: min={dd.min()}, max={dd.max()}"
        )
    both_dd = data.dropna(subset=["max_drawdown_1y", "max_drawdown_3y"])
    assert (both_dd["max_drawdown_3y"] <= both_dd["max_drawdown_1y"] + 1e-9).all()

    for mult_col in ("pe_ratio", "pb_ratio"):
        vals = data[mult_col].dropna().astype(float)
        assert (vals >= 1.0).all(), f"{mult_col} has unexpected sub-1.0 value: min={vals.min()}"

    # Empirical duration ordering sanity check: TLT < IEF < SHV (more negative rate beta for longer duration)
    rb = data.set_index("ticker")["rate_beta_10y"]
    assert float(rb["TLT"]) < float(rb["IEF"]) < float(rb["SHV"]), (
        f"Expected duration ordering TLT < IEF < SHV, got TLT={rb['TLT']}, IEF={rb['IEF']}, SHV={rb['SHV']}"
    )


def test_etf_finite_metrics_and_no_bq_nan_inf(
    client: bigquery.Client | None = None,
    df: pd.DataFrame | None = None,
) -> None:
    """Verify finite metrics in Python and zero BigQuery IS_NAN / IS_INF in both tables."""
    bq = client or _get_bq_client()
    data = df if df is not None else fetch_etf_universe_snapshot(bq)

    for col in FINITE_METRIC_COLUMNS:
        non_null = data[col].dropna().astype(float)
        assert np.isfinite(non_null).all(), f"Non-finite values in v1_etf_universe.{col}"

    checks_u = ",\n      ".join(
        f"COUNTIF(IS_NAN({c}) OR IS_INF({c})) AS bad_{c}" for c in FINITE_METRIC_COLUMNS
    )
    res_u = _query_df(bq, f"SELECT {checks_u} FROM `{ETF_UNIVERSE_TABLE}`").iloc[0]
    for col, val in res_u.items():
        assert int(val) == 0, f"BigQuery NaN/Inf in v1_etf_universe.{col}: {val}"

    res_p = _query_df(
        bq,
        f"""
        SELECT
          COUNTIF(IS_NAN(open) OR IS_INF(open)) AS bad_open,
          COUNTIF(IS_NAN(high) OR IS_INF(high)) AS bad_high,
          COUNTIF(IS_NAN(low) OR IS_INF(low)) AS bad_low,
          COUNTIF(IS_NAN(close) OR IS_INF(close)) AS bad_close,
          COUNTIF(IS_NAN(adj_close) OR IS_INF(adj_close)) AS bad_adj_close,
          COUNTIF(IS_NAN(daily_return) OR IS_INF(daily_return)) AS bad_daily_return
        FROM `{ETF_PRICES_TABLE}`
        """,
    ).iloc[0]
    for col, val in res_p.items():
        assert int(val) == 0, f"BigQuery NaN/Inf in v1_etf_prices_daily.{col}: {val}"


def test_zero_schema_impact_on_existing_single_stock_tables(
    client: bigquery.Client | None = None,
) -> None:
    """Confirm equity_marts and signals_equity.v1_fundamental_factors are completely untouched."""
    bq = client or _get_bq_client()
    marts = _query_df(
        bq,
        f"""
        SELECT table_name, table_type
        FROM `{PROJECT_ID}.equity_marts.INFORMATION_SCHEMA.TABLES`
        ORDER BY table_name
        """,
    )
    expected_marts = {
        "mart_cross_border_valuation",
        "mart_fcff_reconciliation",
        "mart_quality_dupont",
        "mart_ttm_financials",
        "v_cross_border_valuation",
        "v_fcff_reconciliation",
        "v_quality_dupont",
        "v_ttm_financials",
    }
    assert set(marts["table_name"]) == expected_marts, (
        f"Unexpected tables in equity_marts: {set(marts['table_name'])}"
    )

    sig_tbl = bq.get_table(EQUITY_SIGNAL_VIEW)
    assert [f.name for f in sig_tbl.schema] == EQUITY_SIGNAL_COLUMNS
    cnt = int(_query_df(bq, f"SELECT COUNT(*) AS n FROM `{EQUITY_SIGNAL_VIEW}`").iloc[0]["n"])
    assert cnt == 192, f"Expected 192 rows in signals_equity.v1_fundamental_factors, got {cnt}"


def test_live_13_region_join_with_signals_macro(
    client: bigquery.Client | None = None,
) -> None:
    """Verify live BigQuery join between signals_market and signals_macro covers all 13 regions."""
    bq = client or _get_bq_client()
    macro_regions_df = _query_df(
        bq,
        f"SELECT DISTINCT region_code FROM `{MACRO_VIEW}` ORDER BY region_code",
    )
    macro_regions = set(macro_regions_df["region_code"])
    assert len(macro_regions) == 13, f"Expected 13 live macro regions, got {len(macro_regions)}"

    join_sql = f"""
    WITH latest_macro AS (
      SELECT
        region_code,
        region_name,
        as_of_date AS macro_as_of_date,
        phase_label
      FROM `{MACRO_VIEW}`
      QUALIFY ROW_NUMBER() OVER (PARTITION BY region_code ORDER BY as_of_date DESC) = 1
    )
    SELECT
      m.region_code,
      m.region_name,
      m.phase_label,
      COUNT(e.ticker) AS matched_etfs,
      STRING_AGG(e.ticker, ', ' ORDER BY e.ticker) AS tickers
    FROM latest_macro m
    INNER JOIN `{ETF_UNIVERSE_TABLE}` e
      ON e.region_code = m.region_code
    GROUP BY 1, 2, 3
    ORDER BY 1
    """
    joined = _query_df(bq, join_sql)
    matched_regions = set(joined["region_code"])
    assert matched_regions == macro_regions, (
        f"Missing macro regions in ETF join: {sorted(macro_regions - matched_regions)}"
    )
    assert len(joined) == 13


def test_empty_or_partial_frame_guard() -> None:
    """Ensure publish_signals_market refuses to overwrite BigQuery on empty or partial Yahoo frames."""
    empty = pd.DataFrame()
    for bad_prices, bad_univ in (
        (empty, empty),
        (pd.DataFrame({"ticker": ["SPY", "IEF"]}), pd.DataFrame({"ticker": ["SPY", "IEF"]})),
    ):
        try:
            publish_signals_market(
                client=None,  # type: ignore[arg-type]
                project_id=PROJECT_ID,
                location=BQ_LOCATION,
                prices_df=bad_prices,
                universe_df=bad_univ,
                expected_etf_count=28,
            )
            raise AssertionError("Expected RuntimeError for empty/partial Yahoo frame")
        except RuntimeError:
            pass


def main() -> None:
    client = _get_bq_client()
    df = fetch_etf_universe_snapshot(client)
    checks = [
        ("1. Schema, Clustering & 28-ETF Grain", lambda: test_etf_schema_clustering_and_grain(client, df)),
        ("2. Weights/Expense Ratios [0,1] & Bounds", lambda: test_etf_weights_expense_ratios_and_bounds(df)),
        ("3. Finite Metrics & Zero BigQuery NaN/Inf", lambda: test_etf_finite_metrics_and_no_bq_nan_inf(client, df)),
        ("4. Zero Schema Impact on equity_marts / signals_equity", lambda: test_zero_schema_impact_on_existing_single_stock_tables(client)),
        ("5. Live 13-Region Join with signals_macro", lambda: test_live_13_region_join_with_signals_macro(client)),
        ("6. Empty/Partial Yahoo Frame Guard", test_empty_or_partial_frame_guard),
    ]
    for name, fn in checks:
        fn()
        print(f"[PASS] {name}")

    sample_tickers = ["SPY", "INDA", "EWJ", "IEF", "TLT", "HYG", "GLD", "SHV"]
    sub = df.set_index("ticker").loc[sample_tickers].reset_index()
    disp = [
        "ticker",
        "asset_class",
        "region_code",
        "beta_blume",
        "rate_beta_10y",
        "return_1y",
        "return_3y_cagr",
        "vol_252d",
        "sharpe_1y",
        "max_drawdown_1y",
        "expense_ratio",
        "pe_ratio",
        "pb_ratio",
        "dividend_yield",
        "ig_bond_pct",
    ]
    print("\n=== Sample ETF Comparison (SPY, INDA, EWJ, IEF, TLT, HYG, GLD, SHV) ===")
    print(sub[disp].round(4).to_string(index=False))


if __name__ == "__main__":
    main()
