"""partition logs and spans by day

Converts ``logs`` (by ``ts``) and ``spans`` (by ``start_time``) into RANGE-partitioned tables with one
partition per UTC day plus a default partition. PostgreSQL only; on SQLite this is a no-op.

Because a partitioned table's primary key must contain the partition key, the PKs become
``(id, ts)`` and ``(span_id, start_time)``. The ORM still identifies rows by ``id`` / ``span_id``
(``logs.id`` comes from a sequence and stays unique; span ids are 64-bit random OTel ids and spans are
de-duplicated on ``(span_id, start_time)`` at ingest).

Existing rows are copied into the new layout in the same transaction. For very large tables an online
migration (attach the old table as a partition, backfill in batches) would be preferable; at this
project's data sizes a copy is simpler and atomic.

Revision ID: b3f1c2d4e5a6
Revises: 6ccd41f8ade8
"""
from datetime import UTC, datetime, timedelta
from typing import Sequence, Union

from alembic import op
from sqlalchemy import text

revision: str = "b3f1c2d4e5a6"
down_revision: Union[str, Sequence[str], None] = "6ccd41f8ade8"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

LOGS_COLS = """
    id BIGINT NOT NULL DEFAULT nextval('logs_id_seq'),
    ts TIMESTAMPTZ NOT NULL,
    service VARCHAR(64) NOT NULL,
    level VARCHAR(16) NOT NULL,
    message TEXT NOT NULL,
    logger VARCHAR(128),
    trace_id VARCHAR(32),
    span_id VARCHAR(16),
    exception TEXT,
    attributes JSONB NOT NULL,
    raw BOOLEAN NOT NULL,
    CONSTRAINT logs_pkey PRIMARY KEY (id, ts)
"""
SPANS_COLS = """
    span_id VARCHAR(16) NOT NULL,
    trace_id VARCHAR(32) NOT NULL,
    parent_span_id VARCHAR(16),
    service VARCHAR(64) NOT NULL,
    name VARCHAR(256) NOT NULL,
    kind VARCHAR(16) NOT NULL,
    start_time TIMESTAMPTZ NOT NULL,
    end_time TIMESTAMPTZ NOT NULL,
    duration_ms DOUBLE PRECISION NOT NULL,
    status_code VARCHAR(8) NOT NULL,
    http_status INTEGER,
    peer_service VARCHAR(64),
    attributes JSONB NOT NULL,
    CONSTRAINT spans_pkey PRIMARY KEY (span_id, start_time)
"""
TABLES = {
    "logs": ("ts", LOGS_COLS, [("ix_logs_service_ts", "(service, ts)"), ("ix_logs_trace", "(trace_id)")]),
    "spans": ("start_time", SPANS_COLS, [("ix_spans_service_start", "(service, start_time)"),
                                         ("ix_spans_trace", "(trace_id)")]),
}


def _day_bounds(day):
    lo = datetime(day.year, day.month, day.day, tzinfo=UTC)
    return lo.isoformat(), (lo + timedelta(days=1)).isoformat()


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    today = datetime.now(UTC).date()
    for table, (col, cols, indexes) in TABLES.items():
        op.execute(f"ALTER TABLE {table} RENAME TO {table}_unpartitioned")
        op.execute(f"ALTER INDEX {table}_pkey RENAME TO {table}_unpartitioned_pkey")
        for name, _ in indexes:
            op.execute(f"ALTER INDEX {name} RENAME TO {name}_unpartitioned")
        op.execute(f"CREATE TABLE {table} ({cols}) PARTITION BY RANGE ({col})")
        for name, expr in indexes:
            op.execute(f"CREATE INDEX {name} ON {table} {expr}")
        op.execute(f"CREATE TABLE {table}_default PARTITION OF {table} DEFAULT")
        days = bind.execute(text(f"SELECT DISTINCT ({col} AT TIME ZONE 'UTC')::date FROM {table}_unpartitioned")).scalars()
        wanted = set(days) | {today + timedelta(days=i) for i in range(-1, 4)}
        for day in sorted(wanted):
            lo, hi = _day_bounds(day)
            op.execute(f"CREATE TABLE {table}_p{day:%Y%m%d} PARTITION OF {table} FOR VALUES FROM ('{lo}') TO ('{hi}')")
        op.execute(f"INSERT INTO {table} SELECT * FROM {table}_unpartitioned")
        if table == "logs":
            op.execute("ALTER SEQUENCE logs_id_seq OWNED BY logs.id")
        op.execute(f"DROP TABLE {table}_unpartitioned")


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    for table, (col, cols, indexes) in TABLES.items():
        op.execute(f"ALTER TABLE {table} RENAME TO {table}_partitioned")
        op.execute(f"ALTER INDEX {table}_pkey RENAME TO {table}_partitioned_pkey")
        for name, _ in indexes:
            op.execute(f"ALTER INDEX {name} RENAME TO {name}_partitioned")
        pk = "PRIMARY KEY (id)" if table == "logs" else "PRIMARY KEY (span_id)"
        flat = cols.replace(cols[cols.index("CONSTRAINT"):], f"CONSTRAINT {table}_pkey {pk}\n")
        op.execute(f"CREATE TABLE {table} ({flat})")
        for name, expr in indexes:
            op.execute(f"CREATE INDEX {name} ON {table} {expr}")
        if table == "spans":  # (span_id, start_time) may repeat a span_id; keep the earliest
            op.execute("INSERT INTO spans SELECT DISTINCT ON (span_id) * FROM spans_partitioned "
                       "ORDER BY span_id, start_time")
        else:
            op.execute(f"INSERT INTO {table} SELECT * FROM {table}_partitioned")
            op.execute("ALTER SEQUENCE logs_id_seq OWNED BY logs.id")
        op.execute(f"DROP TABLE {table}_partitioned CASCADE")
