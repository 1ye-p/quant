"""DuckDB backend implementation."""
from __future__ import annotations

import logging
import uuid
from typing import Any

import polars as pl

logger = logging.getLogger(__name__)


class DuckDBBackend:
    """DuckDB database backend."""

    def __init__(self, db_path: str = "data/catalog.duckdb", read_only: bool = False) -> None:
        import duckdb
        self._conn = duckdb.connect(db_path, read_only=read_only)
        logger.info("DuckDB backend connected: %s (read_only=%s)", db_path, read_only)

    def query(self, sql: str, params: list[Any] | None = None) -> pl.DataFrame:
        rel = self._conn.execute(sql, params or [])
        return rel.pl()

    def execute(self, sql: str, params: list[Any] | None = None) -> None:
        self._conn.execute(sql, params or [])

    def executemany(self, sql: str, rows: list[tuple]) -> None:
        self._conn.executemany(sql, rows)

    def upsert(
        self,
        table: str,
        columns: list[str],
        rows: "list[tuple] | pl.DataFrame",
        conflict_columns: list[str],
    ) -> None:
        """Insert or update rows on conflict (R3-P0: dual path).

        ``rows`` is either the legacy per-row tuple list (executemany path,
        semantics unchanged) or a ``polars.DataFrame`` whose columns match
        ``columns`` — the batch path registers the frame as Arrow and runs a
        single ``INSERT OR REPLACE INTO ... SELECT`` (~3 orders of magnitude
        faster on 1k+ row writes; R3-P0 equivalence gate: rows written are
        identical to the executemany path, values/types/column order).

        Batch-path duplicate-key semantics: DuckDB's single-statement
        INSERT OR REPLACE keeps an arbitrary (first-seen) row when the batch
        itself contains duplicate conflict keys, while executemany applies
        rows sequentially (last one wins). The batch path deduplicates on
        ``conflict_columns`` with keep="last" first, replicating the
        executemany result exactly.
        """
        if isinstance(rows, pl.DataFrame):
            self._upsert_arrow(table, columns, rows, conflict_columns)
            return
        cols = ", ".join(columns)
        placeholders = ", ".join(["?"] * len(columns))
        sql = f"INSERT OR REPLACE INTO {table} ({cols}) VALUES ({placeholders})"
        self._conn.executemany(sql, rows)

    def _upsert_arrow(
        self,
        table: str,
        columns: list[str],
        frame: pl.DataFrame,
        conflict_columns: list[str],
    ) -> None:
        if frame.is_empty():
            return
        # Same conflict-key dedup as sequential executemany (last wins).
        if conflict_columns:
            frame = frame.unique(subset=conflict_columns, keep="last")
        view = f"_cquant_upsert_{uuid.uuid4().hex}"
        cols = ", ".join(columns)
        try:
            self._conn.register(view, frame.select(columns).to_arrow())
            self._conn.execute(
                f"INSERT OR REPLACE INTO {table} ({cols}) "
                f"SELECT {cols} FROM {view}"
            )
        finally:
            try:
                self._conn.unregister(view)
            except Exception:  # pragma: no cover — unregister is best-effort
                logger.debug("upsert arrow view unregister failed for %s", view)

    def close(self) -> None:
        self._conn.close()
