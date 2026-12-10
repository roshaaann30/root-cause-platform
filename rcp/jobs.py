"""Durable PostgreSQL-backed job queue.

State machine::

    queued ──claim──► running ──complete──► completed
       ▲                 │  │
       │                 │  └──fail (attempts exhausted / not retryable)──► failed
       │                 └──fail (retryable) / lease expired──► retrying ──(run_after reached)──claim──► running
       └── enqueue (idempotency key de-duplicates active jobs)

Guarantees
----------
* **Durability**: a job is a row committed before the API responds; nothing lives in process memory.
* **Exclusive claiming**: ``SELECT ... FOR UPDATE SKIP LOCKED`` (PostgreSQL) so concurrent workers never
  claim the same job; on SQLite a compare-and-set ``UPDATE ... WHERE status IN (...)`` gives the same
  exclusivity for single-node tests.
* **Leases**: a claimed job carries ``lease_owner`` + ``lease_expires_at``; the worker heartbeats to
  extend it. If the worker dies, the lease expires and ``reap_expired`` returns the job to
  ``retrying`` (or ``failed`` when attempts are exhausted).
* **Fencing**: ``complete``/``fail``/``heartbeat`` only take effect while the caller still owns the
  lease, so a worker that was presumed dead cannot overwrite the outcome of its replacement.
* **Retries**: exponential backoff with full jitter, capped; every failure is kept in ``error_history``.
* **Idempotency**: a partial unique index allows one *active* job per ``idempotency_key``. Handlers
  must also be idempotent (at-least-once delivery), see ``services/worker.py``.
"""

from __future__ import annotations

import random
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from rcp.models import ACTIVE_JOB_STATES, Job

CLAIMABLE = ("queued", "retrying")
BACKOFF_BASE_S = 2.0
BACKOFF_CAP_S = 300.0


def now() -> datetime:
    return datetime.now(UTC)


def backoff_seconds(
    attempt: int, base: float = BACKOFF_BASE_S, cap: float = BACKOFF_CAP_S, rng: random.Random | None = None
) -> float:
    """Full-jitter exponential backoff: uniform(0, min(cap, base * 2^(attempt-1)))."""
    ceiling = min(cap, base * (2 ** max(0, attempt - 1)))
    return (rng or random).uniform(ceiling / 2, ceiling)  # at least half the ceiling: avoids hot retry loops


@dataclass
class Enqueued:
    job: Job
    created: bool


def enqueue(
    session: Session,
    kind: str,
    payload: dict[str, Any],
    *,
    idempotency_key: str | None = None,
    max_attempts: int = 3,
    priority: int = 0,
    requested_by_user_id: int | None = None,
    delay_s: float = 0.0,
) -> Enqueued:
    """Insert a job in the caller's transaction. If an *active* job with the same key exists, return
    it instead (``created=False``). The caller commits."""
    if idempotency_key:
        existing = session.scalar(
            select(Job).where(Job.idempotency_key == idempotency_key, Job.status.in_(ACTIVE_JOB_STATES))
        )
        if existing is not None:
            return Enqueued(existing, False)
    job = Job(
        kind=kind,
        payload=payload,
        idempotency_key=idempotency_key,
        max_attempts=max_attempts,
        priority=priority,
        requested_by_user_id=requested_by_user_id,
        status="queued",
        attempts=0,
        run_after=now() + timedelta(seconds=delay_s),
        error_history=[],
    )
    try:
        with session.begin_nested():  # SAVEPOINT: a concurrent duplicate only rolls back this insert
            session.add(job)
            session.flush()
    except IntegrityError:
        existing = session.scalar(
            select(Job).where(Job.idempotency_key == idempotency_key, Job.status.in_(ACTIVE_JOB_STATES))
        )
        if existing is None:  # pragma: no cover - the other job finished between insert and select
            raise
        return Enqueued(existing, False)
    return Enqueued(job, True)


def claim(session: Session, worker_id: str, lease_s: float, kinds: list[str] | None = None) -> Job | None:
    """Atomically claim the next runnable job (commits). Returns None if nothing is runnable."""
    q = (
        select(Job.id)
        .where(Job.status.in_(CLAIMABLE), Job.run_after <= now())
        .order_by(Job.priority.desc(), Job.run_after, Job.id)
        .limit(1)
    )
    if kinds:
        q = q.where(Job.kind.in_(kinds))
    pg = session.get_bind().dialect.name == "postgresql"
    for _ in range(5):
        job_id = session.scalar(q.with_for_update(skip_locked=True) if pg else q)
        if job_id is None:
            session.commit()
            return None
        t = now()
        res = session.execute(
            update(Job)
            .where(Job.id == job_id, Job.status.in_(CLAIMABLE))
            .values(
                status="running",
                attempts=Job.attempts + 1,
                lease_owner=worker_id,
                lease_expires_at=t + timedelta(seconds=lease_s),
                started_at=func.coalesce(Job.started_at, t),
            )
            .execution_options(synchronize_session=False)
        )
        session.commit()
        if getattr(res, "rowcount", 0) == 1:
            return session.get(Job, job_id, populate_existing=True)
        # lost a compare-and-set race (SQLite path): try the next candidate
    return None


def heartbeat(session: Session, job_id: int, worker_id: str, lease_s: float) -> bool:
    res = session.execute(
        update(Job)
        .where(Job.id == job_id, Job.lease_owner == worker_id, Job.status == "running")
        .values(lease_expires_at=now() + timedelta(seconds=lease_s))
        .execution_options(synchronize_session=False)
    )
    session.commit()
    return getattr(res, "rowcount", 0) == 1


def complete(session: Session, job_id: int, worker_id: str, result: dict[str, Any] | None = None) -> bool:
    """Mark done. Returns False if the lease was lost (another worker owns the job now)."""
    res = session.execute(
        update(Job)
        .where(Job.id == job_id, Job.lease_owner == worker_id, Job.status == "running")
        .values(
            status="completed",
            finished_at=now(),
            lease_owner=None,
            lease_expires_at=None,
            result=result or {},
            last_error=None,
        )
        .execution_options(synchronize_session=False)
    )
    session.commit()
    return getattr(res, "rowcount", 0) == 1


def fail(session: Session, job_id: int, worker_id: str, error: str, *, retryable: bool = True) -> str | None:
    """Record a failure. Returns the new status ('retrying' | 'failed'), or None if the lease was lost."""
    job = session.scalar(select(Job).where(Job.id == job_id).with_for_update())
    if job is None or job.lease_owner != worker_id or job.status != "running":
        session.rollback()
        return None
    _record_failure(job, error, worker_id, retryable)
    session.commit()
    return job.status


def _record_failure(job: Job, error: str, worker: str | None, retryable: bool) -> None:
    t = now()
    job.error_history = [
        *(job.error_history or []),
        {"attempt": job.attempts, "at": t.isoformat(), "worker": worker, "error": error[:2000]},
    ][-20:]
    job.last_error = error[:4000]
    job.lease_owner, job.lease_expires_at = None, None
    if retryable and job.attempts < job.max_attempts:
        job.status = "retrying"
        job.run_after = t + timedelta(seconds=backoff_seconds(job.attempts))
    else:
        job.status, job.finished_at = "failed", t


def reap_expired(session: Session, limit: int = 100) -> list[tuple[int, str]]:
    """Return jobs whose lease expired (crashed / partitioned worker) to retrying or failed. Commits."""
    q = select(Job).where(Job.status == "running", Job.lease_expires_at < now()).order_by(Job.id).limit(limit)
    if session.get_bind().dialect.name == "postgresql":
        q = q.with_for_update(skip_locked=True)
    out = []
    for job in session.scalars(q).all():
        _record_failure(job, f"lease expired (worker {job.lease_owner} presumed dead)", job.lease_owner, True)
        out.append((job.id, job.status))
    session.commit()
    return out


def cancel(session: Session, job_id: int) -> bool:
    res = session.execute(
        update(Job)
        .where(Job.id == job_id, Job.status.in_(CLAIMABLE))
        .values(status="cancelled", finished_at=now())
        .execution_options(synchronize_session=False)
    )
    session.commit()
    return getattr(res, "rowcount", 0) == 1


def queue_depth(session: Session) -> dict[str, int]:
    rows = session.execute(select(Job.status, func.count()).group_by(Job.status)).all()
    return {str(s): int(n) for s, n in rows}
