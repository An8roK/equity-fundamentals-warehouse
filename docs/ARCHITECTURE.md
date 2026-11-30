# Project 5: Cross-Border Equity Fundamentals Warehouse & Analytical Research Workbench — Architecture

## 1. Overview & Design Philosophy

**`equity-fundamentals-warehouse`** is a sustainable, `$0/mo` cloud-native fundamental data warehouse and cross-border analytical research workbench covering **~180–200 US and Indian equities** across all 11 global sectors and three market-cap tiers. It solves three structural problems in cross-border fundamental analysis:

1. **Source & Calendar Asymmetry:** Reconciles US SEC EDGAR XBRL filings (10+ years, mixed Dec/Sep/Jun fiscal year-ends, YTD cash flows) with Indian NSE `.NS` statements (March fiscal year-ends, rolling 4–5 year Yahoo Finance window, negative CapEx sign, absent quarterly cash flows).
2. **Sector Accounting Divergence:** Enforces strict `analysis_template` gating (`CORPORATE_NON_FIN`, `FINANCIAL_INSTITUTIONS`, `REAL_ESTATE_REIT`) so Banks and REITs are never evaluated with invalid `EV/EBITDA` or operating `ΔNWC` formulas.
3. **Analytical Reproducibility:** Enforces a **Two-Layer Warehouse Architecture** in Google BigQuery (`an8rok-labs`): Layer 1 (`equity_core`) stores *only* immutable atomic accounting primitives and market/macro series—zero pre-baked ratios—while Layer 2 (`equity_marts`) computes every financial metric transparently in version-controlled SQL views materialized into BI-ready star-schema tables.

---

## 2. Two-Layer Sustainable Cloud Architecture (`an8rok-labs`, `$0/mo` Target)

### 2.1 Execution & Serving Topology

```mermaid
flowchart LR
    subgraph Sources["External Free Data Sources"]
        EDGAR["SEC EDGAR CompanyFacts API\n(US 10-K / 10-Q XBRL)"]
        YF["yfinance\n(India .NS, Daily Prices, FX, Indices)"]
        FRED["FRED Public CSV\n(DGS10, INDIRLTLT01STM)"]
        BF["Pluggable Manual Backfill\n(CSV / Parquet, Priority 1)"]
    end

    subgraph Batch["Weekly Batch ETL ($0 Free Tier)"]
        SCHED["Cloud Scheduler\n(Weekly Cron)"] --> CRJ["Cloud Run Job\npython -m src.etl_pipeline"]
    end

    subgraph BQ["Google BigQuery (an8rok-labs, location=US)"]
        RAW["equity_raw\nstaging_*, etl_run_log,\ndq_audit_results"]
        CORE["equity_core (Layer 1)\ndim_security, dim_sector_map,\nfact_financials_canonical,\nfact_market_daily, fact_macro_benchmarks"]
        MARTS["equity_marts (Layer 2)\nv_* SQL Views -> mart_* Tables\n(CREATE OR REPLACE post-DQ)"]
    end

    subgraph Serving["Analytical Consumption"]
        APP["Cloud Run Service (512Mi RAM)\npython:3.14-slim Streamlit + Plotly\n(@st.cache_data + Offline Snapshot)"]
        PBI["Power BI Desktop\n(Direct BigQuery Star Schema)"]
    end

    EDGAR --> CRJ
    YF --> CRJ
    FRED --> CRJ
    BF --> CRJ
    CRJ --> RAW
    RAW -->|"DQ Gate Pass +\nIdempotent MERGE"| CORE
    CORE --> MARTS
    MARTS --> APP
    CORE -->|"dim_security,\ndim_sector_map"| PBI
    MARTS -->|"mart_*"| PBI
```

### 2.2 GCP Free-Tier Cost Envelope

| Component | Configuration | Free-Tier Boundary | Projected Usage (~200 Equities) |
|---|---|---|---|
| **BigQuery Storage** | `an8rok-labs`, `location = US`, 3 datasets | 10 GiB active storage / mo | `< 150 MiB` (10-yr financials + 5-yr daily prices) |
| **BigQuery Queries** | Partitioned & clustered tables; `@st.cache_data` | 1 TiB scanned / mo | `< 5 GiB` / mo (weekly ETL + Streamlit + Power BI) |
| **Cloud Run Job (ETL)** | Weekly via Cloud Scheduler (`python -m src.etl_pipeline`) | 180k vCPU-s / 360k GiB-s / mo | ~1.1–3.1 min / week (~15 min / mo) |
| **Cloud Run Service (UI)** | `python:3.14-slim`, `512Mi` RAM, scale-to-zero | 2M requests + free CPU/mem | Low-traffic research workbench, `$0/mo` |
| **External Data Feeds** | SEC EDGAR, `yfinance`, FRED public CSV | `$0` (no paid API keys) | Zero recurring data license cost |

### 2.3 Core Dependencies (Lean Runtime)

Pinned to keep the `python:3.14-slim` container fast and comfortably within `512Mi` RAM:
- **UI & Visualization:** `streamlit`, `plotly`
- **Data & Quantitative Math:** `pandas`, `numpy`, `scipy`
- **Ingestion & Config:** `yfinance`, `requests`, `pyyaml`
- **BigQuery I/O:** `google-cloud-bigquery`, `db-dtypes`, `pyarrow`
- **Secrets Hygiene:** No API keys or GCP service-account JSONs are hardcoded; runtime configuration (`GCP_PROJECT_ID`, `SEC_USER_AGENT`, optional `OFFLINE_SNAPSHOT_DIR`) loads strictly from environment variables / `.env` or Cloud Run IAM Workload Identity.

---

## 3. Verified Live Data Probe Findings (`scripts/probe_report.md`)

A 12-company stratified cross-border probe (`MSFT`, `XOM`, `WSM`, `POWL`, `JPM`, `PLD` + `TCS.NS`, `SUNPHARMA.NS`, `CUMMINSIND.NS`, `CEATLTD.NS`, `HDFCBANK.NS`, `DLF.NS`) executed on **`2026-11-30`** (`14.23s` total wall time) locked in every ingestion and normalization rule below:

| Audit Area | Verified Empirical Finding (`probe_report.md`) | Architectural Control Implemented |
|---|---|---|
| **SEC CIK Continuity (`XOM`)** | SEC `company_tickers.json` currently resolves `XOM` to new CIK `0002115436` (only 98 `us-gaap` tags, `0FY / 4Q`, missing CapEx & BS totals). | Support optional `cik_aliases` in `config/universe.yaml` (e.g., stitch `XOM` prior CIK `0000034088` + current `0002115436`) plus controlled `yfinance` fallback if `< 3 FYs` remain. |
| **XBRL Tag Drift (2016–2026)** | Tags shift post-ASC-606 and across years: `SalesRevenueNet` → `RevenueFromContractWithCustomerExcludingAssessedTax` (`WSM`, `POWL`); `InterestExpense` → `InterestExpenseNonoperating` (`MSFT`, 2016–2022) or `InterestIncomeExpenseNonoperatingNet` (`WSM`, `POWL`); `InterestExpense` → `InterestExpenseOperating` (`JPM`, 2016–2021). | Versioned, template-aware XBRL tag priority lists per primitive in `src/edgar.py`; stitch historical periods cleanly across tag transitions without overwriting newer GAAP concepts. |
| **US 10-Q Cumulative Flows** | Quarterly `cfo` and `capex` appear predominantly as 6M and 9M YTD observations (`+20` to `+22` YTD obs on `MSFT`, `WSM`, `POWL`, `JPM`, `PLD`; `+4` YTD on `XOM`). | Detect `160–200d` (6M) and `250–295d` (9M) durations and de-cumulate standalone quarters (`Q2 = 6M - Q1`, `Q3 = 9M - 6M`, `Q4 = FY - 9M`) preserving original `filing_date`. |
| **US Point-in-Time `filed`** | `filed` date populated on **100.0%** of US observations (median filing lag `34–57d` for standard filers, `215d` on `XOM` new CIK, max `397–400d`). | Store `filing_date` in `fact_financials_canonical` for point-in-time auditability and freshness DQ monitoring. |
| **Sector Tag Divergence (`JPM`, `PLD`, `HDFCBANK.NS`)** | `PLD` (REIT) reports CapEx under `PaymentsToAcquireRealEstate` (`1.80B`) and COGS under `DirectCostsOfLeasedAndRentedPropertyOrEquipment`. `JPM` (Bank) has no `OperatingIncomeLoss` (uses `IncomeLossFromContinuingOperationsBeforeIncomeTaxes...`), no `cogs`/`capex`/`current_assets`/`inventory`. `HDFCBANK.NS` likewise lacks `Cost Of Revenue`, `EBIT`, `Inventory`, `Current Assets`, `Current Liabilities`. | Three explicit `analysis_template` modes (`CORPORATE_NON_FIN`, `FINANCIAL_INSTITUTIONS`, `REAL_ESTATE_REIT`) governing both tag resolution and Layer 2 metric eligibility. |
| **CapEx Sign Asymmetry** | US EDGAR CapEx tags are **POSITIVE** outflows (`MSFT: +115.95B`, `WSM: +259.44M`, `POWL: +18.46M`, `PLD: +1.80B`). India `yfinance` `Capital Expenditure` is **NEGATIVE** (`TCS.NS: -41.46B`, `SUNPHARMA.NS: -36.09B`, `DLF.NS: -1.29B`). `CFO` is positive in both markets. | Canonical rule: store `capex` strictly as **non-negative outflow (`>= 0`)** via `ABS(capex)` during India normalization; enforce `capex >= 0` in DQ gate. |
| **Minority Interest & BS Identity** | All 5 complete US filers and all 6 India `.NS` tickers pass `A == L + E_total` at **0.0000% error** *only* when total equity includes noncontrolling interest (`StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest` for `PLD`; `Total Equity Gross Minority Interest` + `Total Liabilities Net Minority Interest` for `.NS`). | Store *both* `total_equity_parent` (for ROE / P/B) and `total_equity_total` (gross of minority interest, for the `<= 1.0%` balance-sheet identity gate). |
| **Net-Cash Interest Distortion** | `WSM` and `POWL` report `InterestIncomeExpenseNonoperatingNet` (often net interest income). Treating net interest as debt cost inverts `Kd` and Interest Coverage. | Store gross `interest_expense` separately from `interest_net_nonop` so net-cash firms never produce inverted cost of debt or negative coverage. |
| **India `.NS` Window & Missing Q-CF** | `yfinance` returns only 4–5 annual periods (`FY2022–FY2026`, March year-end). Quarterly CF and quarterly D&A are **0Q (absent)** on 5 of 6 Indian tickers (`SUNPHARMA`, `CUMMINSIND`, `CEATLTD`, `HDFCBANK`, `DLF`; only `TCS.NS` had 7Q CF), and `HDFCBANK.NS` had only 2Q IS. | (1) Accumulate-only `MERGE` upserts in BigQuery so historical `.NS` fiscal years never drop off; (2) explicit `ttm_method` (`QUARTERLY_SUM` vs. `FY_FALLBACK`); (3) pluggable `manual_backfill` adapter (`source_priority = 1 > yfinance = 2`). |
| **Broken `yfinance.info["beta"]`** | Yahoo `.info["beta"]` produced implausibly low Indian betas (`TCS.NS = 0.075`, `SUNPHARMA.NS = 0.132`, `HDFCBANK.NS = 0.394`, `DLF.NS = 0.442`). | **Ban `yfinance.info["beta"]`.** Compute empirical 2-year weekly OLS Beta vs. local index (`^GSPC` / `^NSEI`) with Blume shrinkage ($\beta_{\text{adj}} = \frac{2}{3}\beta_{\text{raw}} + \frac{1}{3}$). |
| **Macro & Benchmark Feeds** | 5-yr daily batch (`2.24s`): `USDINR=X` (`1,300` rows, `92.29`), `^GSPC` (`1,255` rows), `^NSEI` (`1,234` rows). FRED CSV (`0.69s`, HTTP 200): `DGS10` (`4.850%`, daily, 5d lag), `INDIRLTLT01STM` (`7.380%`, monthly, 60d lag). | Direct HTTP CSV fetch from FRED + single batched `yfinance.download` for FX & indices; forward-fill monthly India 10Y yield across trading dates in Layer 2. |
| **Runtime Scaling (200 Equities)** | 12-co slice took `14.23s` (`0.33s`/US ticker with `0.16s` sleep; `1.47s`/IN ticker). Projected 200-co refresh: **`182.7s` (`3.05 min`) sequential**, **`68.5s` (`1.14 min`) conservative parallel**. | Run EDGAR sequentially (`>=0.15s` throttle) and India `.NS` in throttled chunks; complete weekly full refresh in `< 3.5 min`. |

---

## 4. Planned Repository Layout

```text
equity-fundamentals-warehouse/
├── config/
│   └── universe.yaml             # ~180–200 US & India equities, sector taxonomy, templates, cik_aliases
├── docs/
│   └── ARCHITECTURE.md           # Authoritative architecture & specification (this file)
├── scripts/
│   ├── probe_fundamentals.py     # Verified read-only 12-company live probe
│   └── probe_report.md           # Empirical audit findings (2026-11-30)
├── sql/
│   ├── ddl/                      # BigQuery dataset & table DDL (equity_raw, equity_core)
│   └── marts/                    # Layer 2 SQL views (v_*) & mart refresh scripts (mart_*)
│       ├── v_ttm_financials.sql
│       ├── v_fcff_reconciliation.sql
│       ├── v_quality_dupont.sql
│       └── v_cross_border_valuation.sql
├── src/
│   ├── config_loader.py          # YAML validation & dim_security / dim_sector_map builders
│   ├── edgar.py                  # SEC EDGAR CompanyFacts client, CIK stitching, YTD de-cumulation
│   ├── yahoo.py                  # India .NS chunked ingestion, price history & manual_backfill loader
│   ├── macro.py                  # FX, index benchmarks, FRED CSV yields, 2Y weekly Blume Beta
│   ├── dq.py                     # Automated data-quality gates & equity_raw.dq_audit_results writer
│   ├── bq_client.py              # BigQuery staging, MERGE upserts, mart materialization & offline cache
│   ├── etl_pipeline.py           # Cloud Run Job entrypoint (python -m src.etl_pipeline)
│   ├── analytics.py              # Reverse-DCF solver & WACC sensitivity helpers (shared by UI & tests)
│   └── charts.py                 # Reusable Plotly chart factories (quadrant, FCFF waterfall, DuPont)
├── tests/
│   └── verify_pipeline.py        # 6-pillar deterministic verification suite
├── main.py                       # 4-Tab Streamlit Research Workbench
├── Dockerfile                    # python:3.14-slim image for Cloud Run Service & Job
└── requirements.txt              # Lean 11-package dependency manifest
```

---

## 5. Config-Driven Multi-Cap & Cross-Market Universe (`config/universe.yaml`)

### 5.1 Universe Stratification & Schema

- **Target Coverage:** **~180–200 equities** (`~95 US` + `~95 India .NS`), covering all **11 Canonical Cross-Border Sectors** and stratified into `MEGA_LARGE`, `MID`, and `SMALL` cap tiers within each market and sector (~2–3 representatives per cap tier where market structure permits).
- **Dynamic Cap-Tier Classification:** `seed_cap_tier` is used strictly for balanced universe curation. In Layer 2, BigQuery dynamically computes:
  - `local_cap_tier`: Derived from latest `fact_market_daily.market_cap_local` using market-appropriate local thresholds (US USD vs. India INR SEBI-aligned Large/Mid/Small bands).
  - `global_usd_cap_tier`: Derived from `market_cap_local / usdinr_close` (for `IN`) so US and Indian peers can be compared on an identical USD market-cap scale (`Mega/Large >= $10B`, `Mid $2B–$10B`, `Small < $2B`).

**Ticker Entry Schema (`config/universe.yaml`):**

```yaml
equities:
  - ticker: "XOM"
    market: "US"
    exchange: "NYSE"
    currency: "USD"
    native_sector: "Energy"
    native_macro_sector: "Energy"
    canonical_sector: "Energy"
    analysis_template: "CORPORATE_NON_FIN"   # CORPORATE_NON_FIN | FINANCIAL_INSTITUTIONS | REAL_ESTATE_REIT
    seed_cap_tier: "MEGA_LARGE"              # MEGA_LARGE | MID | SMALL
    cik_aliases: ["0000034088", "0002115436"] # Optional: prior + current SEC CIKs

  - ticker: "HDFCBANK.NS"
    market: "IN"
    exchange: "NSE"
    currency: "INR"
    native_sector: "Financial Services"
    native_macro_sector: "Financial Services"
    canonical_sector: "Financials"
    analysis_template: "FINANCIAL_INSTITUTIONS"
    seed_cap_tier: "MEGA_LARGE"
```

### 5.2 Canonical Cross-Border Sector Taxonomy (`dim_sector_map`)

Maps all **11 US GICS Sectors** cleanly against all **12 NSE Macro-Economic Sectors / 22 NSE Sectors** with zero orphan categories. Notably, NSE's `Realty` and `Media, Entertainment & Publication` (which sit under NSE's broad `Consumer Discretionary` macro group) are aligned to their true economic GICS counterparts (`Real Estate` and `Communication Services`):

| # | `canonical_sector` | US GICS Sector (11) | NSE Macro-Economic Sector (12) | NSE Sector (22) | Default `analysis_template` |
|---:|---|---|---|---|---|
| 1 | **Information Technology** | Information Technology | Information Technology | Information Technology | `CORPORATE_NON_FIN` |
| 2 | **Financials** | Financials | Financial Services | Financial Services | `FINANCIAL_INSTITUTIONS` |
| 3 | **Health Care** | Health Care | Healthcare | Healthcare | `CORPORATE_NON_FIN` |
| 4 | **Consumer Discretionary** | Consumer Discretionary | Consumer Discretionary | Automobile and Auto Components; Consumer Durables; Consumer Services; Textiles | `CORPORATE_NON_FIN` |
| 5 | **Consumer Staples** | Consumer Staples | Fast Moving Consumer Goods | Fast Moving Consumer Goods | `CORPORATE_NON_FIN` |
| 6 | **Industrials** | Industrials | Industrials; Services; Diversified | Capital Goods; Construction; Services; Diversified | `CORPORATE_NON_FIN` |
| 7 | **Energy** | Energy | Energy | Oil, Gas & Consumable Fuels | `CORPORATE_NON_FIN` |
| 8 | **Materials** | Materials | Commodities | Chemicals; Construction Materials; Forest Materials; Metals & Mining | `CORPORATE_NON_FIN` |
| 9 | **Communication Services** | Communication Services | Telecommunication; Consumer Discretionary | Telecommunication; Media, Entertainment & Publication | `CORPORATE_NON_FIN` |
| 10 | **Utilities** | Utilities | Utilities | Power; Utilities | `CORPORATE_NON_FIN` |
| 11 | **Real Estate** | Real Estate | Consumer Discretionary | Realty | `REAL_ESTATE_REIT` |

---

## 6. BigQuery 3-Dataset Schema Design

All three datasets reside in `an8rok-labs` (`location = US`).

### 6.1 `equity_raw` (Operational Staging & Governance)
- `staging_financials`: Ephemeral `WRITE_TRUNCATE` landing table per ETL run before DQ gating and `MERGE`.
- `staging_market_daily`: Ephemeral daily OHLCV, shares, and market-cap landing table.
- `etl_run_log`: Run audit (`run_id`, `started_at`, `finished_at`, `status`, `us_tickers_ok`, `in_tickers_ok`, `rows_merged`, `duration_sec`, `error_summary`).
- `dq_audit_results`: Granular per-check audit rows (`run_id`, `checked_at`, `security_id`, `ticker`, `market`, `period_end_date`, `period_type`, `rule_name`, `severity`, `passed`, `observed_value`, `threshold`, `details`).

### 6.2 `equity_core` (Layer 1 — Immutable Curated Base, Zero Pre-Baked Ratios)

1. **`dim_security`** (Grain: 1 row per `security_id`):
   - `security_id` (STRING PK, e.g., `US:MSFT`, `IN:TCS.NS`), `ticker`, `company_name`, `market` (`US`/`IN`), `exchange`, `currency` (`USD`/`INR`), `canonical_sector`, `native_sector`, `native_macro_sector`, `analysis_template`, `seed_cap_tier`, `primary_cik`, `cik_aliases` (`ARRAY<STRING>`), `is_active`, `updated_at`.
2. **`dim_sector_map`** (Grain: 1 row per `(market, native_macro_sector, native_sector)`):
   - `market`, `native_macro_sector`, `native_sector`, `canonical_sector`, `default_template`.
3. **`fact_financials_canonical`** (Grain: `(security_id, period_end_date, period_type)` | **Partitioned by `period_end_date`**, **Clustered by `market, ticker, period_type`**):
   - **Keys & Lineage:** `security_id`, `ticker`, `market`, `currency`, `period_end_date` (`DATE`), `period_type` (`FY` | `Q1` | `Q2` | `Q3` | `Q4`), `fiscal_year`, `filing_date` (`DATE`), `source_system` (`manual_backfill` | `sec_edgar` | `yfinance` | `yfinance_fallback`), `source_priority` (`INT64`: `1` = highest, `2` = fallback/standard Yahoo), `is_decumulated` (`BOOL`), `ingested_at`.
   - **Atomic Income Statement Primitives:** `revenue`, `cogs`, `ebit`, `da`, `interest_expense` (gross), `interest_net_nonop` (signed net non-operating interest), `pretax_income`, `tax_expense`, `net_income`, `shares_diluted`.
   - **Atomic Balance Sheet Primitives:** `cash`, `receivables`, `inventory`, `payables`, `current_assets`, `current_liabilities`, `short_term_debt`, `long_term_debt`, `total_assets`, `total_liabilities`, `total_equity_parent` (common/stockholders' equity), `total_equity_total` (gross of minority interest).
   - **Atomic Cash Flow Primitives:** `cfo`, `capex` (strictly `>= 0` outflow).
4. **`fact_market_daily`** (Grain: `(security_id, trade_date)` | **Partitioned by `trade_date`**, **Clustered by `market, ticker`**):
   - `security_id`, `ticker`, `market`, `currency`, `trade_date` (`DATE`), `close_price`, `adj_close`, `volume`, `shares_outstanding`, `market_cap_local`, `ingested_at`.
5. **`fact_macro_benchmarks`** (Grain: `(series_id, obs_date)` | Partitioned by `obs_date`, Clustered by `series_id`):
   - `series_id` (`USDINR=X`, `^GSPC`, `^NSEI`, `DGS10`, `INDIRLTLT01STM`), `obs_date` (`DATE`), `value` (`FLOAT64`), `unit` (`FX` | `INDEX` | `PCT`), `frequency` (`DAILY` | `MONTHLY`), `ingested_at`.
   - Also holds empirical rolling beta snapshots in `fact_security_beta` (or dedicated table `equity_core.fact_market_beta`: `security_id`, `as_of_date`, `benchmark_symbol`, `beta_raw`, `beta_blume`, `obs_weeks`, `r_squared`) updated weekly alongside prices so Layer 2 WACC remains pure SQL.

### 6.3 `equity_marts` (Layer 2 — Semantic & Comparison Layer)
Every semantic model is defined as a version-controlled SQL view (`v_*`) under `sql/marts/` and materialized at the end of every passing ETL run via `CREATE OR REPLACE TABLE equity_marts.mart_* AS SELECT * FROM equity_marts.v_*`:
- `v_ttm_financials` → **`mart_ttm_financials`**
- `v_fcff_reconciliation` → **`mart_fcff_reconciliation`**
- `v_quality_dupont` → **`mart_quality_dupont`**
- `v_cross_border_valuation` → **`mart_cross_border_valuation`**

*Why materialized `mart_*` tables instead of BigQuery Materialized Views?* BigQuery Materialized Views restrict multi-table joins, window functions, and cross-CTE analytic queries needed for TTM, Piotroski, and WACC, and can cause connector quirks in Power BI Desktop. Standard `mart_*` tables refreshed post-ETL guarantee zero-cost instant reads in Streamlit (`@st.cache_data`), full SQL expressiveness, and native Power BI DirectQuery/Import compatibility.

---

## 7. Verified Ingestion, Normalization & Data-Quality Rules

### 7.1 US SEC EDGAR CompanyFacts (`src/edgar.py`)
- **Fair Access:** Mandatory SEC-compliant `User-Agent` header loaded from `SEC_USER_AGENT` env var; strict `>= 0.15s` (default `0.16–0.20s`) sleep between requests with exponential backoff on HTTP `429`/`5xx`.
- **CIK Alias Stitching:** Fetch CompanyFacts JSON for every CIK in `[primary_cik] + cik_aliases` (e.g., `XOM`: `0000034088` + `0002115436`), deduplicating by `(period_end_date, period_type)` preferring the latest `filing_date`.
- **Versioned Template-Aware Tag Priority Lists:** Resolve primitives using ordered `us-gaap` lists tailored to `analysis_template` to survive 2016–2026 taxonomy drift:
  - `revenue`: `RevenueFromContractWithCustomerExcludingAssessedTax` → `RevenueFromContractWithCustomerIncludingAssessedTax` → `Revenues` → `RevenuesNetOfInterestExpense` → `SalesRevenueNet`.
  - `ebit`: `OperatingIncomeLoss` (`CORPORATE_NON_FIN` / `REAL_ESTATE_REIT`); `IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest` (`FINANCIAL_INSTITUTIONS` pre-tax operating proxy).
  - `interest_expense` (gross): `InterestExpense` → `InterestExpenseDebt` → `InterestExpenseNonoperating` → `InterestAndDebtExpense` → `InterestExpenseOperating` (Banks). Separately map `InterestIncomeExpenseNonoperatingNet` / `InterestIncomeExpenseNet` to `interest_net_nonop` so net-cash firms (`WSM`, `POWL`) never pollute gross debt service.
  - `capex`: `PaymentsToAcquirePropertyPlantAndEquipment` (`CORPORATE_NON_FIN`); `PaymentsToAcquireRealEstate` → `PaymentsToAcquirePropertyPlantAndEquipment` (`REAL_ESTATE_REIT`); intentionally `NULL` for `FINANCIAL_INSTITUTIONS`.
  - `total_equity_parent` vs. `total_equity_total`: `StockholdersEquity` → `total_equity_parent`; `StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest` (fallback to `StockholdersEquity` when NCI is absent) → `total_equity_total` (fixes `PLD` exact identity).
- **Quarterly Flow De-Cumulation:** Inspect `(end - start).days` on 10-Q/10-K flow facts (`revenue`, `cogs`, `ebit`, `da`, `interest_*`, `tax_expense`, `net_income`, `cfo`, `capex`):
  - `75–110d` → standalone quarter (`Q1`/`Q2`/`Q3`).
  - `160–200d` → 6M YTD → derive standalone `Q2 = 6M - Q1`.
  - `250–295d` → 9M YTD → derive standalone `Q3 = 9M - 6M`.
  - `350–380d` → Full Year (`FY`) → derive standalone `Q4 = FY - 9M` (or `FY - (Q1 + Q2 + Q3)` if standalone quarters exist).
  - Preserve the original `10-Q`/`10-K` `filing_date` on derived rows and set `is_decumulated = TRUE`.
- **Controlled Fallback:** If an EDGAR ticker yields `< 3 FYs` even after `cik_aliases`, permit a controlled `yfinance` fallback tagged `source_system = 'yfinance_fallback'` with `source_priority = 2` (never overwriting `sec_edgar` `source_priority = 1` periods).

### 7.2 India `.NS` Ingestion & Pluggable Backfill Adapter (`src/yahoo.py`)
- **Chunked Throttled Fetch:** Pull annual and quarterly IS/BS/CF in conservative throttled chunks (`~1.47s`/ticker observed) using verified `.NS` row mappings:
  - IS: `Total Revenue`, `Cost Of Revenue`, `EBIT`, `Tax Provision`, `Net Income`, `Interest Expense`, `Diluted Average Shares`.
  - BS: `Cash And Cash Equivalents`, `Accounts Receivable`, `Inventory`, `Accounts Payable`, `Current Assets`, `Current Liabilities`, `Current Debt` / `Current Debt And Capital Lease Obligation`, `Long Term Debt` / `Long Term Debt And Capital Lease Obligation`, `Total Assets`, `Total Liabilities Net Minority Interest`, `Stockholders Equity` (`total_equity_parent`), `Total Equity Gross Minority Interest` (`total_equity_total`).
  - CF: `Operating Cash Flow`, `Capital Expenditure` (normalized via `ABS()`), `Depreciation And Amortization`.
- **Accumulate-Only `MERGE` Policy:** Upsert into `fact_financials_canonical` keyed on `(security_id, period_end_date, period_type)`. Never `DELETE` older Indian fiscal years when Yahoo's rolling 4–5 year window advances; update an existing period *only* when `incoming.source_priority <= existing.source_priority`.
- **Pluggable `manual_backfill` Adapter:** Scans a configured drop directory (`data/backfill/*.csv` or `*.parquet`) conforming to the canonical primitive schema and loads records with `source_system = 'manual_backfill'` and **`source_priority = 1`** (`> yfinance = 2`). Allows seamless 10-year Screener.in / CMIE Prowess / MCA XBRL enrichment anytime with zero downstream SQL changes.

### 7.3 Macro Feeds & Empirical Blume Beta (`src/macro.py`)
- **Market & FX Series:** Single batched `yfinance.download` (5-year daily) for `USDINR=X`, `^GSPC`, `^NSEI`, plus chunked equity OHLCV (`fact_market_daily`).
- **Risk-Free Rates (FRED Public CSV):** Direct HTTPS fetch (no API key) from `https://fred.stlouisfed.org/graph/fredgraph.csv?id=DGS10` (US 10Y) and `...id=INDIRLTLT01STM` (India 10Y, monthly forward-filled in Layer 2).
- **Empirical 2-Year Weekly OLS Beta with Blume Shrinkage:** Never read `yfinance.info["beta"]`. Resample 104 weekly adjusted-close returns (`W-FRI`) for each equity against its local market benchmark (`^GSPC` for `US`, `^NSEI` for `IN`), require `>= 52` overlapping weeks, estimate OLS slope $\beta_{\text{raw}} = \frac{\text{Cov}(r_i, r_m)}{\text{Var}(r_m)}$, and apply Blume adjustment:

$$\beta_{\text{adj}} = \frac{2}{3}\beta_{\text{raw}} + \frac{1}{3}$$

### 7.4 Automated Data Quality Gates (`src/dq.py`)
Executed on `equity_raw.staging_financials` *before* merging into `equity_core` and refreshing `equity_marts`. Every check writes an audit row to `equity_raw.dq_audit_results`:

| Rule Name | Scope | Threshold / Condition | On Failure |
|---|---|---|---|
| `bs_identity_check` | All templates with BS totals | $\frac{|A - (L + E_{\text{total}})|}{A} \le 1.0\%$ | Quarantine row (do not merge), log `ERROR` |
| `positive_revenue_assets` | All templates | `revenue > 0` and `total_assets > 0` | Quarantine row, log `ERROR` |
| `non_negative_capex` | Non-null `capex` | `capex >= 0` | Reject batch normalization bug, log `ERROR` |
| `freshness_prices` | `fact_market_daily` & FX | Latest `trade_date` within 5 calendar days | Log `WARN` alert surfaced in Tab 4 |
| `freshness_macro` | `DGS10` / `INDIRLTLT01STM` | `DGS10 <= 10d`; `INDIRLTLT01STM <= 75d` (monthly lag) | Log `WARN` alert surfaced in Tab 4 |

---

## 8. Layer 2 Semantic Marts & Financial Formulas (`sql/marts/`)

### 8.1 `v_ttm_financials` → `mart_ttm_financials`
Standardizes disparate fiscal calendars (US Dec/Sep/Jun vs. India Mar) to a comparable trailing-twelve-month basis:
- **Flow primitives (`QUARTERLY_SUM`):** Sum the latest 4 consecutive standalone quarters (`Q1–Q4`) when all 4 quarters are present and non-null for the required flow items.
- **Graceful Indian Fallback (`FY_FALLBACK`):** When quarterly `cfo`, `capex`, or `da` is absent (observed on 5 of 6 Indian `.NS` probe tickers) or `< 4` quarters exist (`HDFCBANK.NS`), fall back cleanly to the latest audited `FY` row for missing cash-flow/D&A fields (or entire TTM slice) and explicitly tag `ttm_method = 'FY_FALLBACK'` (or `'HYBRID_IS_Q_CF_FY'` where IS is 4Q-summed and CF/D&A uses latest FY—mapped cleanly in summary rollups to `QUARTERLY_SUM` vs. `FY_FALLBACK`).
- **Balance-sheet stock primitives:** Point-in-time from the latest available `period_end_date` (with `t-1` prior-year snapshot joined for YoY deltas and averages).

### 8.2 `v_fcff_reconciliation` → `mart_fcff_reconciliation`
Scoped strictly to `analysis_template = 'CORPORATE_NON_FIN'` (returns `NULL` for Banks & REITs):
- **Effective Tax Rate ($t$):** Clamped to $[0\%, 45\%]$ using $\text{tax\_expense} / \text{pretax\_income}$ (defaulting to statutory `21%` US / `25.17%` India if pre-tax income $\le 0$).
- **NOPAT:** $\text{EBIT} \times (1 - t)$
- **Non-Cash Working Capital Bridge ($\Delta\text{NWC}$):**

$$\Delta\text{NWC}_t = (\text{Receivables}_t - \text{Receivables}_{t-1}) + (\text{Inventory}_t - \text{Inventory}_{t-1}) - (\text{Payables}_t - \text{Payables}_{t-1})$$

- **Two-Way FCFF Reconciliation:**
  - **Method A (Operating / NOPAT Build):** $\text{FCFF}_{\text{NOPAT}} = \text{NOPAT} + \text{D\&A} - \text{CapEx} - \Delta\text{NWC}$
  - **Method B (Cash-Flow Build):** $\text{FCFF}_{\text{CFO}} = \text{CFO} + \text{Interest}_{\text{gross}} \times (1 - t) - \text{CapEx}$
  - **Reconciliation Gap %:** $\frac{|\text{FCFF}_{\text{NOPAT}} - \text{FCFF}_{\text{CFO}}|}{\max(|\text{FCFF}_{\text{CFO}}|, |\text{Revenue}| \times 0.01)}$ (surfaces stock-based comp, deferred taxes, and other non-cash working-capital items).

### 8.3 `v_quality_dupont` → `mart_quality_dupont`
- **5-Factor DuPont Identity** (holds exactly for all `CORPORATE_NON_FIN` rows with positive EBT, EBIT, Revenue, Assets, Equity):

$$\text{ROE} = \underbrace{\frac{\text{Net Income}}{\text{EBT}}}_{\text{Tax Burden}} \times \underbrace{\frac{\text{EBT}}{\text{EBIT}}}_{\text{Interest Burden}} \times \underbrace{\frac{\text{EBIT}}{\text{Revenue}}}_{\text{EBIT Margin}} \times \underbrace{\frac{\text{Revenue}}{\text{Avg Assets}}}_{\text{Asset Turnover}} \times \underbrace{\frac{\text{Avg Assets}}{\text{Avg Equity}_{\text{parent}}}}_{\text{Financial Leverage}}$$

- **Cash Conversion:** $\text{CFO} / \text{EBITDA}$ and $\text{FCFF}_{\text{CFO}} / \text{NOPAT}$ (`CORPORATE_NON_FIN`).
- **Sloan Accruals Ratio:** $(\text{Net Income} - \text{CFO}) / \text{Avg Total Assets}$.
- **Piotroski F-Score (`0–9`):** Sum of 9 binary signals across Profitability (`ROA > 0`, `CFO > 0`, `ΔROA > 0`, `CFO > Net Income`), Leverage/Liquidity (`ΔLong-Term Debt/Assets < 0`, `ΔCurrent Ratio > 0`, `ΔShares Diluted <= 0`), and Operating Efficiency (`ΔGross Margin > 0`, `ΔAsset Turnover > 0`). (Liquidity/Gross Margin checks gracefully gated for `FINANCIAL_INSTITUTIONS` where unavailable.)

### 8.4 `v_cross_border_valuation` → `mart_cross_border_valuation`
- **Country-Adjusted Cost of Capital (WACC):**
  - Risk-Free Rate ($R_f$): Latest FRED `DGS10` (US) or `INDIRLTLT01STM` (India).
  - Country Equity Risk Premium ($\text{ERP}_c$): Configurable benchmark (default US `4.50%`, India `6.25%` reflecting sovereign country risk premium).
  - Cost of Equity: $K_e = R_f + \beta_{\text{adj}} \times \text{ERP}_c$ (using Blume-adjusted empirical Beta).
  - Pre-Tax Cost of Debt ($K_d$): $\text{Interest}_{\text{gross}} / \text{Avg Total Debt}$ clamped to $[R_f + 0.5\%, R_f + 8.0\%]$ (using gross `interest_expense`, never `interest_net_nonop`, preventing net-cash inversion).
  - $\text{WACC} = w_E K_e + w_D K_d (1 - t)$, with market-value weights from `market_cap_local` and `total_debt`.
- **Economic Spread:** $\text{ROIC} = \text{NOPAT} / (\text{Total Debt} + \text{Total Equity}_{\text{total}} - \text{Cash})$, Economic Spread $= \text{ROIC} - \text{WACC}$ (`CORPORATE_NON_FIN`) or $\text{ROE} - K_e$ (`FINANCIAL_INSTITUTIONS`).
- **Template-Gated Valuation Multiples:**

| `analysis_template` | Active Valuation & Quality Metrics | Explicitly Suppressed (`NULL`) |
|---|---|---|
| **`CORPORATE_NON_FIN`** | `EV/EBITDA`, `EV/FCFF`, `P/E`, `ROIC`, `ROIC - WACC`, Reverse-DCF implied 5-yr FCF CAGR | Bank PPNR, REIT FFO |
| **`FINANCIAL_INSTITUTIONS`** | `ROE - Ke`, `P/B` (using `total_equity_parent`), `ROA`, `Assets/Equity`, Pre-Provision / Net Margin | `EV/EBITDA`, `EV/FCFF`, `ΔNWC`, `ROIC` |
| **`REAL_ESTATE_REIT`** | `FFO` proxy (`Net Income + D&A`), `Price/FFO`, `CFO Yield` (`CFO / Market Cap`), `Net Debt / Total Assets`, Interest Coverage (`EBIT / Interest_gross`), `P/B` | Operating `ΔNWC`, `EV/EBITDA` (optional secondary only, never primary) |

- **Reverse-DCF Implied 5-Yr FCF CAGR:** Solves via `scipy.optimize.brentq` (and closed-form SQL approximation in mart, exact numerical solve in `src/analytics.py`) for the 5-year FCF growth rate $g$ such that $\text{PV}(\text{FCFF}_{1..5}, g, \text{WACC}) + \text{PV}(\text{TV}, g_{\text{term}}, \text{WACC}) = \text{Enterprise Value}$ (with terminal growth $g_{\text{term}}$ bounded below $\text{WACC} - 1.5\%$, e.g., `2.5%` US / `4.5%` India).

---

## 9. Power BI Desktop Star-Schema Integration

Because Layer 2 materializes standard BigQuery tables (`mart_*`) alongside Layer 1 dimensions, **Power BI Desktop** connects via the native Google BigQuery connector (`an8rok-labs`) with **zero Power Query remodeling**:

| Role | BigQuery Table | Primary / Foreign Join Keys | Cardinality |
|---|---|---|---|
| **Dimension** | `equity_core.dim_security` | `security_id` (PK), `canonical_sector` (FK) | `1` → `*` to all `mart_*` |
| **Dimension** | `equity_core.dim_sector_map` | `canonical_sector` (1:Many bridge / sector slicer) | `1` → `*` to `dim_security` |
| **Fact Mart** | `equity_marts.mart_ttm_financials` | `security_id` (FK) | `*` → `1` `dim_security` |
| **Fact Mart** | `equity_marts.mart_fcff_reconciliation` | `security_id` (FK) | `*` → `1` `dim_security` |
| **Fact Mart** | `equity_marts.mart_quality_dupont` | `security_id` (FK) | `*` → `1` `dim_security` |
| **Fact Mart** | `equity_marts.mart_cross_border_valuation` | `security_id` (FK) | `*` → `1` `dim_security` |

**Connection Workflow:** Import `dim_security`, `dim_sector_map`, and the four `mart_*` tables into Power BI Desktop → auto-detect single-direction relationships on `security_id` (and `canonical_sector` for cross-border sector slicers) → filter visuals directly by `market`, `canonical_sector`, `native_sector`, `local_cap_tier` / `global_usd_cap_tier`, and `analysis_template`.

---

## 10. 4-Tab Streamlit + Plotly Research Workbench (`main.py`, `src/charts.py`)

Deployed on Cloud Run (`python:3.14-slim`, `512Mi` RAM). Queries **only** `equity_marts.mart_*`, `equity_core.dim_*`, and `equity_raw.dq_audit_results` / `etl_run_log`, wrapped in `@st.cache_data(ttl=3600)`. Includes a clean **local/offline Parquet snapshot fallback** (`OFFLINE_SNAPSHOT_DIR`) for deterministic unit testing and air-gapped demos.

1. **Tab 1 — Cross-Border Screener & Sector Matrix**
   - Multi-facet filters: `Market` (`US`/`IN`), `Canonical Sector`, `Native GICS/NSE Sector`, `Cap Tier` (`Local` or `Global USD`: `Mega/Large`, `Mid`, `Small`), and `analysis_template`.
   - Interactive Plotly **Value-Creation Quadrant**: `ROIC - WACC` (or `ROE - Ke` for `FINANCIAL_INSTITUTIONS`) on X-axis vs. template-valid Valuation Multiple (`EV/EBITDA`, `P/B`, or `Price/FFO`) on Y-axis, colored by Market/Sector and sized by USD Market Cap, plus sortable screener dataframe.
2. **Tab 2 — Company Deep-Dive & Two-Way FCFF Bridge**
   - Multi-year Revenue, EBIT, and FCFF trend chart (`fact_financials_canonical` history).
   - **Two-Way FCFF Reconciliation Waterfall** (`CORPORATE_NON_FIN`): side-by-side bridge (`NOPAT → +D&A → -CapEx → -ΔNWC` vs. `CFO → +Int(1-t) → -CapEx`) with reconciliation gap % badge.
   - **5-Factor DuPont Decomposition** chart & table + **Piotroski F-Score (0–9)** pass/fail checklist.
   - **Template-Adaptive View:** Automatically swaps FCFF waterfall for Bank metrics (`ROE - Ke`, `P/B`, `ROA`, `Assets/Equity`, Net Margin) on `FINANCIAL_INSTITUTIONS` and REIT metrics (`FFO`, `Price/FFO`, `CFO Yield`, `Net Debt / Total Assets`, Interest Coverage) on `REAL_ESTATE_REIT`.
3. **Tab 3 — Peer Comparison & Interactive Valuation / Reverse-DCF Lab**
   - Side-by-side multi-ticker comparison (e.g., `MSFT` vs. `TCS.NS`, `JPM` vs. `HDFCBANK.NS`, `PLD` vs. `DLF.NS`) with toggle between **Local Currency** and **USD-Normalized** (using historical/spot `USDINR=X`).
   - Interactive **WACC × Terminal Growth** DCF Valuation Sensitivity Matrix (heatmap) and live **Reverse-DCF Implied 5-Yr FCF CAGR Solver** showing market-implied growth vs. historical CAGR.
4. **Tab 4 — Warehouse Health, DQ Audit & Lineage**
   - Live BigQuery table row counts across `equity_raw`, `equity_core`, and `equity_marts`.
   - Latest `filing_date`, `trade_date`, FX, and FRED yield timestamps with freshness status pills.
   - Balance-sheet identity (`<= 1.0%`) pass rate, `ttm_method` coverage breakdown (`QUARTERLY_SUM` vs. `FY_FALLBACK` by market), CIK alias / `yfinance_fallback` counts, and `manual_backfill` adapter ingestion status.

---

## 11. Automated Verification Suite (`tests/verify_pipeline.py`)

Runs locally (zero GCP billing required, using deterministic fixtures and offline snapshots) as a mandatory pre-merge and pre-deploy gate covering six invariants:

1. **XBRL YTD Flow De-Cumulation:** Verifies exact recovery of standalone quarters (`Q2 = 6M - Q1`, `Q3 = 9M - 6M`, `Q4 = FY - 9M`) from `160–200d` / `250–295d` / `FY` observations while preserving original `filing_date`.
2. **CapEx Sign Unification & BS Identity Gate:** Verifies negative India `.NS` `Capital Expenditure` normalizes strictly to `>= 0` matching US positive outflows, and verifies `dq.py` passes `|A - (L + E_total)| / A <= 1.0%` (including minority-interest cases like `PLD` and `.NS`) while quarantining synthetic `> 1.0%` violations.
3. **Two-Way FCFF & Non-Cash `ΔNWC` Math:** Verifies exact equality of `ΔNWC = ΔReceivables + ΔInventory - ΔPayables`, Method A (`NOPAT + D&A - CapEx - ΔNWC`), Method B (`CFO + Int(1-t) - CapEx`), and reconciliation gap %.
4. **5-Factor DuPont Product Identity:** Asserts `Tax Burden × Interest Burden × EBIT Margin × Asset Turnover × Financial Leverage == ROE` within floating-point tolerance (`1e-9`).
5. **Blume Beta & WACC / Reverse-DCF Solver Accuracy:** Verifies 2-year weekly OLS slope + Blume shrinkage ($\frac{2}{3}\beta_{\text{raw}} + \frac{1}{3}$), gross-interest-only `Kd` (net-cash safety), and round-trip accuracy of the Reverse-DCF implied 5-yr FCF CAGR solver (`DCF(solved_cagr) == Enterprise Value` within `1e-6`).
6. **`analysis_template` Gating:** Verifies `FINANCIAL_INSTITUTIONS` (`JPM`, `HDFCBANK.NS`) and `REAL_ESTATE_REIT` (`PLD`, `DLF.NS`) strictly output `NULL` for suppressed metrics (`EV/EBITDA`, `ΔNWC`, corporate `ROIC`) while populating their respective Bank/REIT valuation metrics.
