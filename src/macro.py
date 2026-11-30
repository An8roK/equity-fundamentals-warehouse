"""Macro benchmarks (FX, market indices, FRED 10Y yields) and 2-year weekly Blume Beta."""

from __future__ import annotations

import io
import logging
from datetime import datetime, timedelta, timezone

import pandas as pd
import requests
import yfinance as yf

from src.valuation import compute_blume_beta

logger = logging.getLogger(__name__)

MACRO_COLUMNS = ["series_id", "obs_date", "value", "unit", "frequency", "ingested_at"]
BETA_COLUMNS = [
    "security_id",
    "ticker",
    "market",
    "as_of_date",
    "benchmark_symbol",
    "beta_raw",
    "beta_blume",
    "obs_weeks",
    "r_squared",
    "ingested_at",
]

YF_MACRO_SERIES = {
    "USDINR=X": ("FX", "DAILY"),
    "^GSPC": ("INDEX", "DAILY"),
    "^NSEI": ("INDEX", "DAILY"),
}

FRED_SERIES = {
    "DGS10": (
        "https://fred.stlouisfed.org/graph/fredgraph.csv?id=DGS10",
        "PCT",
        "DAILY",
    ),
    "INDIRLTLT01STM": (
        "https://fred.stlouisfed.org/graph/fredgraph.csv?id=INDIRLTLT01STM",
        "PCT",
        "MONTHLY",
    ),
}

MIN_FRED_DATE = pd.Timestamp("2010-01-01")


def fetch_macro_benchmarks(period: str = "5y") -> pd.DataFrame:
    """Fetch USDINR=X, ^GSPC, ^NSEI (5y daily) and FRED DGS10 & INDIRLTLT01STM."""
    now = datetime.now(timezone.utc)
    frames: list[pd.DataFrame] = []

    # 1. Batched yfinance FX & Benchmark Index download
    symbols = list(YF_MACRO_SERIES.keys())
    raw = yf.download(
        tickers=symbols,
        period=period,
        interval="1d",
        auto_adjust=False,
        group_by="ticker",
        progress=False,
        threads=True,
    )
    if raw is not None and not raw.empty:
        multi = isinstance(raw.columns, pd.MultiIndex)
        for sym, (unit, freq) in YF_MACRO_SERIES.items():
            try:
                sub = raw[sym] if multi else raw
                close = pd.to_numeric(sub["Close"], errors="coerce").dropna()
                if close.empty:
                    continue
                frames.append(
                    pd.DataFrame(
                        {
                            "series_id": sym,
                            "obs_date": pd.to_datetime(close.index).date,
                            "value": close.to_numpy(dtype=float),
                            "unit": unit,
                            "frequency": freq,
                            "ingested_at": now,
                        }
                    )
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("Failed extracting macro series %s: %s", sym, exc)

    # 2. FRED public CSV endpoints (no API key required)
    for series_id, (url, unit, freq) in FRED_SERIES.items():
        try:
            resp = requests.get(url, timeout=30)
            resp.raise_for_status()
            df_fred = pd.read_csv(io.StringIO(resp.text))
            date_col = df_fred.columns[0]
            val_col = df_fred.columns[1]
            df_fred[date_col] = pd.to_datetime(df_fred[date_col], errors="coerce")
            df_fred[val_col] = pd.to_numeric(df_fred[val_col], errors="coerce")
            df_fred = df_fred.dropna(subset=[date_col, val_col])
            df_fred = df_fred[df_fred[date_col] >= MIN_FRED_DATE]
            if df_fred.empty:
                continue
            frames.append(
                pd.DataFrame(
                    {
                        "series_id": series_id,
                        "obs_date": df_fred[date_col].dt.date,
                        "value": df_fred[val_col].to_numpy(dtype=float),
                        "unit": unit,
                        "frequency": freq,
                        "ingested_at": now,
                    }
                )
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed fetching FRED series %s: %s", series_id, exc)

    if not frames:
        return pd.DataFrame(columns=MACRO_COLUMNS)
    return pd.concat(frames, ignore_index=True)[MACRO_COLUMNS]


def compute_empirical_betas(
    market_daily_df: pd.DataFrame,
    macro_df: pd.DataFrame,
    lookback_days: int = 735,
    min_weeks: int = 52,
) -> pd.DataFrame:
    """Compute 2-year weekly OLS Beta vs local benchmark (^GSPC / ^NSEI) with Blume shrinkage."""
    if market_daily_df.empty or macro_df.empty:
        return pd.DataFrame(columns=BETA_COLUMNS)

    now = datetime.now(timezone.utc)
    bench_series: dict[str, pd.Series] = {}
    for market_code, sym in (("US", "^GSPC"), ("IN", "^NSEI")):
        sub = macro_df[macro_df["series_id"] == sym].copy()
        if sub.empty:
            continue
        sub["obs_date"] = pd.to_datetime(sub["obs_date"])
        s = (
            sub.sort_values("obs_date")
            .drop_duplicates(subset=["obs_date"], keep="last")
            .set_index("obs_date")["value"]
            .astype(float)
        )
        max_dt = s.index.max()
        s = s.loc[s.index >= max_dt - timedelta(days=lookback_days)]
        weekly_ret = s.resample("W-FRI").last().dropna().pct_change().dropna()
        bench_series[market_code] = weekly_ret

    rows: list[dict] = []
    for (sec_id, ticker, market), grp in market_daily_df.groupby(
        ["security_id", "ticker", "market"]
    ):
        if market not in bench_series:
            continue
        bench_ret = bench_series[market]
        g = grp.copy()
        g["trade_date"] = pd.to_datetime(g["trade_date"])
        price_col = "adj_close" if g["adj_close"].notna().any() else "close_price"
        s = (
            g.sort_values("trade_date")
            .drop_duplicates(subset=["trade_date"], keep="last")
            .set_index("trade_date")[price_col]
            .astype(float)
            .dropna()
        )
        if s.empty:
            continue
        as_of_dt = s.index.max().date()
        s = s.loc[s.index >= s.index.max() - timedelta(days=lookback_days)]
        stock_ret = s.resample("W-FRI").last().dropna().pct_change().dropna()

        aligned = pd.concat([stock_ret.rename("stock"), bench_ret.rename("mkt")], axis=1).dropna()
        res = compute_blume_beta(aligned["stock"], aligned["mkt"], min_obs=min_weeks)
        if res is None:
            continue

        rows.append(
            {
                "security_id": sec_id,
                "ticker": ticker,
                "market": market,
                "as_of_date": as_of_dt,
                "benchmark_symbol": "^GSPC" if market == "US" else "^NSEI",
                "beta_raw": res.beta_raw,
                "beta_blume": res.beta_blume,
                "obs_weeks": res.obs_weeks,
                "r_squared": res.r_squared,
                "ingested_at": now,
            }
        )

    return pd.DataFrame(rows, columns=BETA_COLUMNS)
