-- =============================================================================
-- Layer 2 Mart 3: Earnings Quality, 5-Factor DuPont & Piotroski F-Score (0-9)
-- =============================================================================

CREATE OR REPLACE VIEW `{project}.equity_marts.v_quality_dupont` AS
WITH base AS (
  SELECT
    t.security_id,
    t.ticker,
    t.market,
    t.currency,
    t.canonical_sector,
    t.analysis_template,
    t.ttm_period_end_date,
    t.ttm_method,
    t.revenue,
    t.cogs,
    t.ebit,
    t.da,
    COALESCE(t.pretax_income, t.ebit - COALESCE(t.interest_expense, 0.0)) AS ebt_eff,
    t.net_income,
    t.cfo,
    t.shares_diluted,
    t.current_assets,
    t.current_liabilities,
    t.long_term_debt,
    t.total_assets,
    t.total_equity_parent,
    t.prior_current_assets,
    t.prior_current_liabilities,
    t.prior_long_term_debt,
    t.prior_total_assets,
    t.prior_total_equity_parent,
    t.prior_fy_revenue,
    t.prior_fy_cogs,
    t.prior_fy_net_income,
    t.prior_fy_shares_diluted,
    IF(t.prior_total_assets IS NOT NULL AND t.prior_total_assets > 0,
       (t.total_assets + t.prior_total_assets) / 2.0,
       t.total_assets) AS avg_assets,
    IF(t.prior_total_equity_parent IS NOT NULL AND t.prior_total_equity_parent > 0,
       (t.total_equity_parent + t.prior_total_equity_parent) / 2.0,
       t.total_equity_parent) AS avg_equity_parent,
    fc.nopat,
    fc.fcff_cfo
  FROM `{project}.equity_marts.v_ttm_financials` t
  LEFT JOIN `{project}.equity_marts.v_fcff_reconciliation` fc
    ON t.security_id = fc.security_id
),
factors AS (
  SELECT
    b.*,
    -- Core Profitability
    SAFE_DIVIDE(b.net_income, b.avg_equity_parent) AS roe,
    SAFE_DIVIDE(b.net_income, b.avg_assets) AS roa,
    SAFE_DIVIDE(b.prior_fy_net_income, b.prior_total_assets) AS prior_roa,
    -- 5-Factor DuPont Components (product == ROE when denominators > 0)
    SAFE_DIVIDE(b.net_income, b.ebt_eff) AS tax_burden,
    SAFE_DIVIDE(b.ebt_eff, b.ebit) AS interest_burden,
    SAFE_DIVIDE(b.ebit, b.revenue) AS ebit_margin,
    SAFE_DIVIDE(b.revenue, b.avg_assets) AS asset_turnover,
    SAFE_DIVIDE(b.avg_assets, b.avg_equity_parent) AS financial_leverage,
    -- Cash Conversion & Accruals
    IF(b.analysis_template = 'CORPORATE_NON_FIN',
       b.ebit + COALESCE(b.da, 0.0),
       NULL) AS ebitda,
    SAFE_DIVIDE(b.net_income - b.cfo, b.avg_assets) AS sloan_accruals_ratio,
    -- Piotroski Auxiliary Ratios
    SAFE_DIVIDE(b.long_term_debt, b.total_assets) AS lt_debt_to_assets,
    SAFE_DIVIDE(b.prior_long_term_debt, b.prior_total_assets) AS prior_lt_debt_to_assets,
    SAFE_DIVIDE(b.current_assets, b.current_liabilities) AS current_ratio,
    SAFE_DIVIDE(b.prior_current_assets, b.prior_current_liabilities) AS prior_current_ratio,
    SAFE_DIVIDE(b.revenue - b.cogs, b.revenue) AS gross_margin,
    SAFE_DIVIDE(b.prior_fy_revenue - b.prior_fy_cogs, b.prior_fy_revenue) AS prior_gross_margin,
    SAFE_DIVIDE(b.prior_fy_revenue, b.prior_total_assets) AS prior_asset_turnover
  FROM base b
),
scored AS (
  SELECT
    f.*,
    -- 9 Binary Piotroski F-Score Signals
    IF(f.roa > 0, 1, 0) AS f_roa,
    IF(f.cfo > 0, 1, 0) AS f_cfo,
    IF(f.roa IS NOT NULL AND f.prior_roa IS NOT NULL AND f.roa > f.prior_roa, 1, 0) AS f_delta_roa,
    IF(f.cfo IS NOT NULL AND f.net_income IS NOT NULL AND f.cfo > f.net_income, 1, 0) AS f_accrual,
    IF(f.lt_debt_to_assets IS NOT NULL AND f.prior_lt_debt_to_assets IS NOT NULL
       AND f.lt_debt_to_assets <= f.prior_lt_debt_to_assets, 1, 0) AS f_delta_leverage,
    IF(f.analysis_template != 'FINANCIAL_INSTITUTIONS'
       AND f.current_ratio IS NOT NULL AND f.prior_current_ratio IS NOT NULL
       AND f.current_ratio > f.prior_current_ratio, 1, 0) AS f_delta_liquidity,
    IF(f.shares_diluted IS NOT NULL AND f.prior_fy_shares_diluted IS NOT NULL
       AND f.shares_diluted <= f.prior_fy_shares_diluted * 1.01, 1, 0) AS f_no_dilution,
    IF(f.analysis_template != 'FINANCIAL_INSTITUTIONS'
       AND f.gross_margin IS NOT NULL AND f.prior_gross_margin IS NOT NULL
       AND f.gross_margin > f.prior_gross_margin, 1, 0) AS f_delta_gross_margin,
    IF(f.asset_turnover IS NOT NULL AND f.prior_asset_turnover IS NOT NULL
       AND f.asset_turnover > f.prior_asset_turnover, 1, 0) AS f_delta_asset_turnover
  FROM factors f
)
SELECT
  s.security_id,
  s.ticker,
  s.market,
  s.currency,
  s.canonical_sector,
  s.analysis_template,
  s.ttm_period_end_date,
  s.ttm_method,
  s.roe,
  s.roa,
  -- 5-Factor DuPont
  s.tax_burden,
  s.interest_burden,
  s.ebit_margin,
  s.asset_turnover,
  s.financial_leverage,
  (s.tax_burden * s.interest_burden * s.ebit_margin * s.asset_turnover * s.financial_leverage) AS dupont_roe_product,
  -- Cash Conversion & Accruals
  s.ebitda,
  IF(s.analysis_template = 'CORPORATE_NON_FIN' AND s.ebitda > 0,
     SAFE_DIVIDE(s.cfo, s.ebitda), NULL) AS cfo_to_ebitda,
  IF(s.analysis_template = 'CORPORATE_NON_FIN' AND s.nopat > 0,
     SAFE_DIVIDE(s.fcff_cfo, s.nopat), NULL) AS fcff_to_nopat,
  s.sloan_accruals_ratio,
  -- Piotroski F-Score Breakdown
  s.f_roa,
  s.f_cfo,
  s.f_delta_roa,
  s.f_accrual,
  s.f_delta_leverage,
  s.f_delta_liquidity,
  s.f_no_dilution,
  s.f_delta_gross_margin,
  s.f_delta_asset_turnover,
  (s.f_roa + s.f_cfo + s.f_delta_roa + s.f_accrual + s.f_delta_leverage
   + s.f_delta_liquidity + s.f_no_dilution + s.f_delta_gross_margin
   + s.f_delta_asset_turnover) AS piotroski_f_score,
  IF(s.analysis_template = 'FINANCIAL_INSTITUTIONS', 7, 9) AS piotroski_max_score
FROM scored s;

CREATE OR REPLACE TABLE `{project}.equity_marts.mart_quality_dupont` AS
SELECT * FROM `{project}.equity_marts.v_quality_dupont`;
