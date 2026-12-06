-- =============================================================================
-- Gold Signal Contract: an8rok-labs.signals_equity.v1_fundamental_factors
-- Read-only cross-border equity fundamental factor signals for downstream
-- portfolio optimization (portfolio-optimizer).
--
-- Design invariants:
--   * Location = US (native zero-copy joins with signals_macro in US).
--   * Strictly read-only thin view over equity_marts.mart_*, equity_core.fact_market_beta,
--     and equity_raw.dq_audit_results — automatically fresh every Monday when
--     the equity-fundamentals-etl Cloud Run Job refreshes mart_*.
--   * Grain: 1 row per active security_id (192 rows: 96 US + 96 IN).
--   * All sub-factors oriented higher = better, standardized and winsorized
--     within (market, analysis_template) cohorts to [-3.0, +3.0].
-- =============================================================================

CREATE SCHEMA IF NOT EXISTS `an8rok-labs.signals_equity`
OPTIONS (
  location = "US",
  description = "Gold cross-border equity fundamental factor signals for downstream portfolio optimization"
);

CREATE OR REPLACE VIEW `an8rok-labs.signals_equity.v1_fundamental_factors` AS
WITH latest_beta AS (
  -- Take the most recent empirical Blume beta observation per security so weekly
  -- accumulation in fact_market_beta never fans out the 1-row-per-security grain.
  SELECT
    security_id,
    r_squared AS beta_r_squared
  FROM `an8rok-labs.equity_core.fact_market_beta`
  QUALIFY ROW_NUMBER() OVER (
    PARTITION BY security_id
    ORDER BY as_of_date DESC, ingested_at DESC
  ) = 1
),
latest_dq_run AS (
  SELECT run_id
  FROM `an8rok-labs.equity_raw.dq_audit_results`
  ORDER BY checked_at DESC
  LIMIT 1
),
latest_dq_rows AS (
  -- Filter dq_audit_results to the latest run before joining so BigQuery avoids
  -- subqueries inside JOIN predicates and scans only the latest run's checks.
  SELECT
    d.security_id,
    d.period_end_date,
    d.passed,
    d.severity
  FROM `an8rok-labs.equity_raw.dq_audit_results` d
  INNER JOIN latest_dq_run r
    ON d.run_id = r.run_id
),
dq_ttm AS (
  -- Scope DQ checks to the latest ETL run and the active TTM window (~370d)
  -- so quarantined historical filings (e.g. 2016-2017) never taint current signals.
  SELECT
    v.security_id,
    COUNTIF(d.passed = FALSE AND d.severity = 'ERROR') AS dq_ttm_error_count,
    COUNTIF(d.passed = FALSE AND d.severity IN ('WARN', 'WARNING')) AS dq_ttm_warning_count
  FROM `an8rok-labs.equity_marts.mart_cross_border_valuation` v
  LEFT JOIN latest_dq_rows d
    ON d.security_id = v.security_id
   AND (
     d.period_end_date IS NULL
     OR d.period_end_date >= DATE_SUB(v.ttm_period_end_date, INTERVAL 370 DAY)
   )
  GROUP BY v.security_id
),
base AS (
  SELECT
    MAX(v.price_date) OVER () AS as_of_date,
    v.price_date,
    v.ttm_period_end_date,
    t.latest_filing_date,
    v.security_id,
    v.ticker,
    v.company_name,
    v.market,
    v.exchange,
    v.currency,
    v.canonical_sector,
    v.analysis_template,
    v.global_usd_cap_tier,
    v.ttm_method,
    v.market_cap_usd,
    v.close_price,
    v.beta_blume,
    v.beta_raw,
    b.beta_r_squared,
    v.cost_of_equity,
    v.wacc,
    v.pe_ratio,
    v.pb_ratio,
    v.ev_to_ebitda,
    v.ev_to_fcff,
    v.roic_minus_wacc,
    v.roe_minus_ke,
    SAFE_DIVIDE(CAST(q.piotroski_f_score AS FLOAT64), CAST(q.piotroski_max_score AS FLOAT64)) AS piotroski_pct,
    q.sloan_accruals_ratio,
    q.cfo_to_ebitda,
    f.reconciliation_gap_pct,
    COALESCE(dq.dq_ttm_error_count, 0) AS dq_ttm_error_count,
    COALESCE(dq.dq_ttm_warning_count, 0) AS dq_ttm_warning_count,

    -- -------------------------------------------------------------------------
    -- Template-aware raw sub-factors (all oriented higher = better)
    -- -------------------------------------------------------------------------
    -- Value sub-factors
    IF(v.analysis_template = 'CORPORATE_NON_FIN' AND v.ev_to_ebitda > 0,
       SAFE_DIVIDE(1.0, v.ev_to_ebitda), NULL) AS raw_ebitda_yield,
    IF(v.analysis_template = 'CORPORATE_NON_FIN' AND v.ev_to_fcff > 0,
       SAFE_DIVIDE(1.0, v.ev_to_fcff), NULL) AS raw_fcff_yield,
    IF(v.analysis_template IN ('CORPORATE_NON_FIN', 'FINANCIAL_INSTITUTIONS') AND v.pe_ratio > 0,
       SAFE_DIVIDE(1.0, v.pe_ratio), NULL) AS raw_earnings_yield,
    IF(v.analysis_template IN ('FINANCIAL_INSTITUTIONS', 'REAL_ESTATE_REIT') AND v.pb_ratio > 0,
       SAFE_DIVIDE(1.0, v.pb_ratio), NULL) AS raw_book_yield,
    IF(v.analysis_template = 'REAL_ESTATE_REIT' AND v.price_to_ffo > 0,
       SAFE_DIVIDE(1.0, v.price_to_ffo), NULL) AS raw_ffo_yield,
    IF(v.analysis_template = 'REAL_ESTATE_REIT',
       v.cfo_yield, NULL) AS raw_cfo_yield,

    -- Quality sub-factors
    SAFE_DIVIDE(CAST(q.piotroski_f_score AS FLOAT64), CAST(q.piotroski_max_score AS FLOAT64)) AS raw_piotroski_pct,
    CASE v.analysis_template
      WHEN 'CORPORATE_NON_FIN' THEN v.roic_minus_wacc
      WHEN 'FINANCIAL_INSTITUTIONS' THEN v.roe_minus_ke
      WHEN 'REAL_ESTATE_REIT' THEN v.roa
      ELSE NULL
    END AS raw_economic_spread,
    CASE v.analysis_template
      WHEN 'CORPORATE_NON_FIN' THEN q.roe
      WHEN 'FINANCIAL_INSTITUTIONS' THEN q.roe
      WHEN 'REAL_ESTATE_REIT' THEN v.reit_interest_coverage
      ELSE NULL
    END AS raw_profitability_core,

    -- Cash Flow / Accounting Integrity sub-factors
    -- Negate accruals and reconciliation gap so lower accruals / tighter FCFF bridge = higher score.
    -q.sloan_accruals_ratio AS raw_neg_sloan_accruals,
    IF(v.analysis_template = 'CORPORATE_NON_FIN',
       q.cfo_to_ebitda, NULL) AS raw_cfo_to_ebitda,
    IF(v.analysis_template = 'CORPORATE_NON_FIN' AND f.reconciliation_gap_pct IS NOT NULL,
       -ABS(f.reconciliation_gap_pct), NULL) AS raw_neg_recon_gap
  FROM `an8rok-labs.equity_marts.mart_cross_border_valuation` v
  LEFT JOIN `an8rok-labs.equity_marts.mart_quality_dupont` q
    ON v.security_id = q.security_id
  LEFT JOIN `an8rok-labs.equity_marts.mart_fcff_reconciliation` f
    ON v.security_id = f.security_id
  LEFT JOIN `an8rok-labs.equity_marts.mart_ttm_financials` t
    ON v.security_id = t.security_id
  LEFT JOIN latest_beta b
    ON v.security_id = b.security_id
  LEFT JOIN dq_ttm dq
    ON v.security_id = dq.security_id
),
sub_z AS (
  SELECT
    b.*,
    -- Sub-factor coverage ratio relative to template-applicable sub-factor counts
    -- (CORPORATE_NON_FIN: 3+3+3=9, FINANCIAL_INSTITUTIONS: 2+3+1=6, REAL_ESTATE_REIT: 3+3+1=7).
    SAFE_DIVIDE(
      CAST(
        IF(b.raw_ebitda_yield IS NOT NULL, 1, 0)
        + IF(b.raw_fcff_yield IS NOT NULL, 1, 0)
        + IF(b.raw_earnings_yield IS NOT NULL, 1, 0)
        + IF(b.raw_book_yield IS NOT NULL, 1, 0)
        + IF(b.raw_ffo_yield IS NOT NULL, 1, 0)
        + IF(b.raw_cfo_yield IS NOT NULL, 1, 0)
        + IF(b.raw_piotroski_pct IS NOT NULL, 1, 0)
        + IF(b.raw_economic_spread IS NOT NULL, 1, 0)
        + IF(b.raw_profitability_core IS NOT NULL, 1, 0)
        + IF(b.raw_neg_sloan_accruals IS NOT NULL, 1, 0)
        + IF(b.raw_cfo_to_ebitda IS NOT NULL, 1, 0)
        + IF(b.raw_neg_recon_gap IS NOT NULL, 1, 0)
        AS FLOAT64
      ),
      CASE b.analysis_template
        WHEN 'CORPORATE_NON_FIN' THEN 9.0
        WHEN 'FINANCIAL_INSTITUTIONS' THEN 6.0
        WHEN 'REAL_ESTATE_REIT' THEN 7.0
        ELSE NULL
      END
    ) AS factor_coverage_pct,

    -- Within-cohort (market, analysis_template) z-scores clamped to [-3.0, +3.0]
    LEAST(GREATEST(
      SAFE_DIVIDE(
        b.raw_ebitda_yield - AVG(b.raw_ebitda_yield) OVER (PARTITION BY b.market, b.analysis_template),
        NULLIF(STDDEV_SAMP(b.raw_ebitda_yield) OVER (PARTITION BY b.market, b.analysis_template), 0.0)
      ), -3.0), 3.0) AS z_ebitda_yield,
    LEAST(GREATEST(
      SAFE_DIVIDE(
        b.raw_fcff_yield - AVG(b.raw_fcff_yield) OVER (PARTITION BY b.market, b.analysis_template),
        NULLIF(STDDEV_SAMP(b.raw_fcff_yield) OVER (PARTITION BY b.market, b.analysis_template), 0.0)
      ), -3.0), 3.0) AS z_fcff_yield,
    LEAST(GREATEST(
      SAFE_DIVIDE(
        b.raw_earnings_yield - AVG(b.raw_earnings_yield) OVER (PARTITION BY b.market, b.analysis_template),
        NULLIF(STDDEV_SAMP(b.raw_earnings_yield) OVER (PARTITION BY b.market, b.analysis_template), 0.0)
      ), -3.0), 3.0) AS z_earnings_yield,
    LEAST(GREATEST(
      SAFE_DIVIDE(
        b.raw_book_yield - AVG(b.raw_book_yield) OVER (PARTITION BY b.market, b.analysis_template),
        NULLIF(STDDEV_SAMP(b.raw_book_yield) OVER (PARTITION BY b.market, b.analysis_template), 0.0)
      ), -3.0), 3.0) AS z_book_yield,
    LEAST(GREATEST(
      SAFE_DIVIDE(
        b.raw_ffo_yield - AVG(b.raw_ffo_yield) OVER (PARTITION BY b.market, b.analysis_template),
        NULLIF(STDDEV_SAMP(b.raw_ffo_yield) OVER (PARTITION BY b.market, b.analysis_template), 0.0)
      ), -3.0), 3.0) AS z_ffo_yield,
    LEAST(GREATEST(
      SAFE_DIVIDE(
        b.raw_cfo_yield - AVG(b.raw_cfo_yield) OVER (PARTITION BY b.market, b.analysis_template),
        NULLIF(STDDEV_SAMP(b.raw_cfo_yield) OVER (PARTITION BY b.market, b.analysis_template), 0.0)
      ), -3.0), 3.0) AS z_cfo_yield,

    LEAST(GREATEST(
      SAFE_DIVIDE(
        b.raw_piotroski_pct - AVG(b.raw_piotroski_pct) OVER (PARTITION BY b.market, b.analysis_template),
        NULLIF(STDDEV_SAMP(b.raw_piotroski_pct) OVER (PARTITION BY b.market, b.analysis_template), 0.0)
      ), -3.0), 3.0) AS z_piotroski_pct,
    LEAST(GREATEST(
      SAFE_DIVIDE(
        b.raw_economic_spread - AVG(b.raw_economic_spread) OVER (PARTITION BY b.market, b.analysis_template),
        NULLIF(STDDEV_SAMP(b.raw_economic_spread) OVER (PARTITION BY b.market, b.analysis_template), 0.0)
      ), -3.0), 3.0) AS z_economic_spread,
    LEAST(GREATEST(
      SAFE_DIVIDE(
        b.raw_profitability_core - AVG(b.raw_profitability_core) OVER (PARTITION BY b.market, b.analysis_template),
        NULLIF(STDDEV_SAMP(b.raw_profitability_core) OVER (PARTITION BY b.market, b.analysis_template), 0.0)
      ), -3.0), 3.0) AS z_profitability_core,

    LEAST(GREATEST(
      SAFE_DIVIDE(
        b.raw_neg_sloan_accruals - AVG(b.raw_neg_sloan_accruals) OVER (PARTITION BY b.market, b.analysis_template),
        NULLIF(STDDEV_SAMP(b.raw_neg_sloan_accruals) OVER (PARTITION BY b.market, b.analysis_template), 0.0)
      ), -3.0), 3.0) AS z_neg_sloan_accruals,
    LEAST(GREATEST(
      SAFE_DIVIDE(
        b.raw_cfo_to_ebitda - AVG(b.raw_cfo_to_ebitda) OVER (PARTITION BY b.market, b.analysis_template),
        NULLIF(STDDEV_SAMP(b.raw_cfo_to_ebitda) OVER (PARTITION BY b.market, b.analysis_template), 0.0)
      ), -3.0), 3.0) AS z_cfo_to_ebitda,
    LEAST(GREATEST(
      SAFE_DIVIDE(
        b.raw_neg_recon_gap - AVG(b.raw_neg_recon_gap) OVER (PARTITION BY b.market, b.analysis_template),
        NULLIF(STDDEV_SAMP(b.raw_neg_recon_gap) OVER (PARTITION BY b.market, b.analysis_template), 0.0)
      ), -3.0), 3.0) AS z_neg_recon_gap
  FROM base b
),
pillars AS (
  SELECT
    s.*,
    -- Equal-weight mean of available non-null sub-factor z-scores per pillar, re-clamped to [-3.0, +3.0]
    LEAST(GREATEST(
      SAFE_DIVIDE(
        COALESCE(s.z_ebitda_yield, 0.0)
        + COALESCE(s.z_fcff_yield, 0.0)
        + COALESCE(s.z_earnings_yield, 0.0)
        + COALESCE(s.z_book_yield, 0.0)
        + COALESCE(s.z_ffo_yield, 0.0)
        + COALESCE(s.z_cfo_yield, 0.0),
        NULLIF(
          CAST(
            IF(s.z_ebitda_yield IS NOT NULL, 1, 0)
            + IF(s.z_fcff_yield IS NOT NULL, 1, 0)
            + IF(s.z_earnings_yield IS NOT NULL, 1, 0)
            + IF(s.z_book_yield IS NOT NULL, 1, 0)
            + IF(s.z_ffo_yield IS NOT NULL, 1, 0)
            + IF(s.z_cfo_yield IS NOT NULL, 1, 0)
            AS FLOAT64
          ),
          0.0
        )
      ), -3.0), 3.0) AS value_z,

    LEAST(GREATEST(
      SAFE_DIVIDE(
        COALESCE(s.z_piotroski_pct, 0.0)
        + COALESCE(s.z_economic_spread, 0.0)
        + COALESCE(s.z_profitability_core, 0.0),
        NULLIF(
          CAST(
            IF(s.z_piotroski_pct IS NOT NULL, 1, 0)
            + IF(s.z_economic_spread IS NOT NULL, 1, 0)
            + IF(s.z_profitability_core IS NOT NULL, 1, 0)
            AS FLOAT64
          ),
          0.0
        )
      ), -3.0), 3.0) AS quality_z,

    LEAST(GREATEST(
      SAFE_DIVIDE(
        COALESCE(s.z_neg_sloan_accruals, 0.0)
        + COALESCE(s.z_cfo_to_ebitda, 0.0)
        + COALESCE(s.z_neg_recon_gap, 0.0),
        NULLIF(
          CAST(
            IF(s.z_neg_sloan_accruals IS NOT NULL, 1, 0)
            + IF(s.z_cfo_to_ebitda IS NOT NULL, 1, 0)
            + IF(s.z_neg_recon_gap IS NOT NULL, 1, 0)
            AS FLOAT64
          ),
          0.0
        )
      ), -3.0), 3.0) AS fcf_integrity_z
  FROM sub_z s
),
composite_raw AS (
  SELECT
    p.*,
    -- Dynamically reweight active pillars (0.40 Quality + 0.35 Value + 0.25 FCF Integrity)
    -- so sparse cohorts (e.g., IN banks missing quarterly CFO) still produce a valid composite.
    SAFE_DIVIDE(
      IF(p.quality_z IS NOT NULL, 0.40 * p.quality_z, 0.0)
      + IF(p.value_z IS NOT NULL, 0.35 * p.value_z, 0.0)
      + IF(p.fcf_integrity_z IS NOT NULL, 0.25 * p.fcf_integrity_z, 0.0),
      NULLIF(
        IF(p.quality_z IS NOT NULL, 0.40, 0.0)
        + IF(p.value_z IS NOT NULL, 0.35, 0.0)
        + IF(p.fcf_integrity_z IS NOT NULL, 0.25, 0.0),
        0.0
      )
    ) AS composite_alpha_raw
  FROM pillars p
),
final_scored AS (
  SELECT
    c.*,
    LEAST(GREATEST(
      SAFE_DIVIDE(
        c.composite_alpha_raw - AVG(c.composite_alpha_raw) OVER (PARTITION BY c.market, c.analysis_template),
        NULLIF(STDDEV_SAMP(c.composite_alpha_raw) OVER (PARTITION BY c.market, c.analysis_template), 0.0)
      ), -3.0), 3.0) AS composite_alpha_z
  FROM composite_raw c
)
SELECT
  f.as_of_date,
  f.price_date,
  f.ttm_period_end_date,
  f.latest_filing_date,
  f.security_id,
  f.ticker,
  f.company_name,
  f.market,
  f.exchange,
  f.currency,
  f.canonical_sector,
  f.analysis_template,
  f.global_usd_cap_tier,
  f.ttm_method,
  f.market_cap_usd,
  f.close_price,
  f.beta_blume,
  f.beta_raw,
  f.beta_r_squared,
  f.cost_of_equity,
  f.wacc,
  f.pe_ratio,
  f.pb_ratio,
  f.ev_to_ebitda,
  f.ev_to_fcff,
  f.roic_minus_wacc,
  f.roe_minus_ke,
  f.piotroski_pct,
  f.sloan_accruals_ratio,
  f.cfo_to_ebitda,
  f.reconciliation_gap_pct,
  f.value_z,
  f.quality_z,
  f.fcf_integrity_z,
  f.composite_alpha_z,
  IF(
    f.composite_alpha_z IS NOT NULL,
    PERCENT_RANK() OVER (
      PARTITION BY f.market, f.analysis_template
      ORDER BY f.composite_alpha_z
    ),
    NULL
  ) AS composite_alpha_pct_rank,
  f.factor_coverage_pct,
  (f.dq_ttm_error_count = 0) AS dq_passed,
  f.dq_ttm_error_count,
  f.dq_ttm_warning_count,
  'v1' AS contract_version,
  CURRENT_TIMESTAMP() AS view_evaluated_at
FROM final_scored f;
