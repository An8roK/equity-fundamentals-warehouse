"""Isolated Global Macro ETF comparison & market-data pipeline (`signals_market`).

Publishes two standalone Gold tables in BigQuery (`an8rok-labs.signals_market`, US):
  1. `v1_etf_prices_daily`  — 10Y daily OHLCV + adj_close + daily_return (clustered by ticker, trade_date)
  2. `v1_etf_universe`      — 28-ETF cross-asset comparison snapshot (Blume Beta, 10Y Rate Beta,
                              returns, vol, Sharpe, drawdowns, fund-level fundamentals & DQ flags)

Invocable standalone:
    python -m src.etf_pipeline [--dry-run]

Also invoked as a non-blocking final step in `src/etl_pipeline.py` so the weekly
Cloud Run Job automatically refreshes `signals_market` without touching any
single-stock schemas (`equity_raw`, `equity_core`, `equity_marts`, `signals_equity`).
"""

from __future__ import annotations

import argparse
import logging
import math
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import yaml
import yfinance as yf
from google.cloud import bigquery

from src.config import CONFIG_DIR, RuntimeSettings
from src.valuation import compute_blume_beta

logger = logging.getLogger(__name__)

SIGNALS_MARKET_DATASET = "signals_market"
ETF_PRICES_TABLE = "v1_etf_prices_daily"
ETF_UNIVERSE_TABLE = "v1_etf_universe"
CONTRACT_VERSION = "v1"

# Minimum fraction of configured ETFs that must return valid price frames before
# writing to BigQuery (guards against transient Yahoo outages wiping valid data).
MIN_VALID_UNIVERSE_RATIO = 0.80

ETF_PRICES_COLUMNS = [
    "trade_date",
    "ticker",
    "open",
    "high",
    "low",
    "close",
    "adj_close",
    "volume",
    "daily_return",
    "ingested_at",
]

ETF_UNIVERSE_COLUMNS = [
    "as_of_date",
    "ticker",
    "name",
    "asset_class",
    "sub_class",
    "region_code",
    "benchmark_symbol",
    "sleeve",
    "latest_close",
    "latest_adj_close",
    "obs_days",
    "beta_raw",
    "beta_blume",
    "beta_r_squared",
    "rate_beta_10y",
    "vol_252d",
    "return_1m",
    "return_3m",
    "return_1y",
    "return_3y_cagr",
    "sharpe_1y",
    "max_drawdown_1y",
    "max_drawdown_3y",
    "expense_ratio",
    "aum_usd",
    "dividend_yield",
    "holdings_turnover",
    "pe_ratio",
    "pb_ratio",
    "top_sector",
    "top_sector_weight",
    "equity_weight",
    "bond_weight",
    "ig_bond_pct",
    "dq_passed",
    "contract_version",
    "ingested_at",
]

SECTOR_DISPLAY_NAMES = {
    "basic_materials": "Basic Materials",
    "communication_services": "Communication Services",
    "consumer_cyclical": "Consumer Cyclical",
    "consumer_defensive": "Consumer Defensive",
    "energy": "Energy",
    "financial_services": "Financial Services",
    "healthcare": "Healthcare",
    "industrials": "Industrials",
    "realestate": "Real Estate",
    "technology": "Technology",
    "utilities": "Utilities",
}

IG_BOND_RATING_KEYS = ("aaa", "aa", "a", "bbb")
ALL_BOND_RATING_KEYS = ("aaa", "aa", "a", "bbb", "bb", "b", "below_b")


@dataclass(frozen=True)
class EtfConfig:
    """Validated ETF definition from config/etf_universe.yaml."""

    ticker: str
    name: str
    asset_class: str
    sub_class: str
    region_code: str
    benchmark_symbol: str
    sleeve: str
    fallback_expense_ratio: float


def load_etf_universe(config_dir: Path = CONFIG_DIR) -> list[EtfConfig]:
    """Load and validate config/etf_universe.yaml."""
    path = config_dir / "etf_universe.yaml"
    with path.open("r", encoding="utf-8") as fh:
        raw = yaml.safe_load(fh)

    entries = raw.get("etfs", []) if isinstance(raw, dict) else []
    if not entries:
        raise ValueError("config/etf_universe.yaml must contain a non-empty 'etfs' list.")

    etfs: list[EtfConfig] = []
    seen: set[str] = set()
    for entry in entries:
        ticker = str(entry["ticker"]).strip().upper()
        if ticker in seen:
            raise ValueError(f"Duplicate ETF ticker in etf_universe.yaml: {ticker}")
        seen.add(ticker)

        fallback_er = float(entry["fallback_expense_ratio"])
        if not (0.0 <= fallback_er <= 1.0):
            raise ValueError(
                f"fallback_expense_ratio for {ticker} must be decimal in [0, 1], got {fallback_er}"
            )

        etfs.append(
            EtfConfig(
                ticker=ticker,
                name=str(entry["name"]).strip(),
                asset_class=str(entry["asset_class"]).strip(),
                sub_class=str(entry["sub_class"]).strip(),
                region_code=str(entry["region_code"]).strip(),
                benchmark_symbol=str(entry["benchmark_symbol"]).strip(),
                sleeve=str(entry["sleeve"]).strip(),
                fallback_expense_ratio=fallback_er,
            )
        )
    return etfs


def _safe_float(val: Any) -> float | None:
    if val is None:
        return None
    try:
        if pd.isna(val):
            return None
        f = float(val)
        return f if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


def _clamp_unit(val: float | None) -> float | None:
    if val is None:
        return None
    return float(min(max(val, 0.0), 1.0))


# ---------------------------------------------------------------------------
# 1. Price Ingestion (10Y daily OHLCV, auto_adjust=False)
# ---------------------------------------------------------------------------
def _parse_single_ohlcv_frame(sub: pd.DataFrame, ticker: str, ingested_at: datetime) -> pd.DataFrame:
    """Normalize a single-ticker Yahoo OHLCV frame into ETF_PRICES_COLUMNS."""
    if sub is None or sub.empty or "Close" not in sub.columns:
        return pd.DataFrame(columns=ETF_PRICES_COLUMNS)

    df = sub.copy()
    idx = pd.to_datetime(df.index, errors="coerce")
    if getattr(idx, "tz", None) is not None:
        idx = idx.tz_localize(None)
    df = df.loc[idx.notna()].copy()
    df["trade_date"] = idx[idx.notna()].date

    open_s = pd.to_numeric(df["Open"], errors="coerce") if "Open" in df.columns else np.nan
    high_s = pd.to_numeric(df["High"], errors="coerce") if "High" in df.columns else np.nan
    low_s = pd.to_numeric(df["Low"], errors="coerce") if "Low" in df.columns else np.nan
    close_s = pd.to_numeric(df["Close"], errors="coerce")
    adj_s = (
        pd.to_numeric(df["Adj Close"], errors="coerce")
        if "Adj Close" in df.columns
        else close_s
    )
    vol_s = pd.to_numeric(df["Volume"], errors="coerce") if "Volume" in df.columns else np.nan

    out = pd.DataFrame(
        {
            "trade_date": df["trade_date"].to_numpy(),
            "ticker": ticker,
            "open": np.asarray(open_s, dtype=float),
            "high": np.asarray(high_s, dtype=float),
            "low": np.asarray(low_s, dtype=float),
            "close": np.asarray(close_s, dtype=float),
            "adj_close": np.asarray(adj_s, dtype=float),
            "volume": np.asarray(vol_s, dtype=float),
        }
    )
    out = out.dropna(subset=["close", "adj_close"])
    out = out[(out["close"] > 0) & (out["adj_close"] > 0)]
    if out.empty:
        return pd.DataFrame(columns=ETF_PRICES_COLUMNS)

    out = out.sort_values("trade_date").drop_duplicates(subset=["trade_date"], keep="last")
    ret = out["adj_close"].pct_change()
    ret = ret.where(np.isfinite(ret), np.nan)
    out["daily_return"] = ret.to_numpy(dtype=float)
    out["ingested_at"] = ingested_at
    return out[ETF_PRICES_COLUMNS].reset_index(drop=True)


def fetch_etf_prices_daily(
    etfs: list[EtfConfig],
    period: str = "10y",
) -> tuple[pd.DataFrame, list[str]]:
    """Download 10Y daily OHLCV for all configured ETFs with auto_adjust=False.

    Includes per-ticker fallback retries if any symbol drops out of the batched
    Yahoo download, and isolates corrupt/empty frames.
    """
    now = datetime.now(timezone.utc)
    tickers = [e.ticker for e in etfs]
    frames: dict[str, pd.DataFrame] = {}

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
        logger.warning("Batched ETF price download failed: %s", exc)
        raw = None

    if raw is not None and not raw.empty:
        multi = isinstance(raw.columns, pd.MultiIndex)
        lvl0 = set(raw.columns.get_level_values(0)) if multi else set()
        for ticker in tickers:
            try:
                if multi:
                    if ticker not in lvl0:
                        continue
                    sub = raw[ticker]
                else:
                    sub = raw
                parsed = _parse_single_ohlcv_frame(sub, ticker, now)
                if not parsed.empty:
                    frames[ticker] = parsed
            except Exception as exc:  # noqa: BLE001
                logger.warning("Failed parsing batched prices for %s: %s", ticker, exc)

    # Single-ticker fallback retry for any symbol missed in the batch
    missing = [t for t in tickers if t not in frames]
    for ticker in missing:
        for attempt in range(2):
            try:
                sub = yf.Ticker(ticker).history(period=period, interval="1d", auto_adjust=False)
                parsed = _parse_single_ohlcv_frame(sub, ticker, now)
                if not parsed.empty:
                    frames[ticker] = parsed
                    break
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "Retry %d failed fetching prices for %s: %s", attempt + 1, ticker, exc
                )
            time.sleep(0.5 * (attempt + 1))

    failed = [t for t in tickers if t not in frames]
    if not frames:
        return pd.DataFrame(columns=ETF_PRICES_COLUMNS), failed

    combined = pd.concat([frames[t] for t in tickers if t in frames], ignore_index=True)
    return combined[ETF_PRICES_COLUMNS], failed


# ---------------------------------------------------------------------------
# 2. Macro Benchmarks (^GSPC, DGS10) & Quantitative Comparison Metrics
# ---------------------------------------------------------------------------
def fetch_macro_benchmarks_from_bq(
    client: bigquery.Client,
    project_id: str,
    location: str,
) -> pd.DataFrame:
    """Read ^GSPC and DGS10 series from existing equity_core.fact_macro_benchmarks."""
    sql = f"""
    SELECT series_id, obs_date, value
    FROM `{project_id}.equity_core.fact_macro_benchmarks`
    WHERE series_id IN ('^GSPC', 'DGS10')
    ORDER BY series_id, obs_date
    """
    job_config = bigquery.QueryJobConfig(labels={"datacloud": "antigravity"})
    return client.query(sql, job_config=job_config, location=location).to_dataframe(
        create_bqstorage_client=False
    )


def _series_from_macro_df(macro_df: pd.DataFrame, series_id: str) -> pd.Series:
    if macro_df.empty:
        return pd.Series(dtype=float)
    sub = macro_df[macro_df["series_id"] == series_id].copy()
    if sub.empty:
        return pd.Series(dtype=float)
    sub["obs_date"] = pd.to_datetime(sub["obs_date"])
    return (
        sub.sort_values("obs_date")
        .drop_duplicates(subset=["obs_date"], keep="last")
        .set_index("obs_date")["value"]
        .astype(float)
        .dropna()
    )


def compute_rate_beta_10y(
    etf_adj_close: pd.Series,
    dgs10_pct_series: pd.Series,
    lookback_days: int = 735,
    min_obs: int = 52,
) -> float | None:
    """Compute empirical weekly return sensitivity to 10Y Treasury yield changes (DGS10).

    DGS10 is converted from percentage points to decimal yields before differencing,
    so rate_beta_10y = Cov(r_weekly, dY_10y) / Var(dY_10y) acts as an empirical
    negative modified duration proxy (e.g., ~ -7.5 for IEF, ~ -15 for TLT, ~ 0 for SHV).
    """
    if etf_adj_close.empty or dgs10_pct_series.empty:
        return None

    etf_w = etf_adj_close.resample("W-FRI").last().dropna().pct_change().dropna()
    dgs_dec = dgs10_pct_series / 100.0
    dgs_w = dgs_dec.resample("W-FRI").last().dropna().diff().dropna()

    aligned = pd.concat([etf_w.rename("etf"), dgs_w.rename("dy")], axis=1, sort=True).dropna()
    if aligned.empty:
        return None

    max_dt = aligned.index.max()
    aligned = aligned.loc[aligned.index >= max_dt - timedelta(days=lookback_days)]
    if len(aligned) < min_obs:
        return None

    r = aligned["etf"].to_numpy(dtype=float)
    dy = aligned["dy"].to_numpy(dtype=float)
    mask = np.isfinite(r) & np.isfinite(dy)
    r, dy = r[mask], dy[mask]
    if len(r) < min_obs:
        return None

    var_dy = float(np.var(dy, ddof=1))
    if var_dy <= 1e-14:
        return None

    cov = float(np.cov(r, dy, ddof=1)[0, 1])
    beta = cov / var_dy
    return float(beta) if math.isfinite(beta) else None


def _compute_trailing_return(
    adj_close: pd.Series,
    trading_days: int,
    annualize_years: float | None = None,
) -> float | None:
    if len(adj_close) <= trading_days:
        return None
    p_end = _safe_float(adj_close.iloc[-1])
    p_start = _safe_float(adj_close.iloc[-(trading_days + 1)])
    if p_end is None or p_start is None or p_start <= 0 or p_end <= 0:
        return None
    ratio = p_end / p_start
    val = (ratio ** (1.0 / annualize_years) - 1.0) if annualize_years else (ratio - 1.0)
    return float(val) if math.isfinite(val) else None


def _compute_max_drawdown(adj_close: pd.Series, trading_days: int) -> float | None:
    if len(adj_close) < trading_days:
        return None
    window = adj_close.tail(trading_days)
    dd = (window / window.cummax()) - 1.0
    val = _safe_float(dd.min())
    return float(min(val, 0.0)) if val is not None else None


def compute_etf_quant_metrics(
    prices_df: pd.DataFrame,
    macro_df: pd.DataFrame,
    lookback_days: int = 735,
    min_weeks: int = 52,
) -> dict[str, dict[str, Any]]:
    """Compute per-ETF quantitative risk, return, Blume Beta, and 10Y rate beta metrics."""
    gspc_s = _series_from_macro_df(macro_df, "^GSPC")
    dgs10_s = _series_from_macro_df(macro_df, "DGS10")

    gspc_weekly_ret = (
        gspc_s.resample("W-FRI").last().dropna().pct_change().dropna()
        if not gspc_s.empty
        else pd.Series(dtype=float)
    )

    metrics_by_ticker: dict[str, dict[str, Any]] = {}
    for ticker, grp in prices_df.groupby("ticker"):
        g = grp.copy()
        g["trade_date"] = pd.to_datetime(g["trade_date"])
        g = g.sort_values("trade_date").drop_duplicates(subset=["trade_date"], keep="last")
        adj = g.set_index("trade_date")["adj_close"].astype(float).dropna()
        if adj.empty:
            continue

        latest_row = g.iloc[-1]
        daily_ret = adj.pct_change().dropna()
        vol_252d = (
            _safe_float(daily_ret.tail(252).std(ddof=1) * math.sqrt(252.0))
            if len(daily_ret) >= 252
            else None
        )

        # 2Y weekly OLS + Blume Beta vs ^GSPC (mirrors src/macro.py)
        beta_raw = None
        beta_blume = None
        beta_r_sq = None
        if not gspc_weekly_ret.empty:
            etf_weekly_ret = adj.resample("W-FRI").last().dropna().pct_change().dropna()
            aligned = pd.concat(
                [etf_weekly_ret.rename("etf"), gspc_weekly_ret.rename("mkt")],
                axis=1,
                sort=True,
            ).dropna()
            if not aligned.empty:
                max_dt = aligned.index.max()
                aligned = aligned.loc[aligned.index >= max_dt - timedelta(days=lookback_days)]
                res = compute_blume_beta(aligned["etf"], aligned["mkt"], min_obs=min_weeks)
                if res is not None:
                    beta_raw = res.beta_raw
                    beta_blume = res.beta_blume
                    beta_r_sq = res.r_squared

        rate_beta = compute_rate_beta_10y(
            adj, dgs10_s, lookback_days=lookback_days, min_obs=min_weeks
        )

        metrics_by_ticker[str(ticker)] = {
            "as_of_date": latest_row["trade_date"].date(),
            "latest_close": _safe_float(latest_row["close"]),
            "latest_adj_close": _safe_float(latest_row["adj_close"]),
            "obs_days": int(len(adj)),
            "beta_raw": beta_raw,
            "beta_blume": beta_blume,
            "beta_r_squared": beta_r_sq,
            "rate_beta_10y": rate_beta,
            "vol_252d": vol_252d,
            "return_1m": _compute_trailing_return(adj, 21),
            "return_3m": _compute_trailing_return(adj, 63),
            "return_1y": _compute_trailing_return(adj, 252),
            "return_3y_cagr": _compute_trailing_return(adj, 756, annualize_years=3.0),
            "max_drawdown_1y": _compute_max_drawdown(adj, 252),
            "max_drawdown_3y": _compute_max_drawdown(adj, 756),
            "sharpe_1y": None,
        }

    # Risk-free proxy for Sharpe: prefer SHV trailing 1Y total return, fallback to latest DGS10
    rf_1y = None
    if "SHV" in metrics_by_ticker and metrics_by_ticker["SHV"]["return_1y"] is not None:
        rf_1y = float(metrics_by_ticker["SHV"]["return_1y"])
    elif not dgs10_s.empty:
        rf_1y = float(dgs10_s.iloc[-1]) / 100.0
    else:
        rf_1y = 0.04

    for m in metrics_by_ticker.values():
        ret_1y = m["return_1y"]
        vol = m["vol_252d"]
        if ret_1y is not None and vol is not None and vol > 1e-9:
            sharpe = (ret_1y - rf_1y) / vol
            m["sharpe_1y"] = float(sharpe) if math.isfinite(sharpe) else None

    return metrics_by_ticker


# ---------------------------------------------------------------------------
# 3. Fund-Level Fundamentals (Ticker.funds_data + Ticker.info)
# ---------------------------------------------------------------------------
def _extract_df_row_scalar(df: pd.DataFrame | None, row_label: str, ticker: str) -> float | None:
    if df is None or not isinstance(df, pd.DataFrame) or df.empty:
        return None
    if row_label not in df.index:
        return None
    if ticker in df.columns:
        return _safe_float(df.loc[row_label, ticker])
    # Fallback to first column (symbol column) if Yahoo uses an alternate header
    return _safe_float(df.loc[row_label].iloc[0])


def fetch_etf_fundamentals(etf: EtfConfig, retries: int = 2) -> dict[str, Any]:
    """Fetch fund-level fundamentals from yfinance funds_data + info with graceful NULL fallbacks."""
    info: dict[str, Any] = {}
    asset_classes: dict[str, Any] = {}
    sector_weightings: dict[str, Any] = {}
    bond_ratings: dict[str, Any] = {}
    equity_holdings: pd.DataFrame | None = None
    fund_operations: pd.DataFrame | None = None

    for attempt in range(retries + 1):
        try:
            tk = yf.Ticker(etf.ticker)
            try:
                info = tk.info or {}
            except Exception:  # noqa: BLE001
                info = {}

            fd = tk.funds_data
            for attr, target in (
                ("asset_classes", "asset_classes"),
                ("sector_weightings", "sector_weightings"),
                ("bond_ratings", "bond_ratings"),
                ("equity_holdings", "equity_holdings"),
                ("fund_operations", "fund_operations"),
            ):
                try:
                    val = getattr(fd, attr)
                    if target == "asset_classes" and isinstance(val, dict):
                        asset_classes = val
                    elif target == "sector_weightings" and isinstance(val, dict):
                        sector_weightings = val
                    elif target == "bond_ratings" and isinstance(val, dict):
                        bond_ratings = val
                    elif target == "equity_holdings" and isinstance(val, pd.DataFrame):
                        equity_holdings = val
                    elif target == "fund_operations" and isinstance(val, pd.DataFrame):
                        fund_operations = val
                except Exception:  # noqa: BLE001
                    pass
            break
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "Attempt %d failed fetching funds_data for %s: %s", attempt + 1, etf.ticker, exc
            )
            if attempt < retries:
                time.sleep(0.75 * (attempt + 1))

    # 1. Expense ratio (decimal in [0, 1])
    # Prefer fund_operations['Annual Report Expense Ratio'] (true decimal, e.g. 0.000945).
    # In yfinance 1.x, info['netExpenseRatio'] is reported in percentage points (e.g. 0.0945 -> 0.0945%).
    expense_ratio = _extract_df_row_scalar(
        fund_operations, "Annual Report Expense Ratio", etf.ticker
    )
    if expense_ratio is not None and not (0.0 < expense_ratio < 0.05):
        expense_ratio = None
    if expense_ratio is None:
        raw_ann = _safe_float(info.get("annualReportExpenseRatio"))
        if raw_ann is not None and raw_ann > 0:
            expense_ratio = raw_ann / 100.0 if raw_ann >= 0.05 else raw_ann
    if expense_ratio is None:
        raw_net = _safe_float(info.get("netExpenseRatio"))
        if raw_net is not None and raw_net > 0:
            candidate = raw_net / 100.0
            if 0.0 < candidate < 0.05:
                expense_ratio = candidate
    if expense_ratio is None or not (0.0 <= expense_ratio <= 1.0):
        expense_ratio = etf.fallback_expense_ratio

    # 2. AUM & Dividend Yield (decimal in [0, 1])
    aum_usd = _safe_float(info.get("totalAssets"))
    if aum_usd is not None and aum_usd <= 0:
        aum_usd = None

    dividend_yield = _safe_float(info.get("yield"))
    if dividend_yield is not None and not (0.0 <= dividend_yield <= 1.0):
        dividend_yield = None
    if dividend_yield is None:
        raw_trailing = _safe_float(info.get("trailingAnnualDividendYield"))
        if raw_trailing is not None and 0.0 <= raw_trailing <= 1.0:
            dividend_yield = raw_trailing
    if dividend_yield is None:
        raw_div_pct = _safe_float(info.get("dividendYield"))
        if raw_div_pct is not None and raw_div_pct >= 0.0:
            candidate = raw_div_pct / 100.0 if raw_div_pct > 0.25 else raw_div_pct
            if 0.0 <= candidate <= 1.0:
                dividend_yield = candidate

    # 3. Holdings turnover (decimal; note short-term bond funds may legitimately exceed 1.0)
    holdings_turnover = _extract_df_row_scalar(
        fund_operations, "Annual Holdings Turnover", etf.ticker
    )
    if holdings_turnover is not None and holdings_turnover < 0:
        holdings_turnover = None

    # 4. Asset-class weights in [0, 1]
    equity_weight = _clamp_unit(_safe_float(asset_classes.get("stockPosition")))
    bond_weight = _clamp_unit(_safe_float(asset_classes.get("bondPosition")))

    # Gate equity-only multiples & sector weights so fixed-income/commodity ETFs never show bogus equity P/E
    is_equity_like = (
        etf.asset_class == "Equity"
        or etf.sub_class == "US REITs"
        or (equity_weight is not None and equity_weight >= 0.50)
    )

    pe_ratio = None
    pb_ratio = None
    top_sector = None
    top_sector_weight = None

    if is_equity_like:
        # Yahoo funds_data.equity_holdings reports Price/Earnings as earnings yield (E/P in (0, 1))
        # and Price/Book as book-to-price (B/P in (0, 1)); invert when in (0, 1).
        # Also guard against bogus sub-1.0 trailingPE values on foreign ETFs (e.g. EWZ).
        raw_pe = _safe_float(info.get("trailingPE"))
        if raw_pe is not None and 1.0 <= raw_pe < 500.0:
            pe_ratio = raw_pe
        else:
            eh_pe = _extract_df_row_scalar(equity_holdings, "Price/Earnings", etf.ticker)
            if eh_pe is not None and eh_pe > 0:
                pe_ratio = (1.0 / eh_pe) if eh_pe < 1.0 else eh_pe
                if pe_ratio < 1.0 or pe_ratio >= 500.0:
                    pe_ratio = None

        eh_pb = _extract_df_row_scalar(equity_holdings, "Price/Book", etf.ticker)
        if eh_pb is not None and 0.0 < eh_pb < 1.0:
            pb_ratio = 1.0 / eh_pb
        elif eh_pb is not None and 1.0 <= eh_pb < 100.0:
            pb_ratio = eh_pb
        else:
            raw_pb = _safe_float(info.get("priceToBook"))
            if raw_pb is not None and 0.0 < raw_pb < 100.0:
                pb_ratio = raw_pb

        valid_sectors = {
            k: w
            for k, raw_w in sector_weightings.items()
            if (w := _safe_float(raw_w)) is not None and 0.0 < w <= 1.0
        }
        if valid_sectors:
            best_key = max(valid_sectors, key=valid_sectors.get)  # type: ignore[arg-type]
            top_sector = SECTOR_DISPLAY_NAMES.get(
                best_key, best_key.replace("_", " ").title()
            )
            top_sector_weight = _clamp_unit(valid_sectors[best_key])

    # 5. Investment-grade bond share (sum of AAA + AA + A + BBB, excluding overlapping us_government key)
    ig_bond_pct = None
    is_bond_like = etf.asset_class == "Fixed Income" or (
        bond_weight is not None and bond_weight >= 0.10
    )
    if is_bond_like and bond_ratings:
        present_ratings = [
            _safe_float(bond_ratings.get(k))
            for k in ALL_BOND_RATING_KEYS
            if k in bond_ratings
        ]
        total_rated = sum(v for v in present_ratings if v is not None and v >= 0.0)
        if total_rated > 0.0:
            ig_sum = sum(
                v
                for k in IG_BOND_RATING_KEYS
                if (v := _safe_float(bond_ratings.get(k))) is not None and v >= 0.0
            )
            ig_bond_pct = _clamp_unit(ig_sum)

    return {
        "expense_ratio": float(expense_ratio),
        "aum_usd": aum_usd,
        "dividend_yield": dividend_yield,
        "holdings_turnover": holdings_turnover,
        "pe_ratio": pe_ratio,
        "pb_ratio": pb_ratio,
        "top_sector": top_sector,
        "top_sector_weight": top_sector_weight,
        "equity_weight": equity_weight,
        "bond_weight": bond_weight,
        "ig_bond_pct": ig_bond_pct,
    }


def build_etf_universe_df(
    etfs: list[EtfConfig],
    metrics_by_ticker: dict[str, dict[str, Any]],
    fundamentals_by_ticker: dict[str, dict[str, Any]],
    ingested_at: datetime | None = None,
) -> pd.DataFrame:
    """Assemble the Gold `signals_market.v1_etf_universe` snapshot DataFrame."""
    now = ingested_at or datetime.now(timezone.utc)
    all_dates = [
        m["as_of_date"]
        for m in metrics_by_ticker.values()
        if m.get("as_of_date") is not None
    ]
    global_as_of: date | None = max(all_dates) if all_dates else None

    rows: list[dict[str, Any]] = []
    for etf in etfs:
        m = metrics_by_ticker.get(etf.ticker, {})
        f = fundamentals_by_ticker.get(etf.ticker, {})

        latest_adj = m.get("latest_adj_close")
        obs_days = int(m.get("obs_days", 0))
        expense_ratio = f.get("expense_ratio")
        dq_passed = bool(
            latest_adj is not None
            and math.isfinite(latest_adj)
            and latest_adj > 0
            and obs_days >= 252
            and expense_ratio is not None
            and 0.0 <= float(expense_ratio) <= 1.0
        )

        rows.append(
            {
                "as_of_date": global_as_of,
                "ticker": etf.ticker,
                "name": etf.name,
                "asset_class": etf.asset_class,
                "sub_class": etf.sub_class,
                "region_code": etf.region_code,
                "benchmark_symbol": etf.benchmark_symbol,
                "sleeve": etf.sleeve,
                "latest_close": m.get("latest_close"),
                "latest_adj_close": latest_adj,
                "obs_days": obs_days,
                "beta_raw": m.get("beta_raw"),
                "beta_blume": m.get("beta_blume"),
                "beta_r_squared": m.get("beta_r_squared"),
                "rate_beta_10y": m.get("rate_beta_10y"),
                "vol_252d": m.get("vol_252d"),
                "return_1m": m.get("return_1m"),
                "return_3m": m.get("return_3m"),
                "return_1y": m.get("return_1y"),
                "return_3y_cagr": m.get("return_3y_cagr"),
                "sharpe_1y": m.get("sharpe_1y"),
                "max_drawdown_1y": m.get("max_drawdown_1y"),
                "max_drawdown_3y": m.get("max_drawdown_3y"),
                "expense_ratio": expense_ratio,
                "aum_usd": f.get("aum_usd"),
                "dividend_yield": f.get("dividend_yield"),
                "holdings_turnover": f.get("holdings_turnover"),
                "pe_ratio": f.get("pe_ratio"),
                "pb_ratio": f.get("pb_ratio"),
                "top_sector": f.get("top_sector"),
                "top_sector_weight": f.get("top_sector_weight"),
                "equity_weight": f.get("equity_weight"),
                "bond_weight": f.get("bond_weight"),
                "ig_bond_pct": f.get("ig_bond_pct"),
                "dq_passed": dq_passed,
                "contract_version": CONTRACT_VERSION,
                "ingested_at": now,
            }
        )

    df = pd.DataFrame(rows, columns=ETF_UNIVERSE_COLUMNS)
    df["obs_days"] = pd.to_numeric(df["obs_days"], errors="coerce").astype("Int64")
    df["dq_passed"] = df["dq_passed"].astype(bool)
    return df


# ---------------------------------------------------------------------------
# 4. Isolated BigQuery Publishing (`an8rok-labs.signals_market`, location US)
# ---------------------------------------------------------------------------
def _prices_bq_schema() -> list[bigquery.SchemaField]:
    return [
        bigquery.SchemaField("trade_date", "DATE", mode="REQUIRED"),
        bigquery.SchemaField("ticker", "STRING", mode="REQUIRED"),
        bigquery.SchemaField("open", "FLOAT64"),
        bigquery.SchemaField("high", "FLOAT64"),
        bigquery.SchemaField("low", "FLOAT64"),
        bigquery.SchemaField("close", "FLOAT64", mode="REQUIRED"),
        bigquery.SchemaField("adj_close", "FLOAT64", mode="REQUIRED"),
        bigquery.SchemaField("volume", "FLOAT64"),
        bigquery.SchemaField("daily_return", "FLOAT64"),
        bigquery.SchemaField("ingested_at", "TIMESTAMP", mode="REQUIRED"),
    ]


def _universe_bq_schema() -> list[bigquery.SchemaField]:
    return [
        bigquery.SchemaField("as_of_date", "DATE", mode="REQUIRED"),
        bigquery.SchemaField("ticker", "STRING", mode="REQUIRED"),
        bigquery.SchemaField("name", "STRING", mode="REQUIRED"),
        bigquery.SchemaField("asset_class", "STRING", mode="REQUIRED"),
        bigquery.SchemaField("sub_class", "STRING", mode="REQUIRED"),
        bigquery.SchemaField("region_code", "STRING", mode="REQUIRED"),
        bigquery.SchemaField("benchmark_symbol", "STRING", mode="REQUIRED"),
        bigquery.SchemaField("sleeve", "STRING", mode="REQUIRED"),
        bigquery.SchemaField("latest_close", "FLOAT64"),
        bigquery.SchemaField("latest_adj_close", "FLOAT64"),
        bigquery.SchemaField("obs_days", "INT64"),
        bigquery.SchemaField("beta_raw", "FLOAT64"),
        bigquery.SchemaField("beta_blume", "FLOAT64"),
        bigquery.SchemaField("beta_r_squared", "FLOAT64"),
        bigquery.SchemaField("rate_beta_10y", "FLOAT64"),
        bigquery.SchemaField("vol_252d", "FLOAT64"),
        bigquery.SchemaField("return_1m", "FLOAT64"),
        bigquery.SchemaField("return_3m", "FLOAT64"),
        bigquery.SchemaField("return_1y", "FLOAT64"),
        bigquery.SchemaField("return_3y_cagr", "FLOAT64"),
        bigquery.SchemaField("sharpe_1y", "FLOAT64"),
        bigquery.SchemaField("max_drawdown_1y", "FLOAT64"),
        bigquery.SchemaField("max_drawdown_3y", "FLOAT64"),
        bigquery.SchemaField("expense_ratio", "FLOAT64"),
        bigquery.SchemaField("aum_usd", "FLOAT64"),
        bigquery.SchemaField("dividend_yield", "FLOAT64"),
        bigquery.SchemaField("holdings_turnover", "FLOAT64"),
        bigquery.SchemaField("pe_ratio", "FLOAT64"),
        bigquery.SchemaField("pb_ratio", "FLOAT64"),
        bigquery.SchemaField("top_sector", "STRING"),
        bigquery.SchemaField("top_sector_weight", "FLOAT64"),
        bigquery.SchemaField("equity_weight", "FLOAT64"),
        bigquery.SchemaField("bond_weight", "FLOAT64"),
        bigquery.SchemaField("ig_bond_pct", "FLOAT64"),
        bigquery.SchemaField("dq_passed", "BOOL", mode="REQUIRED"),
        bigquery.SchemaField("contract_version", "STRING", mode="REQUIRED"),
        bigquery.SchemaField("ingested_at", "TIMESTAMP", mode="REQUIRED"),
    ]


def ensure_signals_market_schema(
    client: bigquery.Client,
    project_id: str,
    location: str = "US",
) -> None:
    """Create `signals_market` dataset and clustered `v1_etf_prices_daily` idempotently."""
    cfg = bigquery.QueryJobConfig(labels={"datacloud": "antigravity"})
    ddl_dataset = f"""
    CREATE SCHEMA IF NOT EXISTS `{project_id}.{SIGNALS_MARKET_DATASET}`
    OPTIONS (
      location = '{location}',
      description = 'Gold Global Macro ETF comparison and market-data lane (isolated from single-stock schemas).'
    )
    """
    client.query(ddl_dataset, job_config=cfg, location=location).result()

    ddl_prices = f"""
    CREATE TABLE IF NOT EXISTS `{project_id}.{SIGNALS_MARKET_DATASET}.{ETF_PRICES_TABLE}` (
      trade_date DATE NOT NULL,
      ticker STRING NOT NULL,
      open FLOAT64,
      high FLOAT64,
      low FLOAT64,
      close FLOAT64 NOT NULL,
      adj_close FLOAT64 NOT NULL,
      volume FLOAT64,
      daily_return FLOAT64,
      ingested_at TIMESTAMP NOT NULL
    )
    CLUSTER BY ticker, trade_date
    OPTIONS (
      description = '10-year daily OHLCV and dividend-adjusted returns for the curated Global Macro ETF universe.'
    )
    """
    client.query(ddl_prices, job_config=cfg, location=location).result()


def publish_signals_market(
    client: bigquery.Client,
    project_id: str,
    location: str,
    prices_df: pd.DataFrame,
    universe_df: pd.DataFrame,
    expected_etf_count: int,
) -> dict[str, int]:
    """Publish both Gold tables atomically after verifying non-empty/non-partial Yahoo frames."""
    if prices_df.empty or universe_df.empty:
        raise RuntimeError(
            "Aborting signals_market publish: prices_df or universe_df is empty."
        )

    fetched_tickers = int(prices_df["ticker"].nunique())
    min_required = max(1, int(math.ceil(expected_etf_count * MIN_VALID_UNIVERSE_RATIO)))
    if fetched_tickers < min_required:
        raise RuntimeError(
            f"Aborting signals_market publish: only {fetched_tickers}/{expected_etf_count} "
            f"ETFs returned valid price frames (minimum required: {min_required})."
        )

    ensure_signals_market_schema(client, project_id, location)

    # 1. Idempotent MERGE into v1_etf_prices_daily via ephemeral staging table
    staging_prices = f"{project_id}.{SIGNALS_MARKET_DATASET}._staging_etf_prices_daily"
    target_prices = f"{project_id}.{SIGNALS_MARKET_DATASET}.{ETF_PRICES_TABLE}"

    p_df = prices_df[ETF_PRICES_COLUMNS].copy()
    p_df["trade_date"] = pd.to_datetime(p_df["trade_date"]).dt.date
    p_df = p_df.drop_duplicates(subset=["ticker", "trade_date"], keep="last")

    load_cfg = bigquery.LoadJobConfig(
        write_disposition="WRITE_TRUNCATE",
        schema=_prices_bq_schema(),
        labels={"datacloud": "antigravity"},
    )
    client.load_table_from_dataframe(
        p_df, staging_prices, job_config=load_cfg, location=location
    ).result()

    try:
        update_cols = [c for c in ETF_PRICES_COLUMNS if c not in {"ticker", "trade_date"}]
        set_clause = ",\n          ".join(f"{c} = S.{c}" for c in update_cols)
        merge_sql = f"""
        MERGE `{target_prices}` T
        USING `{staging_prices}` S
        ON T.ticker = S.ticker AND T.trade_date = S.trade_date
        WHEN MATCHED THEN UPDATE SET
          {set_clause}
        WHEN NOT MATCHED THEN
          INSERT ({", ".join(ETF_PRICES_COLUMNS)})
          VALUES ({", ".join(f"S.{c}" for c in ETF_PRICES_COLUMNS)})
        """
        q_cfg = bigquery.QueryJobConfig(labels={"datacloud": "antigravity"})
        client.query(merge_sql, job_config=q_cfg, location=location).result()
    finally:
        client.delete_table(staging_prices, not_found_ok=True)

    # 2. Replace Gold snapshot v1_etf_universe (clustered by asset_class, region_code)
    target_universe = f"{project_id}.{SIGNALS_MARKET_DATASET}.{ETF_UNIVERSE_TABLE}"
    u_df = universe_df[ETF_UNIVERSE_COLUMNS].copy()
    u_df["as_of_date"] = pd.to_datetime(u_df["as_of_date"]).dt.date
    u_load_cfg = bigquery.LoadJobConfig(
        write_disposition="WRITE_TRUNCATE",
        schema=_universe_bq_schema(),
        clustering_fields=["asset_class", "region_code"],
        labels={"datacloud": "antigravity"},
    )
    client.load_table_from_dataframe(
        u_df, target_universe, job_config=u_load_cfg, location=location
    ).result()

    return {
        "prices_merged_rows": len(p_df),
        "universe_rows": len(u_df),
        "dq_passed_count": int(u_df["dq_passed"].sum()),
    }


def run_etf_pipeline(
    dry_run: bool = False,
    settings: RuntimeSettings | None = None,
) -> dict[str, Any]:
    """Execute end-to-end Global Macro ETF ingestion, metric computation & BigQuery publish."""
    t0 = time.monotonic()
    cfg = settings or RuntimeSettings()
    etfs = load_etf_universe()

    logger.info(
        "Starting Global Macro ETF pipeline (etfs=%d, project=%s, dry_run=%s)",
        len(etfs),
        cfg.gcp_project_id,
        dry_run,
    )

    prices_df, failed_prices = fetch_etf_prices_daily(etfs, period="10y")
    if failed_prices:
        logger.warning("ETF price fetch failed for %d tickers: %s", len(failed_prices), failed_prices)

    bq_client = bigquery.Client(project=cfg.gcp_project_id, location=cfg.bq_location)
    macro_df = fetch_macro_benchmarks_from_bq(bq_client, cfg.gcp_project_id, cfg.bq_location)

    metrics_by_ticker = compute_etf_quant_metrics(prices_df, macro_df)

    fundamentals_by_ticker: dict[str, dict[str, Any]] = {}
    for etf in etfs:
        fundamentals_by_ticker[etf.ticker] = fetch_etf_fundamentals(etf)

    universe_df = build_etf_universe_df(etfs, metrics_by_ticker, fundamentals_by_ticker)

    result: dict[str, Any] = {
        "dry_run": dry_run,
        "configured_etfs": len(etfs),
        "fetched_price_tickers": int(prices_df["ticker"].nunique()) if not prices_df.empty else 0,
        "failed_price_tickers": failed_prices,
        "prices_rows": len(prices_df),
        "universe_rows": len(universe_df),
        "dq_passed": int(universe_df["dq_passed"].sum()),
    }

    if dry_run:
        cols = [
            "ticker",
            "asset_class",
            "region_code",
            "beta_blume",
            "rate_beta_10y",
            "return_1y",
            "vol_252d",
            "sharpe_1y",
            "max_drawdown_1y",
            "expense_ratio",
            "pe_ratio",
            "pb_ratio",
            "dividend_yield",
            "ig_bond_pct",
            "dq_passed",
        ]
        logger.info("DRY-RUN preview (not written to BigQuery):\n%s", universe_df[cols].to_string(index=False))
    else:
        pub_stats = publish_signals_market(
            client=bq_client,
            project_id=cfg.gcp_project_id,
            location=cfg.bq_location,
            prices_df=prices_df,
            universe_df=universe_df,
            expected_etf_count=len(etfs),
        )
        result.update(pub_stats)

    result["duration_sec"] = round(time.monotonic() - t0, 2)
    logger.info("Completed Global Macro ETF pipeline in %.2fs: %s", result["duration_sec"], result)
    return result


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
    )
    parser = argparse.ArgumentParser(
        description="Global Macro ETF Comparison & Market-Data Pipeline (signals_market)"
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Fetch prices/fundamentals and compute metrics without writing to BigQuery.",
    )
    args = parser.parse_args()
    run_etf_pipeline(dry_run=args.dry_run)


if __name__ == "__main__":
    main()
