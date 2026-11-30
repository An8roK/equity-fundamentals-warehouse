"""Priority-1 manual CSV/Parquet historical backfill adapter (primarily for India .NS).

Allows dropping 10-year Screener.in / CMIE Prowess / MCA XBRL extracts into
`data/backfill/` at any time. Records receive `source_priority = 1` (> yfinance = 2),
so downstream Layer 2 views immediately benefit with zero schema or SQL changes.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

from src.config import CANONICAL_FINANCIAL_COLUMNS, EquityConfig

logger = logging.getLogger(__name__)

REQUIRED_BACKFILL_COLS = {"ticker", "period_end_date", "period_type"}


def load_manual_backfill(
    backfill_dir: Path,
    equities: list[EquityConfig],
) -> pd.DataFrame:
    """Scan backfill_dir for *.csv and *.parquet files and normalize to canonical schema."""
    if not backfill_dir.exists():
        return pd.DataFrame(columns=CANONICAL_FINANCIAL_COLUMNS)

    files = sorted(
        list(backfill_dir.glob("*.csv")) + list(backfill_dir.glob("*.parquet"))
    )
    if not files:
        return pd.DataFrame(columns=CANONICAL_FINANCIAL_COLUMNS)

    eq_by_ticker = {e.ticker.upper(): e for e in equities}
    frames: list[pd.DataFrame] = []
    now = datetime.now(timezone.utc)

    for path in files:
        try:
            raw = (
                pd.read_parquet(path)
                if path.suffix.lower() == ".parquet"
                else pd.read_csv(path)
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed to read backfill file %s: %s", path.name, exc)
            continue

        missing = REQUIRED_BACKFILL_COLS - set(raw.columns)
        if missing:
            logger.warning(
                "Skipping backfill file %s; missing required columns: %s",
                path.name,
                sorted(missing),
            )
            continue

        df = raw.copy()
        df["ticker"] = df["ticker"].astype(str).str.strip().str.upper()
        df = df[df["ticker"].isin(eq_by_ticker)]
        if df.empty:
            continue

        df["security_id"] = df["ticker"].map(lambda t: eq_by_ticker[t].security_id)
        df["market"] = df["ticker"].map(lambda t: eq_by_ticker[t].market)
        df["currency"] = df["ticker"].map(lambda t: eq_by_ticker[t].currency)
        df["period_end_date"] = pd.to_datetime(df["period_end_date"]).dt.date
        df["period_type"] = df["period_type"].astype(str).str.strip().str.upper()
        df["fiscal_year"] = (
            pd.to_numeric(df["fiscal_year"], errors="coerce").astype("Int64")
            if "fiscal_year" in df.columns
            else pd.to_datetime(df["period_end_date"]).dt.year.astype("Int64")
        )
        df["filing_date"] = (
            pd.to_datetime(df["filing_date"], errors="coerce").dt.date
            if "filing_date" in df.columns
            else df["period_end_date"]
        )
        df["source_system"] = "manual_backfill"
        # Priority 1 strictly outranks yfinance (priority 2) in MERGE upserts
        df["source_priority"] = 1
        df["is_decumulated"] = False
        df["ingested_at"] = now

        # Canonical sign normalization: CapEx is strictly non-negative outflow (>= 0)
        if "capex" in df.columns:
            df["capex"] = pd.to_numeric(df["capex"], errors="coerce").abs()

        # Populate any missing optional numeric columns as None
        for col in CANONICAL_FINANCIAL_COLUMNS:
            if col not in df.columns:
                df[col] = None

        # Keep total_equity_total populated from parent if not explicitly supplied
        mask_eq = df["total_equity_total"].isna() & df["total_equity_parent"].notna()
        df.loc[mask_eq, "total_equity_total"] = df.loc[mask_eq, "total_equity_parent"]

        frames.append(df[CANONICAL_FINANCIAL_COLUMNS])
        logger.info("Loaded %d backfill rows from %s", len(df), path.name)

    if not frames:
        return pd.DataFrame(columns=CANONICAL_FINANCIAL_COLUMNS)
    return pd.concat(frames, ignore_index=True)
