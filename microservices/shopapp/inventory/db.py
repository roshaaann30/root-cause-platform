"""Inventory persistence: SQLite behind a bounded connection pool.

Each query is traced as a CLIENT span against the logical ``inventory-db`` dependency, so
the database shows up as its own node in the service dependency graph.
"""

from __future__ import annotations

import asyncio
import os
import sqlite3
import tempfile
import time
from pathlib import Path

from opentelemetry import trace
from opentelemetry.trace import SpanKind, Status, StatusCode

from ..common.chaos import FaultController


class PoolTimeoutError(RuntimeError):
    pass


class DatabaseConnectionError(RuntimeError):
    pass


class InventoryDB:
    def __init__(
        self,
        pool_size: int,
        acquire_timeout_s: float,
        query_ms: float,
        chaos: FaultController,
        path: str | None = None,
    ) -> None:
        if pool_size < 1:
            raise ValueError("db_pool_size must be >= 1")
        self.pool_size = pool_size
        self.acquire_timeout_s = acquire_timeout_s
        self.query_ms = query_ms
        self._sem = asyncio.Semaphore(pool_size)
        self._chaos = chaos
        state_dir = Path(os.environ.get("SHOPAPP_STATE_DIR", tempfile.gettempdir()))
        state_dir.mkdir(parents=True, exist_ok=True)
        self.path = path or str(state_dir / "inventory.db")
        self._tracer = trace.get_tracer("shopapp.inventory.db")
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.path, timeout=5, isolation_level=None, check_same_thread=False)

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("CREATE TABLE IF NOT EXISTS stock (sku TEXT PRIMARY KEY, qty INTEGER NOT NULL)")
            for i in range(1001, 1007):
                conn.execute("INSERT OR IGNORE INTO stock (sku, qty) VALUES (?, ?)", (f"SKU-{i}", 10_000_000))

    async def execute(self, statement: str, params: tuple = ()) -> list[tuple]:
        # Waiting for a pooled connection happens inside the inventory process, so it is not
        # part of the database client span.
        try:
            await asyncio.wait_for(self._sem.acquire(), timeout=self.acquire_timeout_s)
        except TimeoutError as exc:
            raise PoolTimeoutError(
                f"connection pool exhausted (size={self.pool_size}), "
                f"timed out after {self.acquire_timeout_s}s waiting for a connection"
            ) from exc
        with self._tracer.start_as_current_span(
            f"SQL {statement.split()[0]}", kind=SpanKind.CLIENT
        ) as span:
            span.set_attribute("peer.service", "inventory-db")
            span.set_attribute("db.system", "sqlite")
            span.set_attribute("db.statement", statement)
            try:
                if (f := self._chaos.active("db_connection_failure")) and f.fires():
                    await asyncio.sleep(float(f.params.get("connect_timeout_ms", 250)) / 1000)
                    span.set_status(Status(StatusCode.ERROR, "connection refused"))
                    raise DatabaseConnectionError(
                        "could not connect to inventory-db: connection refused (is the server running?)"
                    )
                return await asyncio.to_thread(self._run, statement, params)
            finally:
                self._sem.release()

    def _run(self, statement: str, params: tuple) -> list[tuple]:
        time.sleep(self.query_ms / 1000)  # network round trip to the database
        with self._connect() as conn:
            return conn.execute(statement, params).fetchall()
