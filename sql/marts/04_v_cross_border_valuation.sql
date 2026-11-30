-- =============================================================================
-- Layer 2 Mart 4: Cross-Border Valuation, Country-Adjusted WACC & Economic Spreads
-- Enforces strict analysis_template gating:
--   CORPORATE_NON_FIN      -> ROIC, ROIC-WACC, EV/EBITDA, EV/FCFF, P/E, Reverse-DCF 5Y CAGR
--   FINANCIAL_INSTITUTIONS -> ROE-Ke, P/B, ROA, Assets/Equity, Net Margin (suppresses EV/EBITDA, ΔNWC, ROIC)
--   REAL_ESTATE_REIT       -> FFO proxy, Price/FFO, CFO Yield, Net Debt/Assets, Interest Coverage, P/B
-- =============================================================================

CREATE OR REPLACE FUNCTION `{project}.equity_marts.solve_reverse_dcf_cagr`(
  ev FLOAT64,
  base_fcff FLOAT64,
  wacc FLOAT64,
  terminal_g FLOAT64
)
RETURNS FLOAT64
LANGUAGE js AS """
  if (ev === null || base_fcff === null || wacc === null || terminal_g === null) return null;
  if (!(ev > 0) || !(base_fcff > 0) || !(wacc > terminal_g + 0.005)) return null;

  function dcfValue(g) {
    let pv = 0.0;
    let cf = base_fcff;
    for (let t = 1; t <= 5; t++) {
      cf = cf * (1.0 + g);
      pv += cf / Math.pow(1.0 + wacc, t);
    }
    const tv = (cf * (1.0 + terminal_g)) / (wacc - terminal_g);
    pv += tv / Math.pow(1.0 + wacc, 5);
    return pv;
  }

  let lo = -0.40;
  let hi = 1.50;
  const fLo = dcfValue(lo) - ev;
  const fHi = dcfValue(hi) - ev;
  if (fLo > 0 || fHi < 0) return null;

  for (let i = 0; i < 60; i++) {
    const mid = 0.5 * (lo + hi);
    if (dcfValue(mid) - ev < 0) {
      lo = mid;
    } else {
      hi = mid;
    }
  }
  return 0.5 * (lo + hi);
""";

CREATE OR REPLACE VIEW `{project}.equity_marts.v_cross_border_valuation` AS
WITH latest_market AS (
  SELECT
    security_id,
    trade_date AS price_date,
    close_price,
    shares_outstanding,
    market_cap_local,
    ROW_NUMBER() OVER (PARTITION BY security_id ORDER BY trade_date DESC) AS rn
  FROM `{project}.equity_core.fact_market_daily`
  WHERE close_price IS NOT NULL
),
latest_fx AS (
  SELECT value AS usdinr_rate, obs_date AS fx_date
  FROM `{project}.equity_core.fact_macro_benchmarks`
  WHERE series_id = 'USDINR=X'
  ORDER BY obs_date DESC
  LIMIT 1
),
latest_rf_us AS (
  SELECT value / 100.0 AS rf_us, obs_date AS rf_us_date
  FROM `{project}.equity_core.fact_macro_benchmarks`
  WHERE series_id = 'DGS10'
  ORDER BY obs_date DESC
  LIMIT 1
),
latest_rf_in AS (
  SELECT value / 100.0 AS rf_in, obs_date AS rf_in_date
  FROM `{project}.equity_core.fact_macro_benchmarks`
  WHERE series_id = 'INDIRLTLT01STM'
  ORDER BY obs_date DESC
  LIMIT 1
),
latest_beta AS (
  SELECT
    security_id,
    beta_raw,
    beta_blume,
    obs_weeks,
    r_squared,
    ROW_NUMBER() OVER (PARTITION BY security_id ORDER BY as_of_date DESC) AS rn
  FROM `{project}.equity_core.fact_market_beta`
),
assembled AS (
  SELECT
    t.security_id,
    t.ticker,
    t.company_name,
    t.market,
    t.exchange,
    t.currency,
    t.canonical_sector,
    t.native_sector,
    t.native_macro_sector,
    t.analysis_template,
    t.seed_cap_tier,
    t.ttm_period_end_date,
    t.ttm_method,
    m.price_date,
    m.close_price,
    COALESCE(m.market_cap_local, m.close_price * t.shares_diluted) AS market_cap_local,
    fx.usdinr_rate,
    IF(t.market = 'IN',
       SAFE_DIVIDE(COALESCE(m.market_cap_local, m.close_price * t.shares_diluted), fx.usdinr_rate),
       COALESCE(m.market_cap_local, m.close_price * t.shares_diluted)) AS market_cap_usd,
    -- Balance Sheet Capital Structure
    COALESCE(t.short_term_debt, 0.0) + COALESCE(t.long_term_debt, 0.0) AS total_debt,
    COALESCE(t.prior_short_term_debt, 0.0) + COALESCE(t.prior_long_term_debt, 0.0) AS prior_total_debt,
    COALESCE(t.cash, 0.0) AS cash,
    t.total_assets,
    t.total_equity_parent,
    t.total_equity_total,
    -- Flow & Quality Joins
    t.revenue,
    t.ebit,
    t.da,
    t.interest_expense,
    t.net_income,
    t.cfo,
    fc.effective_tax_rate,
    fc.nopat,
    fc.fcff_nopat,
    fc.fcff_cfo,
    q.ebitda,
    q.roe,
    q.roa,
    q.piotroski_f_score,
    -- Cost of Capital Inputs
    IF(t.market = 'US', COALESCE(rfu.rf_us, 0.045), COALESCE(rfi.rf_in, 0.072)) AS risk_free_rate,
    IF(t.market = 'US', 0.045, 0.0625) AS country_erp,
    IF(t.market = 'US', 0.025, 0.045) AS terminal_growth_rate,
    b.beta_raw,
    COALESCE(b.beta_blume, 1.0) AS beta_blume,
    b.obs_weeks AS beta_obs_weeks
  FROM `{project}.equity_marts.v_ttm_financials` t
  LEFT JOIN `{project}.equity_marts.v_fcff_reconciliation` fc ON t.security_id = fc.security_id
  LEFT JOIN `{project}.equity_marts.v_quality_dupont` q ON t.security_id = q.security_id
  LEFT JOIN latest_market m ON t.security_id = m.security_id AND m.rn = 1
  LEFT JOIN latest_beta b ON t.security_id = b.security_id AND b.rn = 1
  LEFT JOIN latest_fx fx ON TRUE
  LEFT JOIN latest_rf_us rfu ON TRUE
  LEFT JOIN latest_rf_in rfi ON TRUE
),
cost_of_cap AS (
  SELECT
    a.*,
    -- Dynamic local & global USD market-cap tiers
    CASE
      WHEN a.market = 'US' AND a.market_cap_local >= 10e9 THEN 'MEGA_LARGE'
      WHEN a.market = 'US' AND a.market_cap_local >= 2e9 THEN 'MID'
      WHEN a.market = 'US' AND a.market_cap_local IS NOT NULL THEN 'SMALL'
      WHEN a.market = 'IN' AND a.market_cap_local >= 500e9 THEN 'MEGA_LARGE'
      WHEN a.market = 'IN' AND a.market_cap_local >= 100e9 THEN 'MID'
      WHEN a.market = 'IN' AND a.market_cap_local IS NOT NULL THEN 'SMALL'
      ELSE a.seed_cap_tier
    END AS local_cap_tier,
    CASE
      WHEN a.market_cap_usd >= 10e9 THEN 'MEGA_LARGE'
      WHEN a.market_cap_usd >= 2e9 THEN 'MID'
      WHEN a.market_cap_usd IS NOT NULL THEN 'SMALL'
      ELSE a.seed_cap_tier
    END AS global_usd_cap_tier,
    -- Net debt & Enterprise Value (strictly NULL for FINANCIAL_INSTITUTIONS)
    (a.total_debt - a.cash) AS net_debt,
    IF(a.analysis_template != 'FINANCIAL_INSTITUTIONS',
       a.market_cap_local + a.total_debt - a.cash,
       NULL) AS enterprise_value,
    -- Cost of Equity (CAPM with Blume-adjusted empirical Beta)
    a.risk_free_rate + a.beta_blume * a.country_erp AS cost_of_equity,
    -- Pre-tax Cost of Debt from GROSS interest_expense only (clamped to [Rf+50bps, Rf+800bps])
    CASE
      WHEN a.interest_expense IS NOT NULL AND a.interest_expense > 0 AND a.total_debt > 0
      THEN LEAST(
        GREATEST(
          SAFE_DIVIDE(
            a.interest_expense,
            IF(a.prior_total_debt > 0, (a.total_debt + a.prior_total_debt) / 2.0, a.total_debt)
          ),
          a.risk_free_rate + 0.005
        ),
        a.risk_free_rate + 0.080
      )
      ELSE a.risk_free_rate + 0.015
    END AS cost_of_debt_pretax
  FROM assembled a
),
wacc_calc AS (
  SELECT
    c.*,
    SAFE_DIVIDE(c.market_cap_local, c.market_cap_local + c.total_debt) AS weight_equity,
    SAFE_DIVIDE(c.total_debt, c.market_cap_local + c.total_debt) AS weight_debt,
    (
      SAFE_DIVIDE(c.market_cap_local, c.market_cap_local + c.total_debt) * c.cost_of_equity
      + SAFE_DIVIDE(c.total_debt, c.market_cap_local + c.total_debt)
        * c.cost_of_debt_pretax * (1.0 - COALESCE(c.effective_tax_rate, 0.21))
    ) AS wacc,
    -- Invested Capital & ROIC strictly for CORPORATE_NON_FIN
    IF(c.analysis_template = 'CORPORATE_NON_FIN',
       NULLIF(GREATEST(c.total_debt + COALESCE(c.total_equity_total, c.total_equity_parent) - c.cash, 0.0), 0.0),
       NULL) AS invested_capital
  FROM cost_of_cap c
)
SELECT
  w.security_id,
  w.ticker,
  w.company_name,
  w.market,
  w.exchange,
  w.currency,
  w.canonical_sector,
  w.native_sector,
  w.native_macro_sector,
  w.analysis_template,
  w.seed_cap_tier,
  w.local_cap_tier,
  w.global_usd_cap_tier,
  w.ttm_period_end_date,
  w.ttm_method,
  w.price_date,
  w.close_price,
  w.market_cap_local,
  w.market_cap_usd,
  w.usdinr_rate,
  w.total_debt,
  w.net_debt,
  w.enterprise_value,
  -- Cost of Capital
  w.risk_free_rate,
  w.country_erp,
  w.beta_raw,
  w.beta_blume,
  w.beta_obs_weeks,
  w.cost_of_equity,
  w.cost_of_debt_pretax,
  w.wacc,
  -- CORPORATE_NON_FIN Returns & Multiples
  w.invested_capital,
  IF(w.analysis_template = 'CORPORATE_NON_FIN',
     SAFE_DIVIDE(w.nopat, w.invested_capital),
     NULL) AS roic,
  IF(w.analysis_template = 'CORPORATE_NON_FIN',
     SAFE_DIVIDE(w.nopat, w.invested_capital) - w.wacc,
     NULL) AS roic_minus_wacc,
  IF(w.analysis_template = 'CORPORATE_NON_FIN' AND w.ebitda > 0,
     SAFE_DIVIDE(w.enterprise_value, w.ebitda),
     NULL) AS ev_to_ebitda,
  IF(w.analysis_template = 'CORPORATE_NON_FIN' AND w.fcff_cfo > 0,
     SAFE_DIVIDE(w.enterprise_value, w.fcff_cfo),
     NULL) AS ev_to_fcff,
  IF(w.analysis_template = 'CORPORATE_NON_FIN',
     `{project}.equity_marts.solve_reverse_dcf_cagr`(
       w.enterprise_value,
       w.fcff_cfo,
       w.wacc,
       LEAST(w.terminal_growth_rate, w.wacc - 0.015)
     ),
     NULL) AS implied_5yr_fcf_cagr,
  -- FINANCIAL_INSTITUTIONS Returns & Multiples
  IF(w.analysis_template = 'FINANCIAL_INSTITUTIONS', w.roe, NULL) AS bank_roe,
  IF(w.analysis_template = 'FINANCIAL_INSTITUTIONS', w.roe - w.cost_of_equity, NULL) AS roe_minus_ke,
  IF(w.analysis_template = 'FINANCIAL_INSTITUTIONS', w.roa, NULL) AS bank_roa,
  IF(w.analysis_template = 'FINANCIAL_INSTITUTIONS',
     SAFE_DIVIDE(w.total_assets, w.total_equity_parent),
     NULL) AS assets_to_equity,
  IF(w.analysis_template = 'FINANCIAL_INSTITUTIONS',
     SAFE_DIVIDE(w.net_income, w.revenue),
     NULL) AS bank_net_margin,
  -- REAL_ESTATE_REIT Metrics (FFO Proxy = Net Income + D&A)
  IF(w.analysis_template = 'REAL_ESTATE_REIT',
     w.net_income + COALESCE(w.da, 0.0),
     NULL) AS ffo_proxy,
  IF(w.analysis_template = 'REAL_ESTATE_REIT' AND (w.net_income + COALESCE(w.da, 0.0)) > 0,
     SAFE_DIVIDE(w.market_cap_local, w.net_income + COALESCE(w.da, 0.0)),
     NULL) AS price_to_ffo,
  IF(w.analysis_template = 'REAL_ESTATE_REIT',
     SAFE_DIVIDE(w.cfo, w.market_cap_local),
     NULL) AS cfo_yield,
  IF(w.analysis_template = 'REAL_ESTATE_REIT',
     SAFE_DIVIDE(w.net_debt, w.total_assets),
     NULL) AS net_debt_to_total_assets,
  IF(w.analysis_template = 'REAL_ESTATE_REIT' AND w.interest_expense > 0,
     SAFE_DIVIDE(w.ebit, w.interest_expense),
     NULL) AS reit_interest_coverage,
  -- Universal Equity Multiples
  IF(w.net_income > 0, SAFE_DIVIDE(w.market_cap_local, w.net_income), NULL) AS pe_ratio,
  IF(w.total_equity_parent > 0, SAFE_DIVIDE(w.market_cap_local, w.total_equity_parent), NULL) AS pb_ratio,
  w.roe,
  w.roa,
  w.piotroski_f_score
FROM wacc_calc w;

CREATE OR REPLACE TABLE `{project}.equity_marts.mart_cross_border_valuation` AS
SELECT * FROM `{project}.equity_marts.v_cross_border_valuation`;
