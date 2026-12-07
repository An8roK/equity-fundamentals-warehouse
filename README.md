# Cross-Border Equity Fundamentals Warehouse & Research Workbench

A sustainable, `$0/mo` cloud-native fundamental data warehouse and interactive valuation workbench covering **192 US and Indian equities** across all 11 global sectors and three market-cap tiers. It decouples an immutable, auto-updating Layer 1 BigQuery base of atomic accounting primitives from version-controlled Layer 2 SQL semantic marts—powering both a live Streamlit research workbench and an automated Power BI executive dashboard.

### Live Applications

| Application | Purpose | Live Link |
|---|---|---|
| **Power BI Executive Dashboard** | 3-page cross-border valuation matrix, earnings quality / DuPont drill-through & pipeline DQ audit | **[Open Power BI Dashboard ↗](https://app.powerbi.com/view?r=eyJrIjoiMjdjNTZkYTUtNTFlOC00MmQ0LWIyZjctOGVkZTMyNzY2MmQ4IiwidCI6ImE3Mzc4Zjk2LTExZjUtNDQwMC04NWI3LTg4MjAzNmEwN2E4NiJ9)** |
| **Streamlit DCF Workbench** | 5-tab interactive screener, two-way FCFF waterfall, peer comparison, Reverse-DCF sensitivity lab & Global Macro ETFs | **[Open Streamlit DCF Workbench ↗](https://equity-fundamentals-warehouse-371024701820.us-west1.run.app/)** |

---

## 1. Two-Layer Cloud Architecture (`$0/mo` Target on GCP)

Operates entirely within Google Cloud's Always Free boundaries (`an8rok-labs`, BigQuery `location = US`, `< 150 MiB` active storage, scale-to-zero Cloud Run):

```mermaid
flowchart LR
    subgraph Sources["Free Institutional & Market Feeds"]
        EDGAR["SEC EDGAR CompanyFacts\n(US 10-K / 10-Q XBRL)"]
        YF["yfinance\n(India .NS, 5Y Daily OHLCV, FX, Indices)"]
        FRED["FRED Public CSV\n(DGS10, INDIRLTLT01STM)"]
        BF["Manual Backfill Drop\n(CSV / Parquet, Priority 1)"]
    end

    subgraph Refresh["Automated Weekly Refresh"]
        SCHED["Cloud Scheduler\n(Weekly Cron)"] --> JOB["Cloud Run Job (1Gi)\npython -m src.etl_pipeline"]
    end

    subgraph BQ["Google BigQuery (an8rok-labs, US)"]
        RAW["equity_raw\nstaging_*, etl_run_log,\ndq_audit_results"]
        CORE["equity_core (Layer 1)\nImmutable Atomic Primitives\ndim_security, dim_sector_map,\nfact_financials_canonical,\nfact_market_daily, fact_macro_benchmarks,\nfact_market_beta"]
        MARTS["equity_marts (Layer 2)\nVersioned v_* SQL Views ->\nMaterialized mart_* Star Tables"]
    end

    subgraph Serve["Analytical Serving"]
        UI["Cloud Run Service (512Mi)\nDual-Use python:3.14-slim\nStreamlit + Plotly (@st.cache_data)"]
        PBI["Power BI Desktop\n(Native BigQuery Connector)"]
    end

    EDGAR & YF & FRED & BF --> JOB
    JOB --> RAW
    RAW -->|"DQ Gate Pass +\nDeduped MERGE"| CORE
    CORE --> MARTS
    MARTS --> UI
    CORE & MARTS --> PBI
```

- **Dual-Use Lean Container ([Dockerfile](Dockerfile)):** One `python:3.14-slim` image serves the live Streamlit app (`512Mi` RAM, `@st.cache_data(ttl=3600)` for zero extra scans on UI interactions) and runs the weekly Cloud Run Job (`1Gi` RAM) via `--command python --args -m,src.etl_pipeline`.

---

## 2. Config-Driven Cross-Market Universe & Accounting Controls

- **Stratified 192-Equity Universe (`config/universe.yaml`, `config/sector_map.yaml`):** **96 US** + **96 India (`.NS`)** liquid equities spanning all **11 US GICS Sectors ↔ 12 NSE Macro-Economic Sectors / 22 NSE Sectors** mapped cleanly into 11 Canonical Cross-Border Sectors (elevating NSE `Realty` → `Real Estate` and `Media, Entertainment & Publication` → `Communication Services`). Stratified across `MEGA_LARGE`, `MID`, and `SMALL` tiers with BigQuery dynamically computing both **Local Market** and **Global USD** cap tiers from daily prices and `USDINR=X`.
- **SEC EDGAR Tag-Drift & CIK Continuity (`src/edgar.py`, `config/xbrl_mappings.yaml`):** Versioned, template-aware `us-gaap` priority lists handle 2016–2026 taxonomy drift (`SalesRevenueNet` → `RevenueFromContractWithCustomerExcludingAssessedTax`, REIT `PaymentsToAcquireRealEstate`, Bank pre-tax/operating interest). Optional `cik_aliases` stitch split filers—e.g., `XOM` across prior CIK `0000034088` and current `0002115436` (recovering 11 FYs + 47 Qs)—with priority-2 `yfinance_fallback` only if `< 3 FYs` remain.
- **US 10-Q Cash-Flow De-Cumulation:** Detects 6M (`160–200d`) and 9M (`250–295d`) YTD filings and recovers standalone quarters (`Q2 = 6M − Q1`, `Q3 = 9M − 6M`, `Q4 = FY − 9M`) while preserving point-in-time `filing_date`.
- **Cross-Border Sign, Equity & Interest Normalization:**
  - `capex` is stored strictly as a non-negative cash outflow (`>= 0`) across both US (positive EDGAR outflows) and India (`ABS()` applied to negative Yahoo outflows).
  - Stores both `total_equity_parent` (for ROE & P/B) and `total_equity_total` (gross of minority interest) so the automated DQ balance-sheet identity gate (`|A − (L + E_total)| / A <= 1.0%`) quarantines genuinely broken filings without false positives on minority-interest companies (`PLD`, Indian `.NS`).
  - Separates gross `interest_expense` from signed `interest_net_nonop` so net-cash firms (`WSM`, `POWL`) never invert `Kd` or interest coverage.
- **India History Preservation & TTM Transparency (`src/yahoo.py`, `src/backfill.py`):** Priority-aware, accumulate-only BigQuery `MERGE` preserves older `.NS` fiscal years as Yahoo's rolling 4–5 yr window advances. A pluggable `data/backfill/` CSV/Parquet adapter (`source_priority = 1 > yfinance = 2`) accepts 10-year Screener.in / CMIE / MCA XBRL extracts with zero SQL changes. Layer 2 explicitly tags `ttm_method` (`QUARTERLY_SUM` vs. `FY_FALLBACK` when Indian quarterly CF/D&A is absent).
- **Empirical Blume Beta (`src/macro.py`):** Bans Yahoo's distorted `.info["beta"]` (which reported `0.075` on `TCS.NS` and `0.132` on `SUNPHARMA.NS`), computing 2-year weekly OLS Beta against local market indices (`^GSPC` / `^NSEI`) with Blume shrinkage ($\beta_{\text{adj}} = \frac{2}{3}\beta_{\text{raw}} + \frac{1}{3}$).

---

## 3. Template-Gated Financial Methodology & 5-Tab Workbench

Every security is assigned an explicit `analysis_template` enforced in Layer 2 SQL (`sql/marts/`) and the UI (`main.py`):

| `analysis_template` | Active Analytical & Valuation Framework | Explicitly Suppressed (`NULL`) |
|---|---|---|
| **`CORPORATE_NON_FIN`** | Two-way FCFF (`NOPAT + D&A − CapEx − ΔNWC` vs. `CFO + Int(1−t) − CapEx`), explicit non-cash `ΔNWC` bridge (`ΔRec + ΔInv − ΔPay`), `ROIC − WACC`, 5-Factor DuPont, Piotroski F-Score (`0–9`), `EV/EBITDA`, `EV/FCFF`, 2-Stage & Reverse-DCF (`Latest TTM FCFF` vs. `3-Year Normalized FCFF Margin` toggle) | Bank PPNR, REIT FFO |
| **`FINANCIAL_INSTITUTIONS`** | `ROE − Ke` spread, `P/B`, `ROA`, `Assets/Equity`, Net Margin, 7-point applicable Piotroski F-Score | `EV/EBITDA`, `EV/FCFF`, `CapEx`, `ΔNWC`, corporate `ROIC` |
| **`REAL_ESTATE_REIT`** | FFO Proxy (`Net Income + D&A`), `Price/FFO`, `CFO Yield`, `Net Debt / Total Assets`, Interest Coverage, `P/B` | Operating `ΔNWC`, industrial `EV/EBITDA` |

### Workbench Tabs (`main.py`, `src/charts.py`)
1. **Cross-Border Screener & Sector Matrix:** Multi-facet US/India screener (Canonical & Native GICS/NSE Sector, Local vs. Global USD Cap Tier, `analysis_template`) with template-adapted Value Creation vs. Valuation quadrants and sector median tables.
2. **Company Deep-Dive & Two-Way FCFF Bridge:** Multi-year trajectory, side-by-side Two-Way FCFF waterfall & ΔNWC bridge, 5-Factor DuPont driver trends, 9-point Piotroski checklist, `ttm_method` & Blume Beta provenance, and Bank/REIT adaptive views.
3. **Peer Comparison & Interactive Valuation / Reverse-DCF Lab:** Side-by-side comparison of up to 6 US/Indian peers (`USD-Normalized` or `Local Currency`) plus an interactive 2-Stage FCFF & Brentq Reverse-DCF solver (`Latest TTM FCFF` vs. `3-Year Normalized FCFF Margin`) with a 5×5 `WACC × Terminal Growth` sensitivity heatmap.
4. **Warehouse Health, DQ Audit & Power BI Lineage:** Live BigQuery row counts, `etl_run_log` history, balance-sheet identity pass rates & quarantined exceptions, `ttm_method` coverage, `manual_backfill` status, and Power BI connection card.
5. **Global Macro ETFs:** Read-only cross-asset comparison backed by `an8rok-labs.signals_market.v1_etf_universe`, with `asset_class` / `region_code` filters, a Risk vs. Return scatter plot (`vol_252d` vs. `return_1y`), and a sortable cross-asset table (Blume Beta, 10Y Rate Beta, 1Y/3Y returns, vol, Sharpe, drawdowns, expense ratio, P/E, P/B, yield, and IG bond share).

---

## 4. Power BI Analytics Layer & Star-Schema Integration

Layer 2 materializes every `v_*` view into standard BigQuery tables (`CREATE OR REPLACE TABLE equity_marts.mart_*`) rather than BigQuery Materialized Views, which Power BI Desktop's BigQuery Navigator does not support.

- **Semantic Model:** BigQuery star schema centered on `equity_core.dim_security` with active single-direction `1:*` joins on `security_id` to `mart_cross_border_valuation`, `mart_quality_dupont`, `mart_fcff_reconciliation`, and `mart_ttm_financials` (plus `dim_sector_map` on `canonical_sector`), alongside standalone operational telemetry tables (`equity_raw.etl_run_log`, `equity_raw.dq_audit_results`).
- **Automation:** Weekly scheduled refresh in Power BI Service over native Google BigQuery cloud OAuth2, timed right after the automated Cloud Scheduler → Cloud Run Job ETL refresh so BI metrics and DQ telemetry stay continuously in sync with zero manual exports.

| Role | BigQuery Table | Join Key(s) | Cardinality |
|---|---|---|---|
| **Dimension** | `equity_core.dim_security` | `security_id` (PK), `canonical_sector` (FK) | `1 → *` to all `mart_*` |
| **Dimension** | `equity_core.dim_sector_map` | `canonical_sector` | `1 → *` sector slicer bridge |
| **Fact Marts** | `equity_marts.mart_ttm_financials`, `mart_fcff_reconciliation`, `mart_quality_dupont`, `mart_cross_border_valuation` | `security_id` (FK) | `* → 1` `dim_security` |
| **Pipeline Telemetry** | `equity_raw.etl_run_log`, `equity_raw.dq_audit_results` | Standalone operational audit tables | Unjoined (Page 3 telemetry) |

### 3-Page Executive Report Breakdown

#### Page 1 — Valuation Matrix
Cross-border valuation and value-creation matrix spanning all 192 US and Indian equities with slicers for market, `analysis_template`, sector, exchange, and cap tier. Pairs an `EV/EBITDA` vs. `ROIC − WACC` bubble scatter and sector median bar comparison with a formatted screener grid and a direct top-right link to the live Streamlit DCF Workbench.

![Power BI Page 1 — Valuation Matrix](docs/images/powerbi_page1_valuation_matrix.png)

#### Page 2 — Quality & Cash Flow
Earnings quality and cash-conversion monitor featuring right-click company drill-through, a Piotroski F-Score vs. Sloan Accruals scatter, and median two-way FCFF reconciliation gap % by sector across US and India. Anchored by a full 5-Factor DuPont and CFO vs. EBIT FCFF tearsheet table for rapid forensic accounting checks.

![Power BI Page 2 — Quality & Cash Flow](docs/images/powerbi_page2_quality_cashflow.png)

#### Page 3 — Pipeline & DQ Audit
Operational observability dashboard displaying latest ETL status, overall DQ pass rate, runtime duration, and TTM calculation coverage (`QUARTERLY_SUM` vs. `FY_FALLBACK`) split by market. Tracks categorical ETL run history (rows merged vs. duration) alongside granular latest data-quality check results and recent batch execution logs.

![Power BI Page 3 — Pipeline & DQ Audit](docs/images/powerbi_page3_pipeline_audit.png)

---

## 5. Gold Signal Contract (`an8rok-labs.signals_equity.v1_fundamental_factors`)

A thin, strictly read-only BigQuery Gold view (`location = US`, native zero-copy joins with `an8rok-labs.signals_macro.v1_cycle_phase_monthly`) defined in [sql/signals/v1_fundamental_factors.sql](sql/signals/v1_fundamental_factors.sql) and verified by [tests/test_signal_contract.py](tests/test_signal_contract.py) for downstream portfolio optimization (`portfolio-optimizer`):

- **Zero ETL Overhead:** Reads `equity_marts.mart_*`, latest `r_squared` from `equity_core.fact_market_beta`, and TTM-scoped checks (`>= ttm_period_end_date - 370d`, latest `run_id`) from `equity_raw.dq_audit_results` so signals stay automatically fresh every Monday after `equity-fundamentals-etl` runs.
- **Template-Aware Within-Cohort Factor Scoring:** Orients Value (EBITDA/FCFF/Earnings/Book/FFO/CFO yields), Quality (`piotroski_pct`, template-matched `ROIC − WACC` / `ROE − Ke` / `ROA`, core profitability), and FCF Integrity (`-sloan_accruals_ratio`, `cfo_to_ebitda`, `-ABS(reconciliation_gap_pct)`) higher = better, z-scores and winsorizes within `(market, analysis_template)` to `[-3.0, +3.0]`, and dynamically reweights active pillars (**0.40 Quality + 0.35 Value + 0.25 FCF Integrity**) into `composite_alpha_z` and `composite_alpha_pct_rank`.
- **Governance Fields:** Exposes uniform `as_of_date`, `factor_coverage_pct` (`[0, 1]`), `dq_passed`, `dq_ttm_error_count`, `dq_ttm_warning_count`, `contract_version = 'v1'`, and `view_evaluated_at`.

### Isolated Global Macro ETF Market-Data Lane (`an8rok-labs.signals_market`)
A standalone Gold dataset (`location = US`, completely isolated from `equity_*` and `signals_equity`) built by [src/etf_pipeline.py](src/etf_pipeline.py) from [config/etf_universe.yaml](config/etf_universe.yaml) and verified by [tests/test_etf_signals.py](tests/test_etf_signals.py):

- **Curated 28-ETF Cross-Asset Universe:** 18 Broad & Regional Equity ETFs covering all 13 live `signals_macro.v1_cycle_phase_monthly` regions verbatim (`USA`, `GLOBAL_SYNC`, `G20`, `G4E`, `CAN`, `GBR`, `DEU`, `FRA`, `JPN`, `KOR`, `IND`, `CHN`, `BRA`) plus ex-US sleeves (`VXUS`, `VEA`, `VWO`), 7 Fixed Income & Rates ETFs (`SHV`, `SHY`, `IEF`, `TLT`, `TIP`, `LQD`, `HYG`), and 3 Real Assets / Hedges (`GLD`, `PDBC`, `VNQ`).
- **`signals_market.v1_etf_prices_daily`:** 10Y daily OHLCV via `yfinance` (`auto_adjust=False`) preserving both `close` and dividend-adjusted `adj_close` + `daily_return`, clustered by `ticker, trade_date`, guarded against empty/partial Yahoo frames before BigQuery MERGE.
- **`signals_market.v1_etf_universe`:** Quantitative comparison metrics (`beta_raw`, `beta_blume`, `beta_r_squared` vs. `^GSPC`; empirical 10Y duration proxy `rate_beta_10y` vs. weekly `DGS10` changes; `vol_252d`, `return_1m`, `return_3m`, `return_1y`, `return_3y_cagr`, `sharpe_1y` vs. `SHV`, `max_drawdown_1y`, `max_drawdown_3y`), fund fundamentals (`expense_ratio` decimal with YAML fallback, `aum_usd`, `dividend_yield`, `holdings_turnover`, `pe_ratio`, `pb_ratio`, `top_sector`, `top_sector_weight`, `equity_weight`, `bond_weight`, `ig_bond_pct`), `dq_passed`, `as_of_date`, and `contract_version = 'v1'`.
- **Automatic Weekly Refresh:** Hooked as a non-blocking final step in `src/etl_pipeline.py` (also runnable standalone via `python -m src.etf_pipeline [--dry-run]`).

---

## 6. Local Setup, Verification & Repo Structure

```bash
# 1. Create and activate virtual environment & install lean dependencies
python -m venv .venv
# Windows: .venv\Scripts\activate  |  macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt

# 2. Run the offline 6-pillar invariant & formula verification suite (6/6)
python tests/verify_pipeline.py

# 3. Verify the live BigQuery Gold signal contracts (requires GCP ADC)
python tests/test_signal_contract.py
python tests/test_etf_signals.py

# 4. Run ETL against BigQuery (requires GCP Application Default Credentials & GCP_PROJECT_ID)
python -m src.etl_pipeline --smoke     # Fast 12-company cross-border smoke refresh
python -m src.etl_pipeline             # Full 192-company universe + signals_market refresh
python -m src.etf_pipeline [--dry-run] # Standalone Global Macro ETF lane refresh

# 5. Launch the 5-Tab Research Workbench locally
streamlit run main.py
```

### Repository Structure
See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for full schema DDLs, probe findings, and quantitative derivations.

```text
equity-fundamentals-warehouse/
├── config/
│   ├── etf_universe.yaml        # 28 curated Global Macro ETFs aligned to 13 signals_macro regions
│   ├── sector_map.yaml          # 11 US GICS <-> 12 NSE Macro / 22 NSE Sectors crosswalk
│   ├── universe.yaml            # 192 stratified US & India .NS equities + cik_aliases
│   └── xbrl_mappings.yaml       # Versioned us-gaap priority lists & yfinance .NS row maps
├── docs/
│   ├── ARCHITECTURE.md          # Authoritative two-layer design & accounting specification
│   └── images/                  # Live Power BI 3-page dashboard screenshots (1440x810)
├── sql/
│   ├── ddl/01_create_schemas_and_tables.sql
│   ├── marts/                   # 01_v_ttm_financials .. 04_v_cross_border_valuation (+ mart_*)
│   └── signals/                 # v1_fundamental_factors.sql (Gold signal view in signals_equity)
├── src/
│   ├── config.py                # YAML validation, runtime settings & dimension builders
│   ├── edgar.py                 # SEC EDGAR client, CIK stitching & 6M/9M YTD de-cumulation
│   ├── etf_pipeline.py          # Isolated Global Macro ETF pipeline (signals_market Gold lane)
│   ├── yahoo.py                 # Batched daily OHLCV + chunked .NS statements (capex >= 0)
│   ├── macro.py                 # USDINR=X, ^GSPC, ^NSEI, FRED 10Y yields & 2Y Blume Beta
│   ├── backfill.py              # Priority-1 manual CSV/Parquet historical adapter for India
│   ├── dq.py                    # Accounting identity (<=1%), sign & freshness DQ gates
│   ├── valuation.py             # WACC, Two-Way FCFF, 5-Factor DuPont & Brentq Reverse-DCF
│   ├── bq_client.py             # Deduped staging MERGE upserts & Layer 2 mart refresh
│   ├── data_access.py           # @st.cache_data(ttl=3600) BigQuery read layer
│   ├── charts.py                # Modular Plotly chart factories
│   └── etl_pipeline.py          # Cloud Run Job / CLI orchestrator (--smoke, full, daily)
├── tests/
│   ├── verify_pipeline.py       # 6-pillar automated invariant verification suite
│   ├── test_signal_contract.py  # Live Gold signal view & cross-dataset join verification
│   └── test_etf_signals.py      # Live signals_market & 13-region signals_macro join verification
├── main.py                      # 5-Tab Streamlit + Plotly Research Workbench
├── Dockerfile                   # Dual-use lean python:3.14-slim Cloud Run container
└── requirements.txt             # Lean production dependency manifest
```

---

## GCP Investment Lakehouse Ecosystem (Hub & Spokes)

This repository operates as **Spoke 2 (Equity Fundamentals & Core Market ETF Backbone)** in a decoupled 4-repo GCP Investment Lakehouse centered on the **[Institutional Portfolio Optimizer Hub (Live App)](https://portfolio-optimizer-371024701820.us-west1.run.app)** ([GitHub Repo](https://github.com/An8roK/portfolio-optimizer)).

- **Weekly Gold Publication (`an8rok-labs`, location `US`):** Publishes `signals_equity.v1_fundamental_factors`, `signals_market.v1_etf_universe`, and `signals_market.v1_etf_prices_daily` on an automated weekly schedule.
- **Downstream Hub Consumption:** Drives bottom-up satellite equity alpha ranking, coverage-scaled Black-Litterman view uncertainty ($\Omega$), and 10-year Ledoit-Wolf shrinkage covariance estimation inside the Portfolio Optimizer Hub.

| Role | Repository | Live Cloud Run App | Gold BigQuery Contract (`an8rok-labs`, `US`) |
| :--- | :--- | :--- | :--- |
| **Central Hub** | [portfolio-optimizer](https://github.com/An8roK/portfolio-optimizer) | [Live App](https://portfolio-optimizer-371024701820.us-west1.run.app) | Read-only consumer of all 4 Gold datasets (`IPS → Signal Bus → 6-Solver BL → Shadow NAV & Causal Replay`) |
| **Spoke 1: Macro** | [macro-cycle-recession-engine](https://github.com/An8roK/macro-cycle-recession-engine) | [Live App](https://macro-cycle-recession-engine-371024701820.us-west1.run.app) | `signals_macro.v1_cycle_phase_monthly`, `signals_macro.v1_cycle_forecast_monthly` |
| **Spoke 2: Equity & ETFs** | [equity-fundamentals-warehouse](https://github.com/An8roK/equity-fundamentals-warehouse) | [Live App](https://equity-fundamentals-warehouse-371024701820.us-west1.run.app) | `signals_equity.v1_fundamental_factors`, `signals_market.v1_etf_universe`, `signals_market.v1_etf_prices_daily` |
| **Spoke 3: Credit** | [credit-rating-workbench](https://github.com/An8roK/credit-rating-workbench) | [Live App](https://credit-rating-workbench-371024701820.us-west1.run.app) | `signals_credit.v1_default_risk`, `signals_credit.v1_market_spreads` |
