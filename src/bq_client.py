"""BigQuery client wrapper for idempotent DDL, deduped staging MERGE upserts & mart refresh."""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any

import pandas as pd
from google.cloud import bigquery

from src.config import CANONICAL_FINANCIAL_COLUMNS, SQL_DIR, RuntimeSettings
from src.dq import DQ_AUDIT_COLUMNS
from src.macro import BETA_COLUMNS, MACRO_COLUMNS
from src.yahoo import MARKET_DAILY_COLUMNS

logger = logging.getLogger(__name__)


def _split_sql_statements(sql_text: str) -> list[str]:
    """Split a multi-statement BigQuery SQL script safely respecting JS UDFs and -- comments."""
    statements: list[str] = []
    buf: list[str] = []
    in_triple_double = False
    in_line_comment = False
    i = 0
    n = len(sql_text)
    while i < n:
        if in_line_comment:
            ch = sql_text[i]
            buf.append(ch)
            if ch == "\n":
                in_line_comment = False
            i += 1
            continue
        if not in_triple_double and sql_text[i : i + 2] == "--":
            in_line_comment = True
            buf.append("--")
            i += 2
            continue
        if sql_text[i : i + 3] == '"""':
            in_triple_double = not in_triple_double
            buf.append('"""')
            i += 3
            continue
        ch = sql_text[i]
        if ch == ";" and not in_triple_double:
            stmt = "".join(buf).strip()
            non_comment_lines = [
                line for line in stmt.splitlines() if line.strip() and not line.strip().startswith("--")
            ]
            if non_comment_lines:
                statements.append(stmt)
            buf = []
        else:
            buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if any(line.strip() and not line.strip().startswith("--") for line in tail.splitlines()):
        statements.append(tail)
    return statements


class WarehouseBQClient:
    """Manages BigQuery DDL, deduped staging MERGE upserts, DQ logs, and Layer 2 marts."""

    def __init__(self, settings: RuntimeSettings) -> None:
        self.settings = settings
        self.project = settings.gcp_project_id
        self.location = settings.bq_location
        self.client = bigquery.Client(project=self.project, location=self.location)

    def _run_sql_file(self, path: Path) -> None:
        raw_sql = path.read_text(encoding="utf-8")
        rendered = raw_sql.replace("{project}", self.project)
        for idx, stmt in enumerate(_split_sql_statements(rendered), start=1):
            job = self.client.query(stmt, location=self.location)
            job.result()
            logger.debug("Executed %s statement #%d", path.name, idx)

    def ensure_schema(self, sql_dir: Path = SQL_DIR) -> None:
        """Create equity_raw, equity_core, equity_marts datasets and tables idempotently."""
        ddl_path = sql_dir / "ddl" / "01_create_schemas_and_tables.sql"
        self._run_sql_file(ddl_path)
        logger.info("Verified BigQuery schemas and tables in %s (%s)", self.project, self.location)

    def refresh_marts(self, sql_dir: Path = SQL_DIR) -> None:
        """Execute Layer 2 SQL views (v_*) and materialize standard mart_* tables in order."""
        marts_dir = sql_dir / "marts"
        for sql_file in sorted(marts_dir.glob("*.sql")):
            self._run_sql_file(sql_file)
            logger.info("Refreshed Layer 2 mart script: %s", sql_file.name)

    def _load_dataframe(
        self,
        df: pd.DataFrame,
        table_id: str,
        write_disposition: str,
        schema: list[bigquery.SchemaField] | None = None,
    ) -> int:
        if df.empty:
            return 0
        job_config = bigquery.LoadJobConfig(
            write_disposition=write_disposition,
            schema=schema,
        )
        job = self.client.load_table_from_dataframe(
            df, table_id, job_config=job_config, location=self.location
        )
        job.result()
        return len(df)

    def upsert_dimensions(
        self,
        dim_security_df: pd.DataFrame,
        dim_sector_map_df: pd.DataFrame,
    ) -> None:
        """Refresh declarative dimension tables from config/ YAML."""
        sec_schema = [
            bigquery.SchemaField("security_id", "STRING", mode="REQUIRED"),
            bigquery.SchemaField("ticker", "STRING", mode="REQUIRED"),
            bigquery.SchemaField("company_name", "STRING"),
            bigquery.SchemaField("market", "STRING", mode="REQUIRED"),
            bigquery.SchemaField("exchange", "STRING", mode="REQUIRED"),
            bigquery.SchemaField("currency", "STRING", mode="REQUIRED"),
            bigquery.SchemaField("canonical_sector", "STRING", mode="REQUIRED"),
            bigquery.SchemaField("native_sector", "STRING", mode="REQUIRED"),
            bigquery.SchemaField("native_macro_sector", "STRING", mode="REQUIRED"),
            bigquery.SchemaField("analysis_template", "STRING", mode="REQUIRED"),
            bigquery.SchemaField("seed_cap_tier", "STRING", mode="REQUIRED"),
            bigquery.SchemaField("primary_cik", "STRING"),
            bigquery.SchemaField("cik_aliases", "STRING", mode="REPEATED"),
            bigquery.SchemaField("is_smoke", "BOOL", mode="REQUIRED"),
            bigquery.SchemaField("is_active", "BOOL", mode="REQUIRED"),
            bigquery.SchemaField("updated_at", "TIMESTAMP", mode="REQUIRED"),
        ]
        # Use MERGE on dim_security so smoke runs never wipe out full-universe dimension metadata
        staging_sec = f"{self.project}.equity_raw.staging_dim_security"
        self._load_dataframe(
            dim_security_df,
            staging_sec,
            write_disposition="WRITE_TRUNCATE",
            schema=sec_schema,
        )
        merge_sec_sql = f"""
        MERGE `{self.project}.equity_core.dim_security` T
        USING `{staging_sec}` S
        ON T.security_id = S.security_id
        WHEN MATCHED THEN UPDATE SET
          ticker = S.ticker,
          company_name = COALESCE(S.company_name, T.company_name),
          market = S.market,
          exchange = S.exchange,
          currency = S.currency,
          canonical_sector = S.canonical_sector,
          native_sector = S.native_sector,
          native_macro_sector = S.native_macro_sector,
          analysis_template = S.analysis_template,
          seed_cap_tier = S.seed_cap_tier,
          primary_cik = COALESCE(S.primary_cik, T.primary_cik),
          cik_aliases = S.cik_aliases,
          is_smoke = S.is_smoke,
          is_active = S.is_active,
          updated_at = S.updated_at
        WHEN NOT MATCHED THEN INSERT ROW
        """
        self.client.query(merge_sec_sql, location=self.location).result()

        self._load_dataframe(
            dim_sector_map_df,
            f"{self.project}.equity_core.dim_sector_map",
            write_disposition="WRITE_TRUNCATE",
        )

    def merge_financials(self, financials_df: pd.DataFrame) -> int:
        """Deduped staging load + accumulate-only priority-aware MERGE into fact_financials_canonical.

        Guarantees zero duplicate-key MERGE errors and preserves older India .NS
        periods forever even as Yahoo Finance's rolling 4-5 year window advances.
        """
        if financials_df.empty:
            return 0

        df = financials_df.copy()
        df["period_end_date"] = pd.to_datetime(df["period_end_date"]).dt.date
        df["filing_date"] = pd.to_datetime(df["filing_date"], errors="coerce").dt.date
        df["fiscal_year"] = pd.to_numeric(df["fiscal_year"], errors="coerce").astype("Int64")
        df["source_priority"] = pd.to_numeric(df["source_priority"], errors="coerce").astype("Int64")
        df["is_decumulated"] = df["is_decumulated"].astype(bool)

        float_cols = [
            c
            for c in CANONICAL_FINANCIAL_COLUMNS
            if c
            not in {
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
                "ingested_at",
            }
        ]
        for col in float_cols:
            df[col] = pd.to_numeric(df[col], errors="coerce").astype(float)

        # Deduplicate strictly on primary key before staging to prevent BigQuery MERGE cardinality errors
        df = df.sort_values(
            by=["security_id", "period_end_date", "period_type", "source_priority", "filing_date"],
            ascending=[True, True, True, True, False],
        ).drop_duplicates(
            subset=["security_id", "period_end_date", "period_type"],
            keep="first",
        )

        staging_table = f"{self.project}.equity_raw.staging_financials"
        target_table = f"{self.project}.equity_core.fact_financials_canonical"
        target_schema = self.client.get_table(target_table).schema

        loaded = self._load_dataframe(
            df[CANONICAL_FINANCIAL_COLUMNS],
            staging_table,
            write_disposition="WRITE_TRUNCATE",
            schema=target_schema,
        )

        update_cols = [
            c
            for c in CANONICAL_FINANCIAL_COLUMNS
            if c not in {"security_id", "period_end_date", "period_type"}
        ]
        set_clause = ",\n          ".join(f"{c} = S.{c}" for c in update_cols)
        # Priority-aware accumulate-only MERGE: never delete history, never downgrade priority-1 rows
        merge_sql = f"""
        MERGE `{target_table}` T
        USING `{staging_table}` S
        ON T.security_id = S.security_id
           AND T.period_end_date = S.period_end_date
           AND T.period_type = S.period_type
        WHEN MATCHED AND S.source_priority <= T.source_priority THEN
          UPDATE SET
          {set_clause}
        WHEN NOT MATCHED THEN
          INSERT ({", ".join(CANONICAL_FINANCIAL_COLUMNS)})
          VALUES ({", ".join(f"S.{c}" for c in CANONICAL_FINANCIAL_COLUMNS)})
        """
        self.client.query(merge_sql, location=self.location).result()
        return loaded

    def merge_market_daily(self, market_df: pd.DataFrame) -> int:
        """Deduped staging load + idempotent MERGE into fact_market_daily."""
        if market_df.empty:
            return 0
        df = market_df.copy()
        df["trade_date"] = pd.to_datetime(df["trade_date"]).dt.date
        df = df.drop_duplicates(subset=["security_id", "trade_date"], keep="last")

        staging_table = f"{self.project}.equity_raw.staging_market_daily"
        target_table = f"{self.project}.equity_core.fact_market_daily"
        target_schema = self.client.get_table(target_table).schema
        loaded = self._load_dataframe(
            df[MARKET_DAILY_COLUMNS],
            staging_table,
            write_disposition="WRITE_TRUNCATE",
            schema=target_schema,
        )

        update_cols = [c for c in MARKET_DAILY_COLUMNS if c not in {"security_id", "trade_date"}]
        set_clause = ",\n          ".join(f"{c} = S.{c}" for c in update_cols)
        merge_sql = f"""
        MERGE `{target_table}` T
        USING `{staging_table}` S
        ON T.security_id = S.security_id AND T.trade_date = S.trade_date
        WHEN MATCHED THEN UPDATE SET
          {set_clause}
        WHEN NOT MATCHED THEN
          INSERT ({", ".join(MARKET_DAILY_COLUMNS)})
          VALUES ({", ".join(f"S.{c}" for c in MARKET_DAILY_COLUMNS)})
        """
        self.client.query(merge_sql, location=self.location).result()
        return loaded

    def merge_macro_benchmarks(self, macro_df: pd.DataFrame) -> int:
        """Deduped staging load + idempotent MERGE into fact_macro_benchmarks."""
        if macro_df.empty:
            return 0
        df = macro_df.copy()
        df["obs_date"] = pd.to_datetime(df["obs_date"]).dt.date
        df = df.drop_duplicates(subset=["series_id", "obs_date"], keep="last")

        staging_table = f"{self.project}.equity_raw.staging_macro_benchmarks"
        target_table = f"{self.project}.equity_core.fact_macro_benchmarks"
        target_schema = self.client.get_table(target_table).schema
        loaded = self._load_dataframe(
            df[MACRO_COLUMNS],
            staging_table,
            write_disposition="WRITE_TRUNCATE",
            schema=target_schema,
        )

        merge_sql = f"""
        MERGE `{target_table}` T
        USING `{staging_table}` S
        ON T.series_id = S.series_id AND T.obs_date = S.obs_date
        WHEN MATCHED THEN UPDATE SET
          value = S.value,
          unit = S.unit,
          frequency = S.frequency,
          ingested_at = S.ingested_at
        WHEN NOT MATCHED THEN
          INSERT ({", ".join(MACRO_COLUMNS)})
          VALUES ({", ".join(f"S.{c}" for c in MACRO_COLUMNS)})
        """
        self.client.query(merge_sql, location=self.location).result()
        return loaded

    def merge_market_beta(self, beta_df: pd.DataFrame) -> int:
        """Deduped staging load + idempotent MERGE into fact_market_beta."""
        if beta_df.empty:
            return 0
        df = beta_df.copy()
        df["as_of_date"] = pd.to_datetime(df["as_of_date"]).dt.date
        df["obs_weeks"] = pd.to_numeric(df["obs_weeks"], errors="coerce").astype("Int64")
        df = df.drop_duplicates(subset=["security_id", "as_of_date"], keep="last")

        staging_table = f"{self.project}.equity_raw.staging_market_beta"
        target_table = f"{self.project}.equity_core.fact_market_beta"
        target_schema = self.client.get_table(target_table).schema
        loaded = self._load_dataframe(
            df[BETA_COLUMNS],
            staging_table,
            write_disposition="WRITE_TRUNCATE",
            schema=target_schema,
        )

        merge_sql = f"""
        MERGE `{target_table}` T
        USING `{staging_table}` S
        ON T.security_id = S.security_id AND T.as_of_date = S.as_of_date
        WHEN MATCHED THEN UPDATE SET
          benchmark_symbol = S.benchmark_symbol,
          beta_raw = S.beta_raw,
          beta_blume = S.beta_blume,
          obs_weeks = S.obs_weeks,
          r_squared = S.r_squared,
          ingested_at = S.ingested_at
        WHEN NOT MATCHED THEN
          INSERT ({", ".join(BETA_COLUMNS)})
          VALUES ({", ".join(f"S.{c}" for c in BETA_COLUMNS)})
        """
        self.client.query(merge_sql, location=self.location).result()
        return loaded

    def append_dq_audit(self, dq_df: pd.DataFrame) -> int:
        """Append automated DQ gate results into equity_raw.dq_audit_results."""
        if dq_df.empty:
            return 0
        df = dq_df.copy()
        df["period_end_date"] = pd.to_datetime(df["period_end_date"], errors="coerce").dt.date
        df["observed_value"] = pd.to_numeric(df["observed_value"], errors="coerce").astype(float)
        df["threshold"] = pd.to_numeric(df["threshold"], errors="coerce").astype(float)
        df["passed"] = df["passed"].astype(bool)

        target_table = f"{self.project}.equity_raw.dq_audit_results"
        target_schema = self.client.get_table(target_table).schema
        return self._load_dataframe(
            df[DQ_AUDIT_COLUMNS],
            target_table,
            write_disposition="WRITE_APPEND",
            schema=target_schema,
        )

    def log_etl_run(self, record: dict[str, Any]) -> None:
        """Append a run audit record to equity_raw.etl_run_log."""
        target_table = f"{self.project}.equity_raw.etl_run_log"
        target_schema = self.client.get_table(target_table).schema
        df = pd.DataFrame([record])
        self._load_dataframe(
            df,
            target_table,
            write_disposition="WRITE_APPEND",
            schema=target_schema,
        )

    def query_df(self, sql: str) -> pd.DataFrame:
        """Run a read-only SQL query and return a pandas DataFrame."""
        rendered = sql.replace("{project}", self.project)
        return self.client.query(rendered, location=self.location).to_dataframe(
            create_bqstorage_client=False
        )
