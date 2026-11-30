-- =============================================================================
-- Project 5: Cross-Border Equity Fundamentals Warehouse
-- Idempotent BigQuery Dataset & Layer 1 (equity_core) + Operational (equity_raw) DDL
-- Default Project: {project} (an8rok-labs) | Location: US
-- =============================================================================

CREATE SCHEMA IF NOT EXISTS `{project}.equity_raw`
OPTIONS (
  location = "US",
  description = "Operational staging loads, ETL run logs, and data-quality audit results."
);

CREATE SCHEMA IF NOT EXISTS `{project}.equity_core`
OPTIONS (
  location = "US",
  description = "Layer 1 immutable curated base storing atomic accounting primitives and market/macro series (zero pre-baked ratios)."
);

CREATE SCHEMA IF NOT EXISTS `{project}.equity_marts`
OPTIONS (
  location = "US",
  description = "Layer 2 semantic views (v_*) and refreshed star-schema mart tables (mart_*) for Streamlit and Power BI Desktop."
);

-- -----------------------------------------------------------------------------
-- equity_raw: Operational Governance Tables
-- -----------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS `{project}.equity_raw.etl_run_log` (
  run_id STRING NOT NULL,
  started_at TIMESTAMP NOT NULL,
  finished_at TIMESTAMP,
  mode STRING NOT NULL,               -- smoke | full | skip_fundamentals
  status STRING NOT NULL,             -- RUNNING | SUCCESS | PARTIAL_SUCCESS | FAILED
  us_tickers_ok INT64,
  in_tickers_ok INT64,
  failed_tickers ARRAY<STRING>,
  rows_merged_financials INT64,
  rows_merged_market INT64,
  rows_merged_macro INT64,
  duration_sec FLOAT64,
  error_summary STRING
)
OPTIONS (description = "Audit trail of every ETL pipeline execution including per-ticker failures.");

CREATE TABLE IF NOT EXISTS `{project}.equity_raw.dq_audit_results` (
  run_id STRING NOT NULL,
  checked_at TIMESTAMP NOT NULL,
  security_id STRING,
  ticker STRING,
  market STRING,
  period_end_date DATE,
  period_type STRING,
  rule_name STRING NOT NULL,          -- bs_identity_check | positive_revenue_assets | non_negative_capex | freshness_*
  severity STRING NOT NULL,           -- ERROR | WARN | INFO
  passed BOOL NOT NULL,
  observed_value FLOAT64,
  threshold FLOAT64,
  details STRING
)
PARTITION BY DATE(checked_at)
CLUSTER BY rule_name, passed, market
OPTIONS (description = "Automated data-quality gate results recorded before updating Layer 1 and Layer 2 marts.");

-- -----------------------------------------------------------------------------
-- equity_core: Layer 1 Dimensions & Fact Tables (Zero Pre-Baked Ratios)
-- -----------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS `{project}.equity_core.dim_security` (
  security_id STRING NOT NULL,        -- e.g., US:MSFT, IN:TCS.NS
  ticker STRING NOT NULL,
  company_name STRING,
  market STRING NOT NULL,             -- US | IN
  exchange STRING NOT NULL,
  currency STRING NOT NULL,           -- USD | INR
  canonical_sector STRING NOT NULL,
  native_sector STRING NOT NULL,
  native_macro_sector STRING NOT NULL,
  analysis_template STRING NOT NULL,  -- CORPORATE_NON_FIN | FINANCIAL_INSTITUTIONS | REAL_ESTATE_REIT
  seed_cap_tier STRING NOT NULL,      -- MEGA_LARGE | MID | SMALL
  primary_cik STRING,
  cik_aliases ARRAY<STRING>,
  is_smoke BOOL NOT NULL,
  is_active BOOL NOT NULL,
  updated_at TIMESTAMP NOT NULL
)
CLUSTER BY market, canonical_sector, ticker
OPTIONS (description = "Security master dimension populated from config/universe.yaml.");

CREATE TABLE IF NOT EXISTS `{project}.equity_core.dim_sector_map` (
  market STRING NOT NULL,
  native_macro_sector STRING NOT NULL,
  native_sector STRING NOT NULL,
  canonical_sector STRING NOT NULL,
  default_template STRING NOT NULL,
  updated_at TIMESTAMP NOT NULL
)
CLUSTER BY market, canonical_sector
OPTIONS (description = "Crosswalk mapping all 11 US GICS sectors and 12 NSE Macro / 22 NSE sectors into 11 Canonical Sectors.");

CREATE TABLE IF NOT EXISTS `{project}.equity_core.fact_financials_canonical` (
  security_id STRING NOT NULL,
  ticker STRING NOT NULL,
  market STRING NOT NULL,
  currency STRING NOT NULL,
  period_end_date DATE NOT NULL,
  period_type STRING NOT NULL,        -- FY | Q1 | Q2 | Q3 | Q4
  fiscal_year INT64,
  filing_date DATE,
  source_system STRING NOT NULL,      -- manual_backfill | sec_edgar | yfinance | yfinance_fallback
  source_priority INT64 NOT NULL,     -- 1 = highest (sec_edgar / manual_backfill), 2 = yfinance
  is_decumulated BOOL NOT NULL,
  -- Atomic Income Statement Primitives
  revenue FLOAT64,
  cogs FLOAT64,
  ebit FLOAT64,
  da FLOAT64,
  interest_expense FLOAT64,           -- Gross interest expense (never net non-op interest)
  interest_net_nonop FLOAT64,         -- Signed net non-operating interest income/(expense)
  pretax_income FLOAT64,
  tax_expense FLOAT64,
  net_income FLOAT64,
  shares_diluted FLOAT64,
  -- Atomic Balance Sheet Primitives
  cash FLOAT64,
  receivables FLOAT64,
  inventory FLOAT64,
  payables FLOAT64,
  current_assets FLOAT64,
  current_liabilities FLOAT64,
  short_term_debt FLOAT64,
  long_term_debt FLOAT64,
  total_assets FLOAT64,
  total_liabilities FLOAT64,
  total_equity_parent FLOAT64,        -- Common / Stockholders' equity (parent)
  total_equity_total FLOAT64,         -- Gross of minority / noncontrolling interest
  -- Atomic Cash Flow Primitives
  cfo FLOAT64,
  capex FLOAT64,                      -- Strictly non-negative cash outflow (>= 0)
  ingested_at TIMESTAMP NOT NULL
)
PARTITION BY period_end_date
CLUSTER BY market, ticker, period_type
OPTIONS (description = "Layer 1 canonical atomic financial statements across US (EDGAR) and India (yfinance + backfill).");

CREATE TABLE IF NOT EXISTS `{project}.equity_core.fact_market_daily` (
  security_id STRING NOT NULL,
  ticker STRING NOT NULL,
  market STRING NOT NULL,
  currency STRING NOT NULL,
  trade_date DATE NOT NULL,
  close_price FLOAT64,
  adj_close FLOAT64,
  volume FLOAT64,
  shares_outstanding FLOAT64,
  market_cap_local FLOAT64,
  ingested_at TIMESTAMP NOT NULL
)
PARTITION BY trade_date
CLUSTER BY market, ticker
OPTIONS (description = "Layer 1 daily market prices, adjusted close, and local-currency market capitalization.");

-- Clustered (not daily-partitioned) because FRED DGS10 spans >16,000 dates since 1962 (>10,000 BQ partition cap).
CREATE TABLE IF NOT EXISTS `{project}.equity_core.fact_macro_benchmarks` (
  series_id STRING NOT NULL,          -- USDINR=X | ^GSPC | ^NSEI | DGS10 | INDIRLTLT01STM
  obs_date DATE NOT NULL,
  value FLOAT64 NOT NULL,
  unit STRING NOT NULL,               -- FX | INDEX | PCT
  frequency STRING NOT NULL,          -- DAILY | MONTHLY
  ingested_at TIMESTAMP NOT NULL
)
CLUSTER BY series_id, obs_date
OPTIONS (description = "Layer 1 cross-border FX, benchmark index levels, and sovereign 10Y risk-free yields.");

CREATE TABLE IF NOT EXISTS `{project}.equity_core.fact_market_beta` (
  security_id STRING NOT NULL,
  ticker STRING NOT NULL,
  market STRING NOT NULL,
  as_of_date DATE NOT NULL,
  benchmark_symbol STRING NOT NULL,   -- ^GSPC | ^NSEI
  beta_raw FLOAT64,
  beta_blume FLOAT64,                 -- (2/3)*beta_raw + (1/3)
  obs_weeks INT64,
  r_squared FLOAT64,
  ingested_at TIMESTAMP NOT NULL
)
CLUSTER BY market, ticker
OPTIONS (description = "Empirical 2-year weekly OLS Beta vs local market index with Blume shrinkage.");
