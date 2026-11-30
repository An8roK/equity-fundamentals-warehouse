"""SEC EDGAR CompanyFacts ingestion with CIK stitching, tag-drift resolution & YTD de-cumulation.

Enforces SEC fair-access guidelines (custom User-Agent, >= 0.15s throttle, backoff),
supports versioned template-aware XBRL tag lists, recovers standalone Q2/Q3/Q4 flows
from 6M/9M/FY filings preserving point-in-time `filing_date`, and falls back to
priority-2 yfinance only if < 3 FYs remain after CIK alias stitching.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Any

import pandas as pd
import requests

from src.config import CANONICAL_FINANCIAL_COLUMNS, EquityConfig, RuntimeSettings
from src.yahoo import fetch_statements_for_equity

logger = logging.getLogger(__name__)

SEC_TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
SEC_FACTS_URL_TMPL = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json"
ALLOWED_FORMS = {"10-K", "10-K/A", "10-Q", "10-Q/A"}
MIN_PERIOD_DATE = date(2015, 1, 1)


@dataclass(frozen=True)
class FlowObservation:
    """Single XBRL flow observation used for YTD de-cumulation."""

    start_date: date
    end_date: date
    bucket: str  # Q | YTD_6M | YTD_9M | FY
    value: float
    filing_date: date
    tag_rank: int
    is_decumulated: bool = False


def classify_flow_duration(start_date: date, end_date: date) -> str | None:
    """Classify an XBRL flow duration into Q, YTD_6M, YTD_9M, or FY."""
    days = (end_date - start_date).days
    if 70 <= days <= 115:
        return "Q"
    if 160 <= days <= 200:
        return "YTD_6M"
    if 250 <= days <= 295:
        return "YTD_9M"
    if 345 <= days <= 385:
        return "FY"
    return None


def decumulate_flow_observations(
    observations: list[FlowObservation],
) -> dict[tuple[date, str], FlowObservation]:
    """Derive standalone quarters from 6M/9M/FY YTD flows while preserving filing_date.

    Rules:
      - Q2 = 6M - Q1  (matching same fiscal start_date within +/- 7 days)
      - Q3 = 9M - 6M  (matching same fiscal start_date within +/- 7 days)
      - Q4 = FY - 9M  (or FY - (Q1 + Q2 + Q3) if 9M is absent)

    Returns a mapping keyed by (end_date, period_bucket) where period_bucket is 'Q' or 'FY'.
    """
    by_bucket: dict[str, dict[date, FlowObservation]] = {
        "Q": {},
        "YTD_6M": {},
        "YTD_9M": {},
        "FY": {},
    }

    # Deduplicate per (bucket, end_date): prefer lower tag_rank, then latest filing_date
    for obs in observations:
        if obs.bucket not in by_bucket:
            continue
        existing = by_bucket[obs.bucket].get(obs.end_date)
        if existing is None or (
            (obs.tag_rank, -obs.filing_date.toordinal())
            < (existing.tag_rank, -existing.filing_date.toordinal())
        ):
            by_bucket[obs.bucket][obs.end_date] = obs

    def _same_fy_start(d1: date, d2: date) -> bool:
        return abs((d1 - d2).days) <= 7

    def _find_prior(
        bucket_map: dict[date, FlowObservation],
        fy_start: date,
        target_end: date,
    ) -> FlowObservation | None:
        candidates = [
            o
            for o in bucket_map.values()
            if _same_fy_start(o.start_date, fy_start)
            and 70 <= (target_end - o.end_date).days <= 115
        ]
        if not candidates:
            return None
        return min(candidates, key=lambda o: abs((target_end - o.end_date).days - 91))

    standalone_q: dict[date, FlowObservation] = dict(by_bucket["Q"])

    # Derive Q2 = 6M - Q1
    for end_dt, obs_6m in sorted(by_bucket["YTD_6M"].items()):
        if end_dt in standalone_q:
            continue
        q1 = _find_prior(standalone_q, obs_6m.start_date, end_dt)
        if q1 is not None:
            standalone_q[end_dt] = FlowObservation(
                start_date=q1.end_date,
                end_date=end_dt,
                bucket="Q",
                value=obs_6m.value - q1.value,
                filing_date=obs_6m.filing_date,
                tag_rank=obs_6m.tag_rank,
                is_decumulated=True,
            )

    # Derive Q3 = 9M - 6M
    for end_dt, obs_9m in sorted(by_bucket["YTD_9M"].items()):
        if end_dt in standalone_q:
            continue
        obs_6m = _find_prior(by_bucket["YTD_6M"], obs_9m.start_date, end_dt)
        if obs_6m is not None:
            standalone_q[end_dt] = FlowObservation(
                start_date=obs_6m.end_date,
                end_date=end_dt,
                bucket="Q",
                value=obs_9m.value - obs_6m.value,
                filing_date=obs_9m.filing_date,
                tag_rank=obs_9m.tag_rank,
                is_decumulated=True,
            )

    # Derive Q4 = FY - 9M (fallback: FY - sum(Q1, Q2, Q3))
    for end_dt, obs_fy in sorted(by_bucket["FY"].items()):
        if end_dt in standalone_q:
            continue
        obs_9m = _find_prior(by_bucket["YTD_9M"], obs_fy.start_date, end_dt)
        if obs_9m is not None:
            standalone_q[end_dt] = FlowObservation(
                start_date=obs_9m.end_date,
                end_date=end_dt,
                bucket="Q",
                value=obs_fy.value - obs_9m.value,
                filing_date=obs_fy.filing_date,
                tag_rank=obs_fy.tag_rank,
                is_decumulated=True,
            )
            continue

        # Secondary fallback if 9M is absent but Q1, Q2, Q3 standalone quarters exist
        prior_qs = [
            q
            for q in standalone_q.values()
            if q.end_date < end_dt
            and (end_dt - q.end_date).days <= 300
            and (q.end_date - obs_fy.start_date).days >= 60
        ]
        if len(prior_qs) == 3:
            standalone_q[end_dt] = FlowObservation(
                start_date=max(q.end_date for q in prior_qs),
                end_date=end_dt,
                bucket="Q",
                value=obs_fy.value - sum(q.value for q in prior_qs),
                filing_date=obs_fy.filing_date,
                tag_rank=obs_fy.tag_rank,
                is_decumulated=True,
            )

    result: dict[tuple[date, str], FlowObservation] = {}
    for end_dt, obs in standalone_q.items():
        result[(end_dt, "Q")] = obs
    for end_dt, obs in by_bucket["FY"].items():
        result[(end_dt, "FY")] = obs
    return result


class EdgarClient:
    """Rate-limited SEC EDGAR CompanyFacts client."""

    def __init__(self, settings: RuntimeSettings) -> None:
        self.settings = settings
        self._session = requests.Session()
        self._session.headers.update(
            {
                "User-Agent": settings.sec_user_agent,
                "Accept-Encoding": "gzip, deflate",
            }
        )
        self._last_request_ts = 0.0
        self._ticker_map: dict[str, tuple[str, str]] | None = None

    def _get_json(self, url: str, retries: int = 3) -> dict[str, Any]:
        for attempt in range(retries + 1):
            elapsed = time.monotonic() - self._last_request_ts
            wait = self.settings.sec_throttle_sec - elapsed
            if wait > 0:
                time.sleep(wait)
            self._last_request_ts = time.monotonic()

            resp = self._session.get(url, timeout=30)
            if resp.status_code == 200:
                return resp.json()
            if resp.status_code in (429, 500, 502, 503, 504) and attempt < retries:
                time.sleep(1.5 * (2**attempt))
                continue
            resp.raise_for_status()
        raise RuntimeError(f"SEC EDGAR request failed after retries: {url}")

    def get_ticker_cik_map(self) -> dict[str, tuple[str, str]]:
        """Fetch and cache SEC ticker -> (zero-padded 10-digit CIK, company title)."""
        if self._ticker_map is not None:
            return self._ticker_map
        data = self._get_json(SEC_TICKERS_URL)
        mapping: dict[str, tuple[str, str]] = {}
        for item in data.values():
            tk = str(item.get("ticker", "")).upper().strip()
            cik = str(item.get("cik_str", "")).zfill(10)
            title = str(item.get("title", "")).strip()
            if tk and cik:
                mapping[tk] = (cik, title)
        self._ticker_map = mapping
        return mapping

    def fetch_company_facts(self, cik: str) -> dict[str, Any]:
        url = SEC_FACTS_URL_TMPL.format(cik=str(cik).zfill(10))
        return self._get_json(url)


def _parse_date(val: Any) -> date | None:
    if not val:
        return None
    try:
        return date.fromisoformat(str(val)[:10])
    except ValueError:
        return None


def _assign_quarter_code(period_end: date, fye_month: int, fye_day: int) -> str:
    """Assign Q1..Q4 based on angular distance from the company's typical FYE date."""
    # Day-of-year distance after FYE handles 52/53-week calendars (e.g., WSM ~Jan 31 / Feb 1)
    fye_ref = date(period_end.year, fye_month, min(fye_day, 28))
    delta_days = (period_end - fye_ref).days % 365
    if delta_days <= 25 or delta_days >= 340:
        return "Q4"
    if delta_days <= 120:
        return "Q1"
    if delta_days <= 215:
        return "Q2"
    return "Q3"


def extract_edgar_fundamentals(
    equity: EquityConfig,
    client: EdgarClient,
    xbrl_mappings: dict[str, Any],
) -> tuple[pd.DataFrame, str | None, str | None]:
    """Fetch, stitch CIK aliases, normalize, and de-cumulate SEC EDGAR fundamentals.

    Returns:
        (canonical_df, primary_cik, company_name)
    """
    ticker_map = client.get_ticker_cik_map()
    resolved = ticker_map.get(equity.ticker.upper())
    primary_cik = resolved[0] if resolved else None
    company_name = resolved[1] if resolved else equity.company_name

    # Stitch all CIK aliases + resolved SEC CIK (deduplicated, preserving order)
    ciks_to_fetch: list[str] = []
    for c in list(equity.cik_aliases) + ([primary_cik] if primary_cik else []):
        if c and c not in ciks_to_fetch:
            ciks_to_fetch.append(c)

    if not ciks_to_fetch:
        raise ValueError(f"No SEC CIK resolved for US ticker {equity.ticker}")

    facts_blobs: list[dict[str, Any]] = []
    for cik in ciks_to_fetch:
        try:
            blob = client.fetch_company_facts(cik)
            facts_blobs.append(blob)
            if not company_name and blob.get("entityName"):
                company_name = str(blob["entityName"])
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed fetching CompanyFacts for %s CIK %s: %s", equity.ticker, cik, exc)

    primitive_meta = xbrl_mappings["primitive_meta"]
    template_tags = xbrl_mappings["xbrl_templates"][equity.analysis_template]

    # Collect flow and instant observations across all stitched CIKs
    flow_results: dict[str, dict[tuple[date, str], FlowObservation]] = {}
    instant_results: dict[str, dict[date, tuple[float, date, int]]] = {}

    for prim, candidate_tags in template_tags.items():
        if not candidate_tags:
            continue
        meta = primitive_meta[prim]
        unit_key = meta["unit"]
        is_flow = meta["period_kind"] == "flow"

        if is_flow:
            raw_obs: list[FlowObservation] = []
            for blob in facts_blobs:
                us_gaap = blob.get("facts", {}).get("us-gaap", {})
                for rank, tag in enumerate(candidate_tags):
                    tag_obj = us_gaap.get(tag)
                    if not tag_obj:
                        continue
                    for entry in tag_obj.get("units", {}).get(unit_key, []):
                        if entry.get("form") not in ALLOWED_FORMS:
                            continue
                        s_dt = _parse_date(entry.get("start"))
                        e_dt = _parse_date(entry.get("end"))
                        f_dt = _parse_date(entry.get("filed"))
                        val = entry.get("val")
                        if not (s_dt and e_dt and f_dt) or val is None or e_dt < MIN_PERIOD_DATE:
                            continue
                        bucket = classify_flow_duration(s_dt, e_dt)
                        if bucket is None:
                            continue
                        raw_obs.append(
                            FlowObservation(
                                start_date=s_dt,
                                end_date=e_dt,
                                bucket=bucket,
                                value=float(val),
                                filing_date=f_dt,
                                tag_rank=rank,
                            )
                        )

            if prim == "shares_diluted":
                # Weighted-average shares are NOT additive across YTD windows; keep Q and FY directly
                dedup: dict[tuple[date, str], FlowObservation] = {}
                for obs in raw_obs:
                    if obs.bucket not in ("Q", "FY"):
                        continue
                    key = (obs.end_date, obs.bucket)
                    prev = dedup.get(key)
                    if prev is None or (
                        (obs.tag_rank, -obs.filing_date.toordinal())
                        < (prev.tag_rank, -prev.filing_date.toordinal())
                    ):
                        dedup[key] = obs
                flow_results[prim] = dedup
            else:
                flow_results[prim] = decumulate_flow_observations(raw_obs)
        else:
            inst_map: dict[date, tuple[float, date, int]] = {}
            for blob in facts_blobs:
                us_gaap = blob.get("facts", {}).get("us-gaap", {})
                for rank, tag in enumerate(candidate_tags):
                    tag_obj = us_gaap.get(tag)
                    if not tag_obj:
                        continue
                    for entry in tag_obj.get("units", {}).get(unit_key, []):
                        if entry.get("form") not in ALLOWED_FORMS:
                            continue
                        e_dt = _parse_date(entry.get("end"))
                        f_dt = _parse_date(entry.get("filed"))
                        val = entry.get("val")
                        if not (e_dt and f_dt) or val is None or e_dt < MIN_PERIOD_DATE:
                            continue
                        prev = inst_map.get(e_dt)
                        if prev is None or (
                            (rank, -f_dt.toordinal()) < (prev[2], -prev[1].toordinal())
                        ):
                            inst_map[e_dt] = (float(val), f_dt, rank)
            instant_results[prim] = inst_map

    # Gather all distinct (end_date, bucket) periods observed in flows or balance sheet
    fy_dates = sorted(
        {
            dt
            for p_map in flow_results.values()
            for (dt, bkt) in p_map
            if bkt == "FY"
        }
    )
    q_dates = sorted(
        {
            dt
            for p_map in flow_results.values()
            for (dt, bkt) in p_map
            if bkt == "Q"
        }
    )

    # Infer FYE month/day from FY dates (default Dec 31)
    if fy_dates:
        fye_month = int(pd.Series([d.month for d in fy_dates]).mode().iloc[0])
        fye_day = int(pd.Series([d.day for d in fy_dates]).mode().iloc[0])
    else:
        fye_month, fye_day = 12, 31

    now = datetime.now(timezone.utc)
    records: list[dict[str, Any]] = []

    def _assemble_row(p_end: date, bucket: str, period_type: str) -> dict[str, Any]:
        rec: dict[str, Any] = {
            "security_id": equity.security_id,
            "ticker": equity.ticker,
            "market": equity.market,
            "currency": equity.currency,
            "period_end_date": p_end,
            "period_type": period_type,
            "fiscal_year": p_end.year if p_end.month <= fye_month or fye_month == 12 else p_end.year + 1,
            "filing_date": None,
            "source_system": "sec_edgar",
            "source_priority": 1,
            "is_decumulated": False,
            "ingested_at": now,
        }
        filing_dates: list[date] = []

        for prim, p_map in flow_results.items():
            obs = p_map.get((p_end, bucket))
            if obs is not None:
                val = abs(obs.value) if prim == "capex" else obs.value
                rec[prim] = val
                filing_dates.append(obs.filing_date)
                if obs.is_decumulated:
                    rec["is_decumulated"] = True
            else:
                rec[prim] = None

        for prim, inst_map in instant_results.items():
            found = inst_map.get(p_end)
            if found is not None:
                rec[prim] = found[0]
                filing_dates.append(found[1])
            else:
                rec[prim] = None

        # Ensure both parent and total equity are populated consistently
        if rec.get("total_equity_total") is None and rec.get("total_equity_parent") is not None:
            rec["total_equity_total"] = rec["total_equity_parent"]

        rec["filing_date"] = max(filing_dates) if filing_dates else p_end
        return rec

    for dt in fy_dates:
        row = _assemble_row(dt, "FY", "FY")
        if row.get("revenue") is not None or row.get("total_assets") is not None:
            records.append(row)

    for dt in q_dates:
        q_code = _assign_quarter_code(dt, fye_month, fye_day)
        row = _assemble_row(dt, "Q", q_code)
        if row.get("revenue") is not None or row.get("cfo") is not None:
            records.append(row)

    if records:
        edgar_df = pd.DataFrame(records)
        for col in CANONICAL_FINANCIAL_COLUMNS:
            if col not in edgar_df.columns:
                edgar_df[col] = None
        edgar_df = edgar_df[CANONICAL_FINANCIAL_COLUMNS]
    else:
        edgar_df = pd.DataFrame(columns=CANONICAL_FINANCIAL_COLUMNS)

    # Controlled fallback: if EDGAR yields < 3 FYs with revenue even after cik_aliases
    fy_valid_count = int(
        edgar_df.loc[
            (edgar_df["period_type"] == "FY") & (edgar_df["revenue"].notna()),
            "period_end_date",
        ].nunique()
    )
    if fy_valid_count < 3:
        logger.warning(
            "%s yielded only %d FYs from EDGAR (CIKs=%s); invoking priority-2 yfinance_fallback",
            equity.ticker,
            fy_valid_count,
            ciks_to_fetch,
        )
        try:
            fb_df, _ = fetch_statements_for_equity(
                equity,
                xbrl_mappings,
                source_system="yfinance_fallback",
                source_priority=2,
            )
            if not fb_df.empty:
                edgar_df = pd.concat([edgar_df, fb_df], ignore_index=True)
        except Exception as exc:  # noqa: BLE001
            logger.warning("yfinance_fallback failed for %s: %s", equity.ticker, exc)

    return edgar_df, primary_cik, company_name
