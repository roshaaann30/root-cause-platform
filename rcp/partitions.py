"""Daily range partitioning of the high-volume telemetry tables (PostgreSQL only).

Why only ``logs`` and ``spans``: they are append-only, written in bulk, queried by time window, and
need retention. Every other table is small (thousands of rows) or relational, where partitioning
would add complexity without benefit.

Layout::

    logs   PARTITION BY RANGE (ts)          logs_p20261210, logs_p20261211, ..., logs_default
    spans  PARTITION BY RANGE (start_time)  spans_p20261210, ...,                spans_default

* Bounds are UTC days ``[00:00, 24:00)``; the upper bound is exclusive, so a row at exactly midnight
  belongs to the new day.
* ``ensure_partitions`` is called by ingestion for the exact day range of each batch, and by the
  periodic maintenance job for ``days_ahead`` future days. A ``*_default`` partition catches rows outside
  any created range (e.g. clock-skewed telemetry) so inserts never fail; if a day partition is later
  created for rows already sitting in the default partition, they are moved into it first.
* ``maintain`` drops whole partitions older than the retention window (instant, no VACUUM debt) and
  deletes expired rows from the default partition.
* Creation/attach/drop are serialized per table with a transaction-scoped advisory lock.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

from sqlalchemy import text
from sqlalchemy.orm import Session

PARTITIONED: dict[str, str] = {"logs": "ts", "spans": "start_time"}
_LOCK_BASE = 0x52435050  # "RCPP"
_NAME = re.compile(r"^(logs|spans)_p(\d{8})$")


def is_postgres(session: Session) -> bool:
    return session.get_bind().dialect.name == "postgresql"


def partition_name(table: str, day: date) -> str:
    return f"{table}_p{day:%Y%m%d}"


def _bounds(day: date) -> tuple[str, str]:
    lo = datetime(day.year, day.month, day.day, tzinfo=UTC)
    return lo.isoformat(), (lo + timedelta(days=1)).isoformat()


def _lock(session: Session, table: str) -> None:
    session.execute(
        text("SELECT pg_advisory_xact_lock(:k)"), {"k": _LOCK_BASE + list(PARTITIONED).index(table)}
    )


def existing_partitions(session: Session, table: str) -> dict[str, str]:
    """{partition_name: bound expression} for the table's attached partitions."""
    rows = session.execute(
        text(
            "SELECT c.relname, pg_get_expr(c.relpartbound, c.oid) FROM pg_inherits i "
            "JOIN pg_class c ON c.oid = i.inhrelid JOIN pg_class p ON p.oid = i.inhparent "
            "WHERE p.relname = :t ORDER BY c.relname"
        ),
        {"t": table},
    ).all()
    return {str(n): str(b) for n, b in rows}


def ensure_partitions(
    session: Session, start: date, end: date, tables: tuple[str, ...] | None = None
) -> list[str]:
    """Create daily partitions for every day in [start, end] (inclusive). Returns created names."""
    if not is_postgres(session):
        return []
    created: list[str] = []
    for table in tables or tuple(PARTITIONED):
        col = PARTITIONED[table]
        _lock(session, table)
        have = existing_partitions(session, table)
        day = start
        while day <= end:
            name = partition_name(table, day)
            if name not in have:
                lo, hi = _bounds(day)
                stranded = session.scalar(
                    text(f"SELECT count(*) FROM {table}_default WHERE {col} >= :lo AND {col} < :hi"),  # nosec B608 - fixed identifiers
                    {"lo": lo, "hi": hi},
                )
                if stranded:
                    # rows already landed in the default partition: move them into a new table, then
                    # attach it (attaching validates that the default no longer holds that range)
                    session.execute(
                        text(f"CREATE TABLE {name} (LIKE {table} INCLUDING DEFAULTS INCLUDING CONSTRAINTS)")
                    )
                    session.execute(
                        text(
                            f"WITH moved AS (DELETE FROM {table}_default WHERE {col} >= :lo AND {col} < :hi RETURNING *) "  # nosec B608
                            f"INSERT INTO {name} SELECT * FROM moved"
                        ),
                        {"lo": lo, "hi": hi},
                    )
                    session.execute(
                        text(
                            f"ALTER TABLE {table} ATTACH PARTITION {name} "
                            f"FOR VALUES FROM ('{lo}') TO ('{hi}')"
                        )
                    )
                else:
                    session.execute(
                        text(f"CREATE TABLE {name} PARTITION OF {table} FOR VALUES FROM ('{lo}') TO ('{hi}')")
                    )
                created.append(name)
            day += timedelta(days=1)
    return created


def drop_expired(session: Session, retain_days: int, today: date | None = None) -> list[str]:
    """Drop day partitions entirely older than the retention window; purge old default-partition rows."""
    if not is_postgres(session):
        return []
    today = today or datetime.now(UTC).date()
    cutoff = today - timedelta(days=retain_days)
    dropped: list[str] = []
    for table, col in PARTITIONED.items():
        _lock(session, table)
        for name in existing_partitions(session, table):
            m = _NAME.match(name)
            if m and datetime.strptime(m.group(2), "%Y%m%d").date() < cutoff:
                session.execute(text(f"ALTER TABLE {table} DETACH PARTITION {name}"))
                session.execute(text(f"DROP TABLE {name}"))
                dropped.append(name)
        session.execute(
            text(f"DELETE FROM {table}_default WHERE {col} < :c"),  # nosec B608 - fixed identifiers
            {"c": datetime(cutoff.year, cutoff.month, cutoff.day, tzinfo=UTC)},
        )
    return dropped


@dataclass
class PartitionStat:
    table: str
    partition: str
    rows_estimate: int
    bytes: int


def stats(session: Session) -> list[PartitionStat]:
    if not is_postgres(session):
        return []
    out = []
    for table in PARTITIONED:
        for name in existing_partitions(session, table):
            row = session.execute(
                text(
                    "SELECT greatest(c.reltuples, 0)::bigint, pg_total_relation_size(c.oid) FROM pg_class c "
                    "WHERE c.relname = :n"
                ),
                {"n": name},
            ).one()
            out.append(PartitionStat(table, name, int(row[0]), int(row[1])))
    return out


def maintain(
    session: Session, days_ahead: int, retain_days: int, today: date | None = None
) -> dict[str, list[str]]:
    today = today or datetime.now(UTC).date()
    created = ensure_partitions(session, today - timedelta(days=1), today + timedelta(days=days_ahead))
    dropped = drop_expired(session, retain_days, today)
    return {"created": created, "dropped": dropped}
