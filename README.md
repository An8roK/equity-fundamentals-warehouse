# Cross-Border Equity Fundamentals Warehouse & Research Workbench

**Live Workbench:** **[https://equity-fundamentals-warehouse-371024701820.us-west1.run.app/](https://equity-fundamentals-warehouse-371024701820.us-west1.run.app/)**

A sustainable, `$0/mo` cloud-native fundamental data warehouse and interactive valuation workbench covering **192 US and Indian equities** across all 11 global sectors and three market-cap tiers. It decouples an immutable, auto-updating Layer 1 BigQuery base of atomic accounting primitives from version-controlled Layer 2 SQL semantic marts—powering both a live Streamlit research workbench and zero-remodeling Power BI Desktop analytics.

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

## 3. Template-Gated Financial Methodology & 4-Tab Workbench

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

---

## 4. Power BI Desktop Star-Schema Connection

Layer 2 materializes every `v_*` view into standard BigQuery tables (`CREATE OR REPLACE TABLE equity_marts.mart_*`) rather than BigQuery Materialized Views, which Power BI Desktop's BigQuery Navigator does not support. Connect via **Power BI Desktop → Get Data → Google BigQuery (`an8rok-labs`)** with zero Power Query remodeling:

| Role | BigQuery Table | Join Key(s) | Cardinality |
|---|---|---|---|
| **Dimension** | `equity_core.dim_security` | `security_id` (PK), `canonical_sector` (FK) | `1 → *` to all `mart_*` |
| **Dimension** | `equity_core.dim_sector_map` | `canonical_sector` | `1 → *` sector slicer bridge |
| **Fact Marts** | `equity_marts.mart_ttm_financials`, `mart_fcff_reconciliation`, `mart_quality_dupont`, `mart_cross_border_valuation` | `security_id` (FK) | `* → 1` `dim_security` |

---

## 5. Local Setup, Verification & Repo Structure

```bash
# 1. Create and activate virtual environment & install lean dependencies
python -m venv .venv
# Windows: .venv\Scripts\activate  |  macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt

# 2. Run the offline 6-pillar invariant & formula verification suite (6/6)
python tests/verify_pipeline.py

# 3. Run ETL against BigQuery (requires GCP Application Default Credentials & GCP_PROJECT_ID)
python -m src.etl_pipeline --smoke     # Fast 12-company cross-border smoke refresh
python -m src.etl_pipeline             # Full 192-company universe refresh

# 4. Launch the 4-Tab Research Workbench locally
streamlit run main.py
```

### Repository Structure
See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for full schema DDLs, probe findings, and quantitative derivations.

```text
equity-fundamentals-warehouse/
├── config/
│   ├── sector_map.yaml          # 11 US GICS <-> 12 NSE Macro / 22 NSE Sectors crosswalk
│   ├── universe.yaml            # 192 stratified US & India .NS equities + cik_aliases
│   └── xbrl_mappings.yaml       # Versioned us-gaap priority lists & yfinance .NS row maps
├── docs/
│   └── ARCHITECTURE.md          # Authoritative two-layer design & accounting specification
├── sql/
│   ├── ddl/01_create_schemas_and_tables.sql
│   └── marts/                   # 01_v_ttm_financials .. 04_v_cross_border_valuation (+ mart_*)
├── src/
│   ├── config.py                # YAML validation, runtime settings & dimension builders
│   ├── edgar.py                 # SEC EDGAR client, CIK stitching & 6M/9M YTD de-cumulation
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
│   └── verify_pipeline.py       # 6-pillar automated invariant verification suite
├── main.py                      # 4-Tab Streamlit + Plotly Research Workbench
├── Dockerfile                   # Dual-use lean python:3.14-slim Cloud Run container
└── requirements.txt             # Lean production dependency manifest
```
