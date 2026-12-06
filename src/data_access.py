"""Cached read-only BigQuery data-access layer for the Streamlit Research Workbench.

Wraps mart, dimension, and governance reads in @st.cache_data(ttl=3600) so all
filtering, sorting, and tab transitions run purely in memory (zero extra BigQuery
scans) within a 512Mi RAM Cloud Run container. Supports an optional local Parquet
snapshot fallback via OFFLINE_SNAPSHOT_DIR for air-gapped testing.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pandas as pd
import streamlit as st

from src.bq_client import WarehouseBQClient
from src.config import RuntimeSettings


def _offline_dir() -> Path | None:
    raw = os.getenv("OFFLINE_SNAPSHOT_DIR", "").strip()
    if not raw:
        return None
    p = Path(raw)
    return p if p.exists() else None


@st.cache_resource
def get_bq_client() -> WarehouseBQClient:
    """Reuse a single BigQuery client / HTTP pool across cached queries."""
    return WarehouseBQClient(RuntimeSettings())


def _read_table_or_snapshot(
    snapshot_name: str,
    sql: str,
) -> pd.DataFrame:
    off_dir = _offline_dir()
    if off_dir is not None:
        pq = off_dir / f"{snapshot_name}.parquet"
        if pq.exists():
            return pd.read_parquet(pq)
    bq = get_bq_client()
    return bq.query_df(sql)


@st.cache_data(ttl=3600, show_spinner=False)
def load_warehouse_snapshot() -> dict[str, pd.DataFrame]:
    """Load Layer 1 dimensions and all 4 Layer 2 materialized marts once per hour.

    Returns a dictionary with individual tables plus a pre-joined `screener`
    master DataFrame for zero-query in-memory filtering across Tabs 1-3.
    """
    dim_security = _read_table_or_snapshot(
        "dim_security",
        "SELECT * FROM `{project}.equity_core.dim_security` WHERE is_active = TRUE",
    )
    dim_sector_map = _read_table_or_snapshot(
        "dim_sector_map",
        "SELECT * FROM `{project}.equity_core.dim_sector_map`",
    )
    mart_ttm = _read_table_or_snapshot(
        "mart_ttm_financials",
        "SELECT * FROM `{project}.equity_marts.mart_ttm_financials`",
    )
    mart_fcff = _read_table_or_snapshot(
        "mart_fcff_reconciliation",
        "SELECT * FROM `{project}.equity_marts.mart_fcff_reconciliation`",
    )
    mart_quality = _read_table_or_snapshot(
        "mart_quality_dupont",
        "SELECT * FROM `{project}.equity_marts.mart_quality_dupont`",
    )
    mart_valuation = _read_table_or_snapshot(
        "mart_cross_border_valuation",
        "SELECT * FROM `{project}.equity_marts.mart_cross_border_valuation`",
    )

    # Assemble master screener table in memory (1 row per security_id)
    fcff_cols = [
        "security_id",
        "effective_tax_rate",
        "nopat",
        "delta_receivables",
        "delta_inventory",
        "delta_payables",
        "delta_nwc",
        "fcff_nopat",
        "fcff_cfo",
        "after_tax_interest",
        "fcff_reconciliation_diff",
        "reconciliation_gap_pct",
    ]
    qual_cols = [
        "security_id",
        "tax_burden",
        "interest_burden",
        "ebit_margin",
        "asset_turnover",
        "financial_leverage",
        "dupont_roe_product",
        "ebitda",
        "cfo_to_ebitda",
        "fcff_to_nopat",
        "sloan_accruals_ratio",
        "f_roa",
        "f_cfo",
        "f_delta_roa",
        "f_accrual",
        "f_delta_leverage",
        "f_delta_liquidity",
        "f_no_dilution",
        "f_delta_gross_margin",
        "f_delta_asset_turnover",
        "piotroski_max_score",
    ]
    ttm_extra_cols = [
        "security_id",
        "revenue",
        "cogs",
        "ebit",
        "da",
        "interest_expense",
        "interest_net_nonop",
        "pretax_income",
        "tax_expense",
        "net_income",
        "cfo",
        "capex",
        "cash",
        "total_assets",
        "total_liabilities",
        "total_equity_parent",
        "total_equity_total",
        "latest_filing_date",
        "primary_source_system",
    ]

    screener = mart_valuation.copy()
    if not screener.empty and not mart_ttm.empty:
        avail_ttm = [c for c in ttm_extra_cols if c in mart_ttm.columns]
        screener = screener.merge(mart_ttm[avail_ttm], on="security_id", how="left")
    if not screener.empty and not mart_fcff.empty:
        avail_fcff = [c for c in fcff_cols if c in mart_fcff.columns]
        screener = screener.merge(mart_fcff[avail_fcff], on="security_id", how="left")
    if not screener.empty and not mart_quality.empty:
        avail_qual = [c for c in qual_cols if c in mart_quality.columns]
        screener = screener.merge(mart_quality[avail_qual], on="security_id", how="left")

    return {
        "dim_security": dim_security,
        "dim_sector_map": dim_sector_map,
        "mart_ttm": mart_ttm,
        "mart_fcff": mart_fcff,
        "mart_quality": mart_quality,
        "mart_valuation": mart_valuation,
        "screener": screener,
    }


@st.cache_data(ttl=3600, show_spinner=False)
def load_company_history(security_id: str) -> pd.DataFrame:
    """Fetch multi-year annual (FY) history for a single security (clustered lookup)."""
    safe_id = security_id.replace("'", "")
    sql = f"""
    SELECT
      security_id,
      ticker,
      market,
      currency,
      period_end_date,
      fiscal_year,
      filing_date,
      source_system,
      revenue,
      cogs,
      ebit,
      da,
      interest_expense,
      interest_net_nonop,
      pretax_income,
      tax_expense,
      net_income,
      shares_diluted,
      cash,
      receivables,
      inventory,
      payables,
      short_term_debt,
      long_term_debt,
      total_assets,
      total_liabilities,
      total_equity_parent,
      total_equity_total,
      cfo,
      capex
    FROM `{{project}}.equity_core.fact_financials_canonical`
    WHERE security_id = '{safe_id}'
      AND period_type = 'FY'
    ORDER BY period_end_date ASC
    """
    df = _read_table_or_snapshot(f"hist_{safe_id.replace(':', '_')}", sql)
    if not df.empty:
        df["period_end_date"] = pd.to_datetime(df["period_end_date"])
    return df


@st.cache_data(ttl=3600, show_spinner=False)
def load_peer_fy_histories(security_ids: tuple[str, ...]) -> pd.DataFrame:
    """Fetch recent FY flow rows for a small peer set (used for 3Y normalized FCFF margin)."""
    if not security_ids:
        return pd.DataFrame()
    quoted = ", ".join(f"'{s.replace(chr(39), '')}'" for s in security_ids)
    sql = f"""
    SELECT
      security_id,
      ticker,
      market,
      period_end_date,
      fiscal_year,
      revenue,
      ebit,
      interest_expense,
      pretax_income,
      tax_expense,
      cfo,
      capex
    FROM `{{project}}.equity_core.fact_financials_canonical`
    WHERE security_id IN ({quoted})
      AND period_type = 'FY'
    ORDER BY security_id, period_end_date DESC
    """
    df = _read_table_or_snapshot("peer_fy_histories", sql)
    if not df.empty:
        df["period_end_date"] = pd.to_datetime(df["period_end_date"])
    return df


@st.cache_data(ttl=3600, show_spinner=False)
def load_warehouse_health() -> dict[str, Any]:
    """Fetch live table row counts, ETL run log, DQ audit pass rates & exceptions."""
    counts_sql = """
    SELECT 'equity_core' AS dataset, 'dim_security' AS table_name, COUNT(*) AS row_count FROM `{project}.equity_core.dim_security`
    UNION ALL SELECT 'equity_core', 'dim_sector_map', COUNT(*) FROM `{project}.equity_core.dim_sector_map`
    UNION ALL SELECT 'equity_core', 'fact_financials_canonical', COUNT(*) FROM `{project}.equity_core.fact_financials_canonical`
    UNION ALL SELECT 'equity_core', 'fact_market_daily', COUNT(*) FROM `{project}.equity_core.fact_market_daily`
    UNION ALL SELECT 'equity_core', 'fact_macro_benchmarks', COUNT(*) FROM `{project}.equity_core.fact_macro_benchmarks`
    UNION ALL SELECT 'equity_core', 'fact_market_beta', COUNT(*) FROM `{project}.equity_core.fact_market_beta`
    UNION ALL SELECT 'equity_marts', 'mart_ttm_financials', COUNT(*) FROM `{project}.equity_marts.mart_ttm_financials`
    UNION ALL SELECT 'equity_marts', 'mart_fcff_reconciliation', COUNT(*) FROM `{project}.equity_marts.mart_fcff_reconciliation`
    UNION ALL SELECT 'equity_marts', 'mart_quality_dupont', COUNT(*) FROM `{project}.equity_marts.mart_quality_dupont`
    UNION ALL SELECT 'equity_marts', 'mart_cross_border_valuation', COUNT(*) FROM `{project}.equity_marts.mart_cross_border_valuation`
    UNION ALL SELECT 'equity_raw', 'etl_run_log', COUNT(*) FROM `{project}.equity_raw.etl_run_log`
    UNION ALL SELECT 'equity_raw', 'dq_audit_results', COUNT(*) FROM `{project}.equity_raw.dq_audit_results`
    ORDER BY dataset, table_name
    """
    run_log_sql = """
    SELECT
      run_id,
      started_at,
      finished_at,
      mode,
      status,
      us_tickers_ok,
      in_tickers_ok,
      ARRAY_LENGTH(failed_tickers) AS failed_count,
      ARRAY_TO_STRING(failed_tickers, ', ') AS failed_tickers_list,
      rows_merged_financials,
      rows_merged_market,
      rows_merged_macro,
      duration_sec,
      error_summary
    FROM `{project}.equity_raw.etl_run_log`
    ORDER BY started_at DESC
    LIMIT 15
    """
    dq_summary_sql = """
    WITH latest_run AS (
      SELECT run_id
      FROM `{project}.equity_raw.dq_audit_results`
      ORDER BY checked_at DESC
      LIMIT 1
    )
    SELECT
      rule_name,
      severity,
      COUNT(*) AS total_checks,
      COUNTIF(passed) AS passed_checks,
      COUNTIF(NOT passed) AS failed_checks,
      ROUND(100.0 * SAFE_DIVIDE(COUNTIF(passed), COUNT(*)), 2) AS pass_rate_pct
    FROM `{project}.equity_raw.dq_audit_results`
    WHERE run_id = (SELECT run_id FROM latest_run)
    GROUP BY rule_name, severity
    ORDER BY severity, rule_name
    """
    dq_exceptions_sql = """
    WITH latest_run AS (
      SELECT run_id
      FROM `{project}.equity_raw.dq_audit_results`
      ORDER BY checked_at DESC
      LIMIT 1
    )
    SELECT
      ticker,
      market,
      period_end_date,
      period_type,
      rule_name,
      severity,
      ROUND(observed_value, 4) AS observed_value,
      threshold,
      details
    FROM `{project}.equity_raw.dq_audit_results`
    WHERE run_id = (SELECT run_id FROM latest_run)
      AND NOT passed
    ORDER BY ticker, period_end_date DESC
    LIMIT 200
    """
    freshness_sql = """
    SELECT
      (SELECT MAX(filing_date) FROM `{project}.equity_core.fact_financials_canonical`) AS latest_filing_date,
      (SELECT MAX(trade_date) FROM `{project}.equity_core.fact_market_daily`) AS latest_price_date,
      (SELECT MAX(obs_date) FROM `{project}.equity_core.fact_macro_benchmarks` WHERE series_id = 'USDINR=X') AS latest_fx_date,
      (SELECT MAX(obs_date) FROM `{project}.equity_core.fact_macro_benchmarks` WHERE series_id = 'DGS10') AS latest_us_rf_date,
      (SELECT MAX(obs_date) FROM `{project}.equity_core.fact_macro_benchmarks` WHERE series_id = 'INDIRLTLT01STM') AS latest_in_rf_date,
      (SELECT COUNT(*) FROM `{project}.equity_core.fact_financials_canonical` WHERE source_system = 'manual_backfill') AS backfill_rows,
      (SELECT COUNT(*) FROM `{project}.equity_core.fact_financials_canonical` WHERE source_system = 'yfinance_fallback') AS us_fallback_rows
    """

    return {
        "row_counts": _read_table_or_snapshot("health_row_counts", counts_sql),
        "run_log": _read_table_or_snapshot("health_run_log", run_log_sql),
        "dq_summary": _read_table_or_snapshot("health_dq_summary", dq_summary_sql),
        "dq_exceptions": _read_table_or_snapshot("health_dq_exceptions", dq_exceptions_sql),
        "freshness": _read_table_or_snapshot("health_freshness", freshness_sql),
    }


@st.cache_data(ttl=3600, show_spinner=False)
def load_etf_universe() -> pd.DataFrame:
    """Load the read-only Gold Global Macro ETF comparison table (`signals_market.v1_etf_universe`)."""
    sql = """
    SELECT *
    FROM `{project}.signals_market.v1_etf_universe`
    ORDER BY asset_class, region_code, ticker
    """
    return _read_table_or_snapshot("v1_etf_universe", sql)
