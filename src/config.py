"""Configuration loader and schema builders for the Equity Fundamentals Warehouse."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pandas as pd
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
CONFIG_DIR = REPO_ROOT / "config"
SQL_DIR = REPO_ROOT / "sql"

VALID_TEMPLATES = {
    "CORPORATE_NON_FIN",
    "FINANCIAL_INSTITUTIONS",
    "REAL_ESTATE_REIT",
}
VALID_CAP_TIERS = {"MEGA_LARGE", "MID", "SMALL"}
VALID_MARKETS = {"US", "IN"}

CANONICAL_FINANCIAL_COLUMNS = [
    "security_id",
    "ticker",
    "market",
    "currency",
    "period_end_date",
    "period_type",
    "fiscal_year",
    "filing_date",
    "source_system",
    "source_priority",
    "is_decumulated",
    "revenue",
    "cogs",
    "ebit",
    "da",
    "interest_expense",
    "interest_net_nonop",
    "pretax_income",
    "tax_expense",
    "net_income",
    "shares_diluted",
    "cash",
    "receivables",
    "inventory",
    "payables",
    "current_assets",
    "current_liabilities",
    "short_term_debt",
    "long_term_debt",
    "total_assets",
    "total_liabilities",
    "total_equity_parent",
    "total_equity_total",
    "cfo",
    "capex",
    "ingested_at",
]


@dataclass(frozen=True)
class RuntimeSettings:
    """Environment-driven runtime settings (zero hardcoded credentials)."""

    gcp_project_id: str = field(
        default_factory=lambda: os.getenv("GCP_PROJECT_ID", "an8rok-labs")
    )
    bq_location: str = field(default_factory=lambda: os.getenv("BQ_LOCATION", "US"))
    sec_user_agent: str = field(
        default_factory=lambda: os.getenv(
            "SEC_USER_AGENT",
            "EquityFundamentalsWarehouse/1.0 (research@an8rok-labs.local)",
        )
    )
    sec_throttle_sec: float = field(
        default_factory=lambda: max(
            0.15, float(os.getenv("SEC_THROTTLE_SECONDS", "0.18"))
        )
    )
    backfill_dir: Path = field(
        default_factory=lambda: Path(
            os.getenv("BACKFILL_DIR", str(REPO_ROOT / "data" / "backfill"))
        )
    )


@dataclass(frozen=True)
class EquityConfig:
    """Validated security definition from config/universe.yaml."""

    ticker: str
    market: str
    exchange: str
    currency: str
    native_macro_sector: str
    native_sector: str
    canonical_sector: str
    analysis_template: str
    seed_cap_tier: str
    cik_aliases: tuple[str, ...] = ()
    smoke: bool = False
    company_name: str | None = None

    @property
    def security_id(self) -> str:
        return f"{self.market}:{self.ticker}"


def _load_yaml(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as fh:
        return yaml.safe_load(fh)


def load_sector_map(config_dir: Path = CONFIG_DIR) -> dict[str, Any]:
    """Load and validate config/sector_map.yaml."""
    data = _load_yaml(config_dir / "sector_map.yaml")
    if "mappings" not in data or not data["mappings"]:
        raise ValueError("sector_map.yaml must contain a non-empty 'mappings' list.")
    return data


def load_xbrl_mappings(config_dir: Path = CONFIG_DIR) -> dict[str, Any]:
    """Load versioned US-GAAP XBRL tag fallback lists and yfinance row mappings."""
    data = _load_yaml(config_dir / "xbrl_mappings.yaml")
    for required_key in ("primitive_meta", "xbrl_templates", "yfinance_row_mappings"):
        if required_key not in data:
            raise ValueError(f"xbrl_mappings.yaml missing required key: {required_key}")
    return data


def load_universe(
    config_dir: Path = CONFIG_DIR,
    smoke_only: bool = False,
) -> list[EquityConfig]:
    """Load and validate config/universe.yaml against config/sector_map.yaml."""
    sector_data = load_sector_map(config_dir)
    valid_map = {
        (m["market"], m["native_macro_sector"], m["native_sector"]): (
            m["canonical_sector"],
            m["default_template"],
        )
        for m in sector_data["mappings"]
    }

    raw = _load_yaml(config_dir / "universe.yaml")
    equities: list[EquityConfig] = []
    seen_ids: set[str] = set()

    for entry in raw.get("equities", []):
        market = entry["market"]
        ticker = entry["ticker"]
        template = entry["analysis_template"]
        cap_tier = entry["seed_cap_tier"]

        if market not in VALID_MARKETS:
            raise ValueError(f"Invalid market '{market}' for {ticker}")
        if template not in VALID_TEMPLATES:
            raise ValueError(f"Invalid analysis_template '{template}' for {ticker}")
        if cap_tier not in VALID_CAP_TIERS:
            raise ValueError(f"Invalid seed_cap_tier '{cap_tier}' for {ticker}")

        key = (market, entry["native_macro_sector"], entry["native_sector"])
        if key not in valid_map:
            raise ValueError(
                f"Ticker {ticker} sector tuple {key} not found in sector_map.yaml"
            )
        expected_canonical, _ = valid_map[key]
        if entry["canonical_sector"] != expected_canonical:
            raise ValueError(
                f"Ticker {ticker} canonical_sector '{entry['canonical_sector']}' "
                f"mismatches sector_map.yaml '{expected_canonical}'"
            )

        aliases = tuple(str(c).zfill(10) for c in entry.get("cik_aliases", []))
        eq = EquityConfig(
            ticker=ticker,
            market=market,
            exchange=entry["exchange"],
            currency=entry["currency"],
            native_macro_sector=entry["native_macro_sector"],
            native_sector=entry["native_sector"],
            canonical_sector=entry["canonical_sector"],
            analysis_template=template,
            seed_cap_tier=cap_tier,
            cik_aliases=aliases,
            smoke=bool(entry.get("smoke", False)),
            company_name=entry.get("company_name"),
        )
        if eq.security_id in seen_ids:
            raise ValueError(f"Duplicate security_id in universe.yaml: {eq.security_id}")
        seen_ids.add(eq.security_id)
        equities.append(eq)

    if smoke_only:
        return [e for e in equities if e.smoke]
    return equities


def build_dim_sector_map_df(config_dir: Path = CONFIG_DIR) -> pd.DataFrame:
    """Build DataFrame matching equity_core.dim_sector_map schema."""
    now = datetime.now(timezone.utc)
    mappings = load_sector_map(config_dir)["mappings"]
    rows = [
        {
            "market": m["market"],
            "native_macro_sector": m["native_macro_sector"],
            "native_sector": m["native_sector"],
            "canonical_sector": m["canonical_sector"],
            "default_template": m["default_template"],
            "updated_at": now,
        }
        for m in mappings
    ]
    return pd.DataFrame(rows)


def build_dim_security_df(
    equities: list[EquityConfig],
    resolved_ciks: dict[str, str] | None = None,
    resolved_names: dict[str, str] | None = None,
) -> pd.DataFrame:
    """Build DataFrame matching equity_core.dim_security schema."""
    now = datetime.now(timezone.utc)
    resolved_ciks = resolved_ciks or {}
    resolved_names = resolved_names or {}
    rows = []
    for eq in equities:
        primary_cik = resolved_ciks.get(eq.ticker)
        if not primary_cik and eq.cik_aliases:
            primary_cik = eq.cik_aliases[-1]
        rows.append(
            {
                "security_id": eq.security_id,
                "ticker": eq.ticker,
                "company_name": resolved_names.get(eq.ticker) or eq.company_name or eq.ticker,
                "market": eq.market,
                "exchange": eq.exchange,
                "currency": eq.currency,
                "canonical_sector": eq.canonical_sector,
                "native_sector": eq.native_sector,
                "native_macro_sector": eq.native_macro_sector,
                "analysis_template": eq.analysis_template,
                "seed_cap_tier": eq.seed_cap_tier,
                "primary_cik": primary_cik,
                "cik_aliases": list(eq.cik_aliases),
                "is_smoke": eq.smoke,
                "is_active": True,
                "updated_at": now,
            }
        )
    return pd.DataFrame(rows)
