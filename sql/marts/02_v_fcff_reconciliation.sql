-- =============================================================================
-- Layer 2 Mart 2: Two-Way FCFF Reconciliation & Non-Cash ΔNWC Bridge
-- Strictly scoped to CORPORATE_NON_FIN; suppresses ΔNWC and corporate FCFF for
-- FINANCIAL_INSTITUTIONS and REAL_ESTATE_REIT.
-- =============================================================================

CREATE OR REPLACE VIEW `{project}.equity_marts.v_fcff_reconciliation` AS
WITH base AS (
  SELECT
    t.*,
    -- Effective tax rate clamped to [0%, 45%]; falls back to statutory (US 21%, IN 25.17%)
    CASE
      WHEN COALESCE(t.pretax_income, t.ebit - COALESCE(t.interest_expense, 0)) > 0
       AND t.tax_expense IS NOT NULL
      THEN LEAST(
        GREATEST(
          SAFE_DIVIDE(t.tax_expense, COALESCE(t.pretax_income, t.ebit - COALESCE(t.interest_expense, 0))),
          0.0
        ),
        0.45
      )
      WHEN t.market = 'US' THEN 0.21
      ELSE 0.2517
    END AS effective_tax_rate
  FROM `{project}.equity_marts.v_ttm_financials` t
),
calc AS (
  SELECT
    b.security_id,
    b.ticker,
    b.market,
    b.currency,
    b.canonical_sector,
    b.analysis_template,
    b.ttm_period_end_date,
    b.ttm_method,
    b.revenue,
    b.ebit,
    b.da,
    b.interest_expense,
    b.cfo,
    b.capex,
    b.effective_tax_rate,
    -- NOPAT and non-cash ΔNWC are valid strictly for CORPORATE_NON_FIN
    IF(b.analysis_template = 'CORPORATE_NON_FIN',
       b.ebit * (1.0 - b.effective_tax_rate),
       NULL) AS nopat,
    IF(b.analysis_template = 'CORPORATE_NON_FIN' AND b.prior_period_end_date IS NOT NULL,
       COALESCE(b.receivables, 0.0) - COALESCE(b.prior_receivables, 0.0),
       NULL) AS delta_receivables,
    IF(b.analysis_template = 'CORPORATE_NON_FIN' AND b.prior_period_end_date IS NOT NULL,
       COALESCE(b.inventory, 0.0) - COALESCE(b.prior_inventory, 0.0),
       NULL) AS delta_inventory,
    IF(b.analysis_template = 'CORPORATE_NON_FIN' AND b.prior_period_end_date IS NOT NULL,
       COALESCE(b.payables, 0.0) - COALESCE(b.prior_payables, 0.0),
       NULL) AS delta_payables,
    -- Gross interest tax shield (never uses signed interest_net_nonop)
    IF(b.analysis_template = 'CORPORATE_NON_FIN',
       GREATEST(COALESCE(b.interest_expense, 0.0), 0.0) * (1.0 - b.effective_tax_rate),
       NULL) AS after_tax_interest
  FROM base b
),
fcff AS (
  SELECT
    c.*,
    IF(c.analysis_template = 'CORPORATE_NON_FIN' AND c.delta_receivables IS NOT NULL,
       c.delta_receivables + c.delta_inventory - c.delta_payables,
       NULL) AS delta_nwc
  FROM calc c
)
SELECT
  f.security_id,
  f.ticker,
  f.market,
  f.currency,
  f.canonical_sector,
  f.analysis_template,
  f.ttm_period_end_date,
  f.ttm_method,
  f.effective_tax_rate,
  f.revenue,
  f.ebit,
  f.nopat,
  f.da,
  f.cfo,
  f.capex,
  f.after_tax_interest,
  f.delta_receivables,
  f.delta_inventory,
  f.delta_payables,
  f.delta_nwc,
  -- Method A (Operating Build): NOPAT + D&A - CapEx - ΔNWC
  IF(f.analysis_template = 'CORPORATE_NON_FIN' AND f.nopat IS NOT NULL,
     f.nopat + COALESCE(f.da, 0.0) - COALESCE(f.capex, 0.0) - COALESCE(f.delta_nwc, 0.0),
     NULL) AS fcff_nopat,
  -- Method B (Cash-Flow Build): CFO + Int_gross*(1 - t) - CapEx
  IF(f.analysis_template = 'CORPORATE_NON_FIN' AND f.cfo IS NOT NULL,
     f.cfo + COALESCE(f.after_tax_interest, 0.0) - COALESCE(f.capex, 0.0),
     NULL) AS fcff_cfo,
  -- Reconciliation Bridge & Gap %
  IF(f.analysis_template = 'CORPORATE_NON_FIN' AND f.nopat IS NOT NULL AND f.cfo IS NOT NULL,
     (f.nopat + COALESCE(f.da, 0.0) - COALESCE(f.capex, 0.0) - COALESCE(f.delta_nwc, 0.0))
     - (f.cfo + COALESCE(f.after_tax_interest, 0.0) - COALESCE(f.capex, 0.0)),
     NULL) AS fcff_reconciliation_diff,
  IF(f.analysis_template = 'CORPORATE_NON_FIN' AND f.nopat IS NOT NULL AND f.cfo IS NOT NULL,
     SAFE_DIVIDE(
       ABS(
         (f.nopat + COALESCE(f.da, 0.0) - COALESCE(f.capex, 0.0) - COALESCE(f.delta_nwc, 0.0))
         - (f.cfo + COALESCE(f.after_tax_interest, 0.0) - COALESCE(f.capex, 0.0))
       ),
       GREATEST(
         ABS(f.cfo + COALESCE(f.after_tax_interest, 0.0) - COALESCE(f.capex, 0.0)),
         ABS(COALESCE(f.revenue, 0.0)) * 0.01
       )
     ),
     NULL) AS reconciliation_gap_pct
FROM fcff f;

CREATE OR REPLACE TABLE `{project}.equity_marts.mart_fcff_reconciliation` AS
SELECT * FROM `{project}.equity_marts.v_fcff_reconciliation`;
