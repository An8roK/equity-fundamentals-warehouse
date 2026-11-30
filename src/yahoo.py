"""Yahoo Finance (yfinance) ingestion for daily prices and India .NS statements.

Handles batched 5-year daily OHLCV downloads, chunked .NS financial statement
retrieval with retry/backoff, positive canonical CapEx normalization, and
controlled US fallback when SEC EDGAR history has < 3 fiscal years.
"""

from __future__ import annotations

import logging
import time
from datetime import datetime, timezone
from typing import Any

import numpy as np
import pandas as pd
import yfinance as yf

from src.config import CANONICAL_FINANCIAL_COLUMNS, EquityConfig

logger = logging.getLogger(__name__)

MARKET_DAILY_COLUMNS = [
    "security_id",
    "ticker",
    "market",
    "currency",
    "trade_date",
    "close_price",
    "adj_close",
    "volume",
    "shares_outstanding",
    "market_cap_local",
    "ingested_at",
]

# Primitives intentionally suppressed for FINANCIAL_INSTITUTIONS
BANK_SUPPRESSED_PRIMITIVES = {
    "cogs",
    "inventory",
    "current_assets",
    "current_liabilities",
    "capex",
}


def _safe_float(val: Any) -> float | None:
    if val is None or pd.isna(val):
        return None
    try:
        f = float(val)
        return f if np.isfinite(f) else None
    except (TypeError, ValueError):
        return None


def _extract_row_value(
    df: pd.DataFrame | None,
    col: Any,
    candidate_rows: list[str],
) -> float | None:
    if df is None or df.empty or col not in df.columns:
        return None
    for row_name in candidate_rows:
        if row_name in df.index:
            val = _safe_float(df.loc[row_name, col])
            if val is not None:
                return val
    return None


def _infer_quarter_label(period_date: pd.Timestamp, fye_month: int) -> str:
    """Map a quarterly period_end_date to Q1..Q4 given the company's FYE month."""
    # Offset in months after fiscal year-end (1..12)
    months_after_fye = ((period_date.month - fye_month - 1) % 12) + 1
    if months_after_fye <= 3:
        return "Q1"
    if months_after_fye <= 6:
        return "Q2"
    if months_after_fye <= 9:
        return "Q3"
    return "Q4"


def _infer_fiscal_year(period_date: pd.Timestamp, fye_month: int) -> int:
    """Determine fiscal year label for a period_end_date (convention: FY ends in that year)."""
    if fye_month >= 6:
        return period_date.year if period_date.month <= fye_month else period_date.year + 1
    # For Jan-May FYE (e.g., India March FYE): Apr-Dec belong to next year's FY
    return period_date.year if period_date.month <= fye_month else period_date.year + 1


def fetch_statements_for_equity(
    equity: EquityConfig,
    xbrl_mappings: dict[str, Any],
    source_system: str = "yfinance",
    source_priority: int = 2,
    retries: int = 2,
) -> tuple[pd.DataFrame, str | None]:
    """Fetch annual and quarterly statements for a single equity via yfinance.

    Returns:
        (canonical_df, company_name)
    """
    row_map = xbrl_mappings["yfinance_row_mappings"]
    last_exc: Exception | None = None

    for attempt in range(retries + 1):
        try:
            tk = yf.Ticker(equity.ticker)
            ann_is = tk.income_stmt
            ann_bs = tk.balance_sheet
            ann_cf = tk.cashflow
            q_is = tk.quarterly_income_stmt
            q_bs = tk.quarterly_balance_sheet
            q_cf = tk.quarterly_cashflow

            company_name = None
            try:
                fi = tk.fast_info
                _ = fi.get("currency")
            except Exception:  # noqa: BLE001
                pass
            break
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            time.sleep(1.0 * (attempt + 1))
    else:
        raise RuntimeError(f"yfinance fetch failed for {equity.ticker}: {last_exc}")

    # Infer FYE month (default March for India, December for US)
    fye_month = 3 if equity.market == "IN" else 12
    for df_candidate in (ann_is, ann_bs, ann_cf):
        if df_candidate is not None and not df_candidate.empty:
            dates = pd.to_datetime(df_candidate.columns, errors="coerce").dropna()
            if not dates.empty:
                fye_month = int(pd.Series(dates.month).mode().iloc[0])
                break

    now = datetime.now(timezone.utc)
    records: list[dict[str, Any]] = []

    def _build_period_rows(
        is_df: pd.DataFrame | None,
        bs_df: pd.DataFrame | None,
        cf_df: pd.DataFrame | None,
        is_annual: bool,
    ) -> None:
        all_cols: set[pd.Timestamp] = set()
        for df in (is_df, bs_df, cf_df):
            if df is not None and not df.empty:
                for c in df.columns:
                    ts = pd.to_datetime(c, errors="coerce")
                    if pd.notna(ts):
                        all_cols.add(ts)

        stmt_lookup = {"income": is_df, "balance": bs_df, "cashflow": cf_df}
        for ts in sorted(all_cols):
            # Find matching column object in each statement
            col_lookup: dict[str, Any] = {}
            for name, df in stmt_lookup.items():
                if df is not None and not df.empty:
                    matches = [c for c in df.columns if pd.to_datetime(c, errors="coerce") == ts]
                    col_lookup[name] = matches[0] if matches else None
                else:
                    col_lookup[name] = None

            p_type = "FY" if is_annual else _infer_quarter_label(ts, fye_month)
            rec: dict[str, Any] = {
                "security_id": equity.security_id,
                "ticker": equity.ticker,
                "market": equity.market,
                "currency": equity.currency,
                "period_end_date": ts.date(),
                "period_type": p_type,
                "fiscal_year": _infer_fiscal_year(ts, fye_month),
                "filing_date": ts.date(),
                "source_system": source_system,
                "source_priority": source_priority,
                "is_decumulated": False,
                "ingested_at": now,
            }

            has_any_metric = False
            for prim, spec in row_map.items():
                if (
                    equity.analysis_template == "FINANCIAL_INSTITUTIONS"
                    and prim in BANK_SUPPRESSED_PRIMITIVES
                ):
                    rec[prim] = None
                    continue

                stmt_name = spec["statement"]
                val = _extract_row_value(
                    stmt_lookup[stmt_name], col_lookup[stmt_name], spec["rows"]
                )
                if val is None and "fallback_statement" in spec:
                    fb_stmt = spec["fallback_statement"]
                    val = _extract_row_value(
                        stmt_lookup[fb_stmt], col_lookup[fb_stmt], spec["fallback_rows"]
                    )
                if val is not None and spec.get("abs_outflow"):
                    # Canonical rule: capex is strictly positive outflow (>= 0)
                    val = abs(val)
                rec[prim] = val
                if val is not None:
                    has_any_metric = True

            if rec.get("total_equity_total") is None and rec.get("total_equity_parent") is not None:
                rec["total_equity_total"] = rec["total_equity_parent"]

            if has_any_metric:
                records.append(rec)

    _build_period_rows(ann_is, ann_bs, ann_cf, is_annual=True)
    _build_period_rows(q_is, q_bs, q_cf, is_annual=False)

    if not records:
        return pd.DataFrame(columns=CANONICAL_FINANCIAL_COLUMNS), company_name

    out = pd.DataFrame(records)
    for col in CANONICAL_FINANCIAL_COLUMNS:
        if col not in out.columns:
            out[col] = None
    return out[CANONICAL_FINANCIAL_COLUMNS], company_name


def fetch_india_fundamentals(
    equities: list[EquityConfig],
    xbrl_mappings: dict[str, Any],
    chunk_size: int = 10,
    pause_between_chunks_sec: float = 0.5,
) -> tuple[pd.DataFrame, list[str]]:
    """Fetch India .NS statements in throttled chunks, isolating per-ticker failures."""
    frames: list[pd.DataFrame] = []
    failed: list[str] = []

    for i in range(0, len(equities), chunk_size):
        chunk = equities[i : i + chunk_size]
        for eq in chunk:
            try:
                df, _ = fetch_statements_for_equity(
                    eq,
                    xbrl_mappings,
                    source_system="yfinance",
                    source_priority=2,
                )
                if df.empty:
                    logger.warning("No statement rows returned for %s", eq.ticker)
                    failed.append(eq.ticker)
                else:
                    frames.append(df)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Failed fetching .NS statements for %s: %s", eq.ticker, exc)
                failed.append(eq.ticker)
        if i + chunk_size < len(equities):
            time.sleep(pause_between_chunks_sec)

    if not frames:
        return pd.DataFrame(columns=CANONICAL_FINANCIAL_COLUMNS), failed
    return pd.concat(frames, ignore_index=True), failed


def fetch_daily_prices(
    equities: list[EquityConfig],
    period: str = "5y",
    chunk_size: int = 25,
) -> tuple[pd.DataFrame, dict[str, float], list[str]]:
    """Batched 5-year daily OHLCV + fast_info shares download across US & India equities.

    Never reads yfinance.info['beta'].
    """
    now = datetime.now(timezone.utc)
    frames: list[pd.DataFrame] = []
    shares_map: dict[str, float] = {}
    failed: list[str] = []

    # Pull lightweight shares count via fast_info (avoids slow/rate-limited .info endpoint)
    for eq in equities:
        try:
            fi = yf.Ticker(eq.ticker).fast_info
            sh = _safe_float(fi.get("shares"))
            if sh is not None and sh > 0:
                shares_map[eq.ticker] = sh
        except Exception:  # noqa: BLE001
            pass

    for i in range(0, len(equities), chunk_size):
        chunk = equities[i : i + chunk_size]
        tickers = [e.ticker for e in chunk]
        try:
            raw = yf.download(
                tickers=tickers,
                period=period,
                interval="1d",
                auto_adjust=False,
                group_by="ticker",
                progress=False,
                threads=True,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("Price batch download failed for chunk %s: %s", tickers[:3], exc)
            failed.extend(tickers)
            continue

        if raw is None or raw.empty:
            failed.extend(tickers)
            continue

        multi = isinstance(raw.columns, pd.MultiIndex)
        for eq in chunk:
            try:
                if multi:
                    if eq.ticker not in raw.columns.get_level_values(0):
                        failed.append(eq.ticker)
                        continue
                    sub = raw[eq.ticker].copy()
                else:
                    sub = raw.copy()

                sub = sub.dropna(subset=["Close"])
                if sub.empty:
                    failed.append(eq.ticker)
                    continue

                sh = shares_map.get(eq.ticker)
                close_s = pd.to_numeric(sub["Close"], errors="coerce")
                adj_s = (
                    pd.to_numeric(sub["Adj Close"], errors="coerce")
                    if "Adj Close" in sub.columns
                    else close_s
                )
                vol_s = (
                    pd.to_numeric(sub["Volume"], errors="coerce")
                    if "Volume" in sub.columns
                    else np.nan
                )
                df_eq = pd.DataFrame(
                    {
                        "security_id": eq.security_id,
                        "ticker": eq.ticker,
                        "market": eq.market,
                        "currency": eq.currency,
                        "trade_date": pd.to_datetime(sub.index).date,
                        "close_price": close_s.to_numpy(dtype=float),
                        "adj_close": adj_s.to_numpy(dtype=float),
                        "volume": vol_s.to_numpy(dtype=float),
                        "shares_outstanding": sh,
                        "market_cap_local": (
                            close_s.to_numpy(dtype=float) * sh if sh is not None else np.nan
                        ),
                        "ingested_at": now,
                    }
                )
                frames.append(df_eq[MARKET_DAILY_COLUMNS])
            except Exception as exc:  # noqa: BLE001
                logger.warning("Price parsing failed for %s: %s", eq.ticker, exc)
                failed.append(eq.ticker)

    if not frames:
        return pd.DataFrame(columns=MARKET_DAILY_COLUMNS), shares_map, failed
    return pd.concat(frames, ignore_index=True), shares_map, failed
