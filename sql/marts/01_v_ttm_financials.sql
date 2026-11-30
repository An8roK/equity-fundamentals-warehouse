-- =============================================================================
-- Layer 2 Mart 1: Standardized Trailing-Twelve-Month (TTM) Financials
-- Standardizes US (Dec/Sep/Jun FYE) and India (Mar FYE) calendars, explicitly
-- tagging ttm_method = QUARTERLY_SUM vs. FY_FALLBACK when quarterly CF/D&A is absent.
-- =============================================================================

CREATE OR REPLACE VIEW `{project}.equity_marts.v_ttm_financials` AS
WITH ranked_q AS (
  SELECT
    f.*,
    ROW_NUMBER() OVER (
      PARTITION BY f.security_id
      ORDER BY f.period_end_date DESC, f.source_priority ASC, f.filing_date DESC
    ) AS q_rn
  FROM `{project}.equity_core.fact_financials_canonical` f
  WHERE f.period_type IN ('Q1', 'Q2', 'Q3', 'Q4')
),
q_window AS (
  SELECT
    security_id,
    COUNT(*) AS q_count,
    MAX(period_end_date) AS q_max_date,
    MIN(period_end_date) AS q_min_date,
    DATE_DIFF(MAX(period_end_date), MIN(period_end_date), DAY) AS q_span_days,
    MAX(filing_date) AS q_latest_filing_date,
    COUNTIF(revenue IS NOT NULL) AS q_rev_cnt,
    COUNTIF(cfo IS NOT NULL) AS q_cfo_cnt,
    COUNTIF(capex IS NOT NULL) AS q_capex_cnt,
    COUNTIF(da IS NOT NULL) AS q_da_cnt,
    SUM(revenue) AS q_revenue,
    SUM(cogs) AS q_cogs,
    SUM(ebit) AS q_ebit,
    SUM(da) AS q_da,
    SUM(interest_expense) AS q_interest_expense,
    SUM(interest_net_nonop) AS q_interest_net_nonop,
    SUM(pretax_income) AS q_pretax_income,
    SUM(tax_expense) AS q_tax_expense,
    SUM(net_income) AS q_net_income,
    SUM(cfo) AS q_cfo,
    SUM(capex) AS q_capex,
    AVG(shares_diluted) AS q_shares_diluted
  FROM ranked_q
  WHERE q_rn <= 4
  GROUP BY security_id
),
ranked_fy AS (
  SELECT
    f.*,
    ROW_NUMBER() OVER (
      PARTITION BY f.security_id
      ORDER BY f.period_end_date DESC, f.source_priority ASC, f.filing_date DESC
    ) AS fy_rn
  FROM `{project}.equity_core.fact_financials_canonical` f
  WHERE f.period_type = 'FY'
),
fy_latest AS (
  SELECT * FROM ranked_fy WHERE fy_rn = 1
),
fy_prior AS (
  SELECT * FROM ranked_fy WHERE fy_rn = 2
),
-- Latest balance sheet point-in-time snapshot per security
bs_all AS (
  SELECT
    f.security_id,
    f.period_end_date,
    f.period_type,
    f.cash,
    f.receivables,
    f.inventory,
    f.payables,
    f.current_assets,
    f.current_liabilities,
    f.short_term_debt,
    f.long_term_debt,
    f.total_assets,
    f.total_liabilities,
    f.total_equity_parent,
    f.total_equity_total,
    ROW_NUMBER() OVER (
      PARTITION BY f.security_id
      ORDER BY f.period_end_date DESC, f.source_priority ASC
    ) AS bs_rn
  FROM `{project}.equity_core.fact_financials_canonical` f
  WHERE f.total_assets IS NOT NULL
),
bs_latest_any AS (
  SELECT * FROM bs_all WHERE bs_rn = 1
),
-- Prior-year balance sheet matched ~365d before bs_latest_any (for QUARTERLY_SUM TTM)
bs_prior_for_q AS (
  SELECT
    cur.security_id,
    prv.period_end_date AS prior_bs_date,
    prv.cash AS prior_cash,
    prv.receivables AS prior_receivables,
    prv.inventory AS prior_inventory,
    prv.payables AS prior_payables,
    prv.current_assets AS prior_current_assets,
    prv.current_liabilities AS prior_current_liabilities,
    prv.short_term_debt AS prior_short_term_debt,
    prv.long_term_debt AS prior_long_term_debt,
    prv.total_assets AS prior_total_assets,
    prv.total_liabilities AS prior_total_liabilities,
    prv.total_equity_parent AS prior_total_equity_parent,
    prv.total_equity_total AS prior_total_equity_total,
    ROW_NUMBER() OVER (
      PARTITION BY cur.security_id
      ORDER BY ABS(DATE_DIFF(cur.period_end_date, prv.period_end_date, DAY) - 365) ASC
    ) AS match_rn
  FROM bs_latest_any cur
  JOIN bs_all prv
    ON cur.security_id = prv.security_id
   AND DATE_DIFF(cur.period_end_date, prv.period_end_date, DAY) BETWEEN 260 AND 460
),
method_decision AS (
  SELECT
    s.security_id,
    s.ticker,
    s.company_name,
    s.market,
    s.exchange,
    s.currency,
    s.canonical_sector,
    s.native_sector,
    s.native_macro_sector,
    s.analysis_template,
    s.seed_cap_tier,
    -- Full QUARTERLY_SUM requires 4 consecutive quarters (span <= 320d) with revenue AND
    -- (for non-banks) complete quarterly CFO and D&A so flow windows never mismatch in FCFF.
    CASE
      WHEN qw.q_count = 4
       AND qw.q_span_days <= 320
       AND qw.q_rev_cnt = 4
       AND (
         s.analysis_template = 'FINANCIAL_INSTITUTIONS'
         OR (qw.q_cfo_cnt = 4 AND qw.q_da_cnt = 4)
       )
      THEN 'QUARTERLY_SUM'
      ELSE 'FY_FALLBACK'
    END AS ttm_method
  FROM `{project}.equity_core.dim_security` s
  LEFT JOIN q_window qw ON s.security_id = qw.security_id
  WHERE s.is_active = TRUE
)
SELECT
  m.security_id,
  m.ticker,
  m.company_name,
  m.market,
  m.exchange,
  m.currency,
  m.canonical_sector,
  m.native_sector,
  m.native_macro_sector,
  m.analysis_template,
  m.seed_cap_tier,
  m.ttm_method,
  IF(m.ttm_method = 'QUARTERLY_SUM', qw.q_max_date, fl.period_end_date) AS ttm_period_end_date,
  IF(m.ttm_method = 'QUARTERLY_SUM', qw.q_latest_filing_date, fl.filing_date) AS latest_filing_date,
  fl.source_system AS primary_source_system,
  -- Flow Primitives (aligned to a single consistent 12-month window)
  IF(m.ttm_method = 'QUARTERLY_SUM', qw.q_revenue, fl.revenue) AS revenue,
  IF(m.analysis_template = 'FINANCIAL_INSTITUTIONS', NULL,
     IF(m.ttm_method = 'QUARTERLY_SUM', qw.q_cogs, fl.cogs)) AS cogs,
  IF(m.ttm_method = 'QUARTERLY_SUM', qw.q_ebit, fl.ebit) AS ebit,
  IF(m.ttm_method = 'QUARTERLY_SUM', qw.q_da, fl.da) AS da,
  IF(m.ttm_method = 'QUARTERLY_SUM', qw.q_interest_expense, fl.interest_expense) AS interest_expense,
  IF(m.ttm_method = 'QUARTERLY_SUM', qw.q_interest_net_nonop, fl.interest_net_nonop) AS interest_net_nonop,
  IF(m.ttm_method = 'QUARTERLY_SUM', qw.q_pretax_income, fl.pretax_income) AS pretax_income,
  IF(m.ttm_method = 'QUARTERLY_SUM', qw.q_tax_expense, fl.tax_expense) AS tax_expense,
  IF(m.ttm_method = 'QUARTERLY_SUM', qw.q_net_income, fl.net_income) AS net_income,
  IF(m.ttm_method = 'QUARTERLY_SUM', COALESCE(qw.q_shares_diluted, fl.shares_diluted), fl.shares_diluted) AS shares_diluted,
  IF(m.ttm_method = 'QUARTERLY_SUM', qw.q_cfo, fl.cfo) AS cfo,
  -- Suppress CapEx for FINANCIAL_INSTITUTIONS
  IF(m.analysis_template = 'FINANCIAL_INSTITUTIONS', NULL,
     IF(m.ttm_method = 'QUARTERLY_SUM', qw.q_capex, fl.capex)) AS capex,
  -- Balance Sheet Stock Primitives (aligned to flow end date for FY_FALLBACK, latest BS for QUARTERLY_SUM)
  IF(m.ttm_method = 'QUARTERLY_SUM', COALESCE(bl.period_end_date, fl.period_end_date), fl.period_end_date) AS bs_period_end_date,
  IF(m.ttm_method = 'QUARTERLY_SUM', COALESCE(bl.cash, fl.cash), fl.cash) AS cash,
  IF(m.ttm_method = 'QUARTERLY_SUM', COALESCE(bl.receivables, fl.receivables), fl.receivables) AS receivables,
  IF(m.analysis_template = 'FINANCIAL_INSTITUTIONS', NULL,
     IF(m.ttm_method = 'QUARTERLY_SUM', COALESCE(bl.inventory, fl.inventory), fl.inventory)) AS inventory,
  IF(m.ttm_method = 'QUARTERLY_SUM', COALESCE(bl.payables, fl.payables), fl.payables) AS payables,
  IF(m.analysis_template = 'FINANCIAL_INSTITUTIONS', NULL,
     IF(m.ttm_method = 'QUARTERLY_SUM', COALESCE(bl.current_assets, fl.current_assets), fl.current_assets)) AS current_assets,
  IF(m.analysis_template = 'FINANCIAL_INSTITUTIONS', NULL,
     IF(m.ttm_method = 'QUARTERLY_SUM', COALESCE(bl.current_liabilities, fl.current_liabilities), fl.current_liabilities)) AS current_liabilities,
  IF(m.ttm_method = 'QUARTERLY_SUM', COALESCE(bl.short_term_debt, fl.short_term_debt), fl.short_term_debt) AS short_term_debt,
  IF(m.ttm_method = 'QUARTERLY_SUM', COALESCE(bl.long_term_debt, fl.long_term_debt), fl.long_term_debt) AS long_term_debt,
  IF(m.ttm_method = 'QUARTERLY_SUM', COALESCE(bl.total_assets, fl.total_assets), fl.total_assets) AS total_assets,
  IF(m.ttm_method = 'QUARTERLY_SUM', COALESCE(bl.total_liabilities, fl.total_liabilities), fl.total_liabilities) AS total_liabilities,
  IF(m.ttm_method = 'QUARTERLY_SUM', COALESCE(bl.total_equity_parent, fl.total_equity_parent), fl.total_equity_parent) AS total_equity_parent,
  IF(m.ttm_method = 'QUARTERLY_SUM', COALESCE(bl.total_equity_total, fl.total_equity_total), fl.total_equity_total) AS total_equity_total,
  -- Prior-Year Balance Sheet & Flow Benchmarks (for ΔNWC, Avg Assets/Equity, Piotroski YoY)
  IF(m.ttm_method = 'QUARTERLY_SUM', COALESCE(bp.prior_bs_date, fp.period_end_date), fp.period_end_date) AS prior_period_end_date,
  IF(m.ttm_method = 'QUARTERLY_SUM', COALESCE(bp.prior_receivables, fp.receivables), fp.receivables) AS prior_receivables,
  IF(m.analysis_template = 'FINANCIAL_INSTITUTIONS', NULL,
     IF(m.ttm_method = 'QUARTERLY_SUM', COALESCE(bp.prior_inventory, fp.inventory), fp.inventory)) AS prior_inventory,
  IF(m.ttm_method = 'QUARTERLY_SUM', COALESCE(bp.prior_payables, fp.payables), fp.payables) AS prior_payables,
  IF(m.analysis_template = 'FINANCIAL_INSTITUTIONS', NULL,
     IF(m.ttm_method = 'QUARTERLY_SUM', COALESCE(bp.prior_current_assets, fp.current_assets), fp.current_assets)) AS prior_current_assets,
  IF(m.analysis_template = 'FINANCIAL_INSTITUTIONS', NULL,
     IF(m.ttm_method = 'QUARTERLY_SUM', COALESCE(bp.prior_current_liabilities, fp.current_liabilities), fp.current_liabilities)) AS prior_current_liabilities,
  IF(m.ttm_method = 'QUARTERLY_SUM', COALESCE(bp.prior_short_term_debt, fp.short_term_debt), fp.short_term_debt) AS prior_short_term_debt,
  IF(m.ttm_method = 'QUARTERLY_SUM', COALESCE(bp.prior_long_term_debt, fp.long_term_debt), fp.long_term_debt) AS prior_long_term_debt,
  IF(m.ttm_method = 'QUARTERLY_SUM', COALESCE(bp.prior_total_assets, fp.total_assets), fp.total_assets) AS prior_total_assets,
  IF(m.ttm_method = 'QUARTERLY_SUM', COALESCE(bp.prior_total_equity_parent, fp.total_equity_parent), fp.total_equity_parent) AS prior_total_equity_parent,
  IF(m.ttm_method = 'QUARTERLY_SUM', COALESCE(bp.prior_total_equity_total, fp.total_equity_total), fp.total_equity_total) AS prior_total_equity_total,
  fp.revenue AS prior_fy_revenue,
  fp.cogs AS prior_fy_cogs,
  fp.net_income AS prior_fy_net_income,
  fp.shares_diluted AS prior_fy_shares_diluted
FROM method_decision m
LEFT JOIN q_window qw ON m.security_id = qw.security_id
LEFT JOIN fy_latest fl ON m.security_id = fl.security_id
LEFT JOIN fy_prior fp ON m.security_id = fp.security_id
LEFT JOIN bs_latest_any bl ON m.security_id = bl.security_id
LEFT JOIN bs_prior_for_q bp ON m.security_id = bp.security_id AND bp.match_rn = 1
WHERE fl.period_end_date IS NOT NULL OR qw.q_max_date IS NOT NULL;

CREATE OR REPLACE TABLE `{project}.equity_marts.mart_ttm_financials` AS
SELECT * FROM `{project}.equity_marts.v_ttm_financials`;
