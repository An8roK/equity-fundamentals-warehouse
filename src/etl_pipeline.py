"""Cloud Run Job / CLI ETL orchestrator for the Equity Fundamentals Warehouse.

Usage:
    python -m src.etl_pipeline --smoke               # 12 smoke: true tickers + macro
    python -m src.etl_pipeline --skip-fundamentals   # Fast daily prices, beta & macro refresh
    python -m src.etl_pipeline                       # Full ~192-company universe refresh
"""

from __future__ import annotations

import argparse
import logging
import time
import uuid
from datetime import datetime, timezone

import pandas as pd

from src.backfill import load_manual_backfill
from src.bq_client import WarehouseBQClient
from src.config import (
    CANONICAL_FINANCIAL_COLUMNS,
    RuntimeSettings,
    build_dim_sector_map_df,
    build_dim_security_df,
    load_universe,
    load_xbrl_mappings,
)
from src.dq import DQ_AUDIT_COLUMNS, run_financials_dq, run_freshness_dq
from src.edgar import EdgarClient, extract_edgar_fundamentals
from src.etf_pipeline import run_etf_pipeline
from src.macro import compute_empirical_betas, fetch_macro_benchmarks
from src.yahoo import fetch_daily_prices, fetch_india_fundamentals

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
)
logger = logging.getLogger("etl_pipeline")


def run_pipeline(smoke: bool = False, skip_fundamentals: bool = False) -> dict:
    """Execute end-to-end ETL: DDL -> Ingest -> DQ Gate -> MERGE -> Layer 2 Marts -> Run Log."""
    t0 = time.monotonic()
    run_id = f"run_{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}_{uuid.uuid4().hex[:6]}"
    started_at = datetime.now(timezone.utc)
    mode = "smoke" if smoke else ("skip_fundamentals" if skip_fundamentals else "full")

    settings = RuntimeSettings()
    equities = load_universe(smoke_only=smoke)
    xbrl_mappings = load_xbrl_mappings()
    bq = WarehouseBQClient(settings)

    us_equities = [e for e in equities if e.market == "US"]
    in_equities = [e for e in equities if e.market == "IN"]
    logger.info(
        "Starting ETL %s (mode=%s, project=%s, total=%d [US=%d, IN=%d])",
        run_id,
        mode,
        settings.gcp_project_id,
        len(equities),
        len(us_equities),
        len(in_equities),
    )

    failed_tickers: list[str] = []
    resolved_ciks: dict[str, str] = {}
    resolved_names: dict[str, str] = {}
    us_ok = 0
    in_ok = 0
    rows_fin = 0
    rows_mkt = 0
    rows_macro = 0
    error_messages: list[str] = []

    try:
        # 1. Ensure BigQuery datasets and tables exist
        bq.ensure_schema()

        # 2. Macro & Benchmark Feeds (FX, Indices, FRED yields)
        macro_df = fetch_macro_benchmarks(period="5y")
        rows_macro = bq.merge_macro_benchmarks(macro_df)
        logger.info("Merged %d macro benchmark rows", rows_macro)

        # 3. Daily Market Prices & Empirical 2Y Weekly Blume Beta
        market_df, _, price_failed = fetch_daily_prices(equities, period="5y")
        if price_failed:
            logger.warning("Price fetch failed for %d tickers: %s", len(price_failed), price_failed)
            failed_tickers.extend(f"PRICE:{t}" for t in price_failed)
        rows_mkt = bq.merge_market_daily(market_df)
        logger.info("Merged %d daily market price rows", rows_mkt)

        beta_df = compute_empirical_betas(market_df, macro_df)
        rows_beta = bq.merge_market_beta(beta_df)
        logger.info("Merged %d empirical Blume Beta rows", rows_beta)

        # 4. Fundamentals (SEC EDGAR US + India .NS yfinance + priority-1 manual backfill)
        fin_frames: list[pd.DataFrame] = []
        if not skip_fundamentals:
            edgar_client = EdgarClient(settings)
            for eq in us_equities:
                try:
                    df_us, primary_cik, co_name = extract_edgar_fundamentals(
                        eq, edgar_client, xbrl_mappings
                    )
                    if primary_cik:
                        resolved_ciks[eq.ticker] = primary_cik
                    if co_name:
                        resolved_names[eq.ticker] = co_name
                    if df_us.empty:
                        failed_tickers.append(eq.ticker)
                    else:
                        fin_frames.append(df_us)
                        us_ok += 1
                except Exception as exc:  # noqa: BLE001
                    logger.warning("EDGAR fetch failed for %s: %s", eq.ticker, exc)
                    failed_tickers.append(eq.ticker)
                    error_messages.append(f"{eq.ticker}: {exc}")

            in_df, in_failed = fetch_india_fundamentals(in_equities, xbrl_mappings)
            if not in_df.empty:
                fin_frames.append(in_df)
            in_ok = len(in_equities) - len(in_failed)
            failed_tickers.extend(in_failed)

            backfill_df = load_manual_backfill(settings.backfill_dir, equities)
            if not backfill_df.empty:
                fin_frames.append(backfill_df)
                logger.info("Included %d manual backfill rows (priority=1)", len(backfill_df))

        # 5. Upsert Dimensions (dim_security & dim_sector_map)
        dim_sec_df = build_dim_security_df(
            equities, resolved_ciks=resolved_ciks, resolved_names=resolved_names
        )
        dim_map_df = build_dim_sector_map_df()
        bq.upsert_dimensions(dim_sec_df, dim_map_df)

        # 6. Automated DQ Gates -> MERGE clean financials -> Persist DQ Audit
        dq_frames: list[pd.DataFrame] = []
        if fin_frames:
            staged_fin = pd.concat(fin_frames, ignore_index=True)[CANONICAL_FINANCIAL_COLUMNS]
            clean_fin, fin_dq = run_financials_dq(staged_fin, run_id=run_id)
            quarantined = len(staged_fin) - len(clean_fin)
            if quarantined:
                logger.warning("DQ gate quarantined %d fundamental rows", quarantined)
            rows_fin = bq.merge_financials(clean_fin)
            logger.info("Merged %d DQ-clean fundamental rows", rows_fin)
            if not fin_dq.empty:
                dq_frames.append(fin_dq)

        fresh_dq = run_freshness_dq(market_df, macro_df, run_id=run_id)
        if not fresh_dq.empty:
            dq_frames.append(fresh_dq)

        if dq_frames:
            all_dq = pd.concat(dq_frames, ignore_index=True)[DQ_AUDIT_COLUMNS]
            bq.append_dq_audit(all_dq)
            logger.info("Recorded %d DQ audit checks to equity_raw.dq_audit_results", len(all_dq))

        # 7. Refresh Layer 2 Semantic Views & Materialize mart_* Tables
        bq.refresh_marts()

        # 8. Non-blocking Global Macro ETF Gold lane refresh (signals_market)
        try:
            etf_res = run_etf_pipeline(dry_run=False, settings=settings)
            logger.info(
                "Refreshed signals_market ETFs: %d universe rows, %d price rows merged",
                etf_res.get("universe_rows", 0),
                etf_res.get("prices_merged_rows", 0),
            )
        except Exception as etf_exc:  # noqa: BLE001
            logger.warning(
                "Non-blocking signals_market ETF pipeline failed (single-stock ETL unaffected): %s",
                etf_exc,
            )

        status = "PARTIAL_SUCCESS" if failed_tickers else "SUCCESS"
    except Exception as exc:  # noqa: BLE001
        status = "FAILED"
        error_messages.append(str(exc))
        logger.exception("ETL pipeline failed catastrophically: %s", exc)
        raise
    finally:
        duration = round(time.monotonic() - t0, 2)
        run_record = {
            "run_id": run_id,
            "started_at": started_at,
            "finished_at": datetime.now(timezone.utc),
            "mode": mode,
            "status": status,
            "us_tickers_ok": us_ok,
            "in_tickers_ok": in_ok,
            "failed_tickers": sorted(set(failed_tickers)),
            "rows_merged_financials": rows_fin,
            "rows_merged_market": rows_mkt,
            "rows_merged_macro": rows_macro,
            "duration_sec": duration,
            "error_summary": "; ".join(error_messages[:10]) if error_messages else None,
        }
        try:
            bq.log_etl_run(run_record)
        except Exception as log_exc:  # noqa: BLE001
            logger.warning("Unable to write etl_run_log: %s", log_exc)

    logger.info("Completed ETL %s [%s] in %.2fs", run_id, status, duration)
    return run_record


def main() -> None:
    parser = argparse.ArgumentParser(description="Equity Fundamentals Warehouse ETL Pipeline")
    parser.add_argument(
        "--smoke",
        action="store_true",
        help="Run only the 12 smoke: true equities + macro benchmarks.",
    )
    parser.add_argument(
        "--skip-fundamentals",
        action="store_true",
        help="Skip financial statements; refresh only daily prices, Blume Beta & macro.",
    )
    args = parser.parse_args()
    run_pipeline(smoke=args.smoke, skip_fundamentals=args.skip_fundamentals)


if __name__ == "__main__":
    main()
