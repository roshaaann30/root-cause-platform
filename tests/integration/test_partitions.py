"""Daily partitioning of logs/spans on PostgreSQL: routing, boundaries, default-partition rescue,
retention, pruning and ORM access by id."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import insert, select, text

from rcp import partitions
from rcp.models import LogRecord, Span

pytestmark = pytest.mark.postgres


def _log(ts: datetime, msg: str = "m") -> dict:
    return {"ts": ts, "service": "svc", "level": "INFO", "message": msg, "attributes": {}, "raw": False}


def _partition_of(db, log_id: int) -> str:
    return db.scalar(text("SELECT tableoid::regclass::text FROM logs WHERE id = :i"), {"i": log_id})


def test_rows_route_to_their_utc_day_including_midnight_boundaries(db):
    day = date(2031, 3, 14)
    partitions.ensure_partitions(db, day - timedelta(days=1), day + timedelta(days=1))
    midnight = datetime(2031, 3, 14, tzinfo=UTC)
    ids = {}
    for label, ts in {
        "before": midnight - timedelta(microseconds=1),
        "at": midnight,
        "end": midnight + timedelta(days=1) - timedelta(microseconds=1),
        "ist": datetime(2031, 3, 14, 3, 0, tzinfo=UTC).astimezone(),
    }.items():
        ids[label] = db.execute(
            insert(LogRecord).values(**_log(ts, label)).returning(LogRecord.id)
        ).scalar_one()
    db.commit()
    assert _partition_of(db, ids["before"]) == "logs_p20310313"
    assert _partition_of(db, ids["at"]) == "logs_p20310314"  # lower bound inclusive
    assert _partition_of(db, ids["end"]) == "logs_p20310314"  # upper bound exclusive
    assert _partition_of(db, ids["ist"]) == "logs_p20310314"  # partitioning is by UTC, not session zone
    assert db.get(LogRecord, ids["at"]).message == "at"  # ORM identity by id still works


def test_rows_without_a_partition_go_to_default_and_are_moved_when_it_is_created(db):
    far = datetime(2040, 1, 2, 12, tzinfo=UTC)
    lid = db.execute(insert(LogRecord).values(**_log(far, "stranded")).returning(LogRecord.id)).scalar_one()
    db.commit()
    assert _partition_of(db, lid) == "logs_default"
    created = partitions.ensure_partitions(db, far.date(), far.date(), ("logs",))
    db.commit()
    assert created == ["logs_p20400102"]
    assert _partition_of(db, lid) == "logs_p20400102"
    assert db.scalar(text("SELECT count(*) FROM logs WHERE id = :i"), {"i": lid}) == 1  # moved, not copied
    assert partitions.ensure_partitions(db, far.date(), far.date(), ("logs",)) == []  # idempotent


def test_retention_drops_whole_old_partitions_and_keeps_recent_ones(db):
    today = date(2032, 6, 30)
    old, recent = today - timedelta(days=40), today - timedelta(days=2)
    partitions.ensure_partitions(db, old, old)
    partitions.ensure_partitions(db, recent, recent)
    db.execute(
        insert(LogRecord),
        [
            _log(datetime(old.year, old.month, old.day, 5, tzinfo=UTC), "old"),
            _log(datetime(recent.year, recent.month, recent.day, 5, tzinfo=UTC), "recent"),
        ],
    )
    db.execute(insert(LogRecord).values(**_log(datetime(2001, 1, 1, tzinfo=UTC), "ancient-default")))
    db.commit()
    dropped = partitions.drop_expired(db, retain_days=30, today=today)
    db.commit()
    assert f"logs_p{old:%Y%m%d}" in dropped and f"spans_p{old:%Y%m%d}" in dropped
    msgs = set(db.scalars(select(LogRecord.message)))
    assert "recent" in msgs and "old" not in msgs and "ancient-default" not in msgs


def test_time_window_queries_are_pruned_to_one_partition(db):
    day = date(2033, 1, 10)
    partitions.ensure_partitions(db, day - timedelta(days=3), day + timedelta(days=3))
    db.commit()
    lo = datetime(2033, 1, 10, 1, tzinfo=UTC)
    plan = "\n".join(
        r[0]
        for r in db.execute(
            text("EXPLAIN SELECT * FROM logs WHERE service = 'svc' AND ts BETWEEN :lo AND :hi"),
            {"lo": lo, "hi": lo + timedelta(minutes=5)},
        )
    )
    scanned = {p for p in partitions.existing_partitions(db, "logs") if p in plan}
    assert scanned == {"logs_p20330110"}, plan


def test_spans_dedupe_on_span_id_and_start_time(db):
    from services.ingestion.pipeline import _ensure_partitions_for, _insert_ignore

    t0 = datetime(2034, 2, 3, 4, 5, tzinfo=UTC)
    row = {
        "span_id": "abcd1234abcd1234",
        "trace_id": "t" * 32,
        "parent_span_id": None,
        "service": "svc",
        "name": "GET /",
        "kind": "SERVER",
        "start_time": t0,
        "end_time": t0 + timedelta(milliseconds=5),
        "duration_ms": 5.0,
        "status_code": "OK",
        "http_status": 200,
        "peer_service": None,
        "attributes": {},
    }
    _ensure_partitions_for(db, [t0])
    _insert_ignore(db, Span, [row, dict(row)], ["span_id", "start_time"])
    _insert_ignore(db, Span, [dict(row)], ["span_id", "start_time"])  # re-ingesting the same file
    db.commit()
    assert db.scalar(select(text("count(*)")).select_from(Span).where(Span.span_id == row["span_id"])) == 1
    assert (
        db.scalar(
            text("SELECT tableoid::regclass::text FROM spans WHERE span_id = :s"), {"s": row["span_id"]}
        )
        == "spans_p20340203"
    )


def test_maintain_creates_upcoming_partitions_and_reports_stats(db):
    today = date(2035, 5, 5)
    out = partitions.maintain(db, days_ahead=2, retain_days=30, today=today)
    db.commit()
    assert {"logs_p20350504", "logs_p20350505", "logs_p20350507", "spans_p20350507"} <= set(out["created"])
    names = {s.partition for s in partitions.stats(db)}
    assert "logs_p20350506" in names and "logs_default" in names
