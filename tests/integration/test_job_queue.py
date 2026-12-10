"""Durable job queue: exclusivity, leases, crash recovery, retries, idempotency, fencing."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, update

from rcp import jobs
from rcp.config import REPO_ROOT, get_settings
from rcp.db import SessionLocal
from rcp.models import Incident, Investigation, Job
from services.worker import PermanentJobError, Worker


@pytest.fixture
def q(db):
    db.execute(
        update(Job).where(Job.status.in_(["queued", "retrying", "running"])).values(status="cancelled")
    )
    db.commit()
    return db


def _job(session, job_id) -> Job:
    session.expire_all()
    j = session.get(Job, job_id)
    assert j is not None
    return j


def test_enqueue_is_idempotent_for_active_jobs(q):
    a = jobs.enqueue(q, "diagnostic.sleep", {"seconds": 0}, idempotency_key="k1")
    q.commit()
    b = jobs.enqueue(q, "diagnostic.sleep", {"seconds": 0}, idempotency_key="k1")
    q.commit()
    assert a.created and not b.created and a.job.id == b.job.id
    w = Worker(worker_id="w-idem", lease_s=30)
    assert w.run_once()
    assert _job(q, a.job.id).status == "completed"
    c = jobs.enqueue(q, "diagnostic.sleep", {"seconds": 0}, idempotency_key="k1")  # finished jobs don't block
    q.commit()
    assert c.created and c.job.id != a.job.id


def test_complete_records_result_and_timestamps(q):
    j = jobs.enqueue(q, "diagnostic.sleep", {"seconds": 0.01}).job
    q.commit()
    assert Worker(worker_id="w1", lease_s=30).run_once()
    done = _job(q, j.id)
    assert done.status == "completed" and done.attempts == 1 and done.result["slept"] == 0.01
    assert done.started_at is not None and done.finished_at is not None and done.lease_owner is None


def test_retry_with_backoff_then_success(q):
    j = jobs.enqueue(q, "diagnostic.sleep", {"seconds": 0, "fail_times": 1}, max_attempts=3).job
    q.commit()
    w = Worker(worker_id="w-retry", lease_s=30)
    assert w.run_once()
    failed_once = _job(q, j.id)
    assert failed_once.status == "retrying" and failed_once.attempts == 1
    run_after = failed_once.run_after.replace(tzinfo=failed_once.run_after.tzinfo or UTC)  # SQLite drops tz
    assert run_after > datetime.now(UTC)  # backoff: not runnable yet
    assert "diagnostic failure on attempt 1" in failed_once.error_history[0]["error"]
    assert not w.run_once()  # nothing runnable during backoff
    q.execute(update(Job).where(Job.id == j.id).values(run_after=datetime.now(UTC) - timedelta(seconds=1)))
    q.commit()
    assert w.run_once()
    assert _job(q, j.id).status == "completed" and _job(q, j.id).attempts == 2


def test_permanently_failed_after_max_attempts(q):
    j = jobs.enqueue(q, "diagnostic.sleep", {"seconds": 0, "fail_times": 99}, max_attempts=2).job
    q.commit()
    w = Worker(worker_id="w-fail", lease_s=30)
    for _ in range(2):
        q.execute(
            update(Job).where(Job.id == j.id).values(run_after=datetime.now(UTC) - timedelta(seconds=1))
        )
        q.commit()
        assert w.run_once()
    final = _job(q, j.id)
    assert final.status == "failed" and final.attempts == 2 and len(final.error_history) == 2
    assert final.finished_at is not None


def test_non_retryable_errors_fail_immediately(q):
    j = jobs.enqueue(q, "no-such-kind", {}, max_attempts=5).job
    q.commit()
    Worker(worker_id="w-perm", lease_s=30).run_once()
    assert _job(q, j.id).status == "failed" and _job(q, j.id).attempts == 1
    assert issubclass(PermanentJobError, Exception)


def test_backoff_is_exponential_jittered_and_capped():
    import random

    rng = random.Random(0)
    for attempt, ceiling in [(1, 2), (2, 4), (3, 8), (10, 300)]:
        for _ in range(50):
            assert ceiling / 2 <= jobs.backoff_seconds(attempt, rng=rng) <= ceiling


def test_expired_lease_is_reaped_and_fencing_blocks_the_old_worker(q):
    j = jobs.enqueue(q, "diagnostic.sleep", {"seconds": 0}).job
    q.commit()
    claimed = jobs.claim(q, "dead-worker", lease_s=0.2)
    assert claimed is not None and claimed.id == j.id
    time.sleep(0.4)
    assert (j.id, "retrying") in jobs.reap_expired(q)
    q.execute(update(Job).where(Job.id == j.id).values(run_after=datetime.now(UTC)))
    q.commit()
    again = jobs.claim(q, "new-worker", lease_s=30)
    assert again is not None and again.attempts == 2 and again.lease_owner == "new-worker"
    # the presumed-dead worker comes back: it can no longer heartbeat, complete or fail the job
    assert not jobs.heartbeat(q, j.id, "dead-worker", 30)
    assert not jobs.complete(q, j.id, "dead-worker", {"stale": True})
    assert jobs.fail(q, j.id, "dead-worker", "late error") is None
    assert jobs.complete(q, j.id, "new-worker", {"ok": True})
    assert _job(q, j.id).result == {"ok": True}


def test_heartbeat_keeps_a_long_job_alive(q):
    j = jobs.enqueue(q, "diagnostic.sleep", {"seconds": 1.5}).job
    q.commit()
    w = Worker(worker_id="w-hb", lease_s=0.6, heartbeat_s=0.15, reap_every_s=0.1)
    reaper_hits = []

    def reaper():
        end = time.monotonic() + 1.4
        while time.monotonic() < end:
            with SessionLocal() as s:
                reaper_hits.extend(jobs.reap_expired(s))
            time.sleep(0.1)

    t = threading.Thread(target=reaper)
    t.start()
    assert w.run_once()
    t.join()
    assert reaper_hits == [] and _job(q, j.id).status == "completed"


@pytest.mark.postgres
def test_concurrent_workers_claim_each_job_exactly_once(q):
    ids = []
    for i in range(60):
        ids.append(jobs.enqueue(q, "diagnostic.sleep", {"seconds": 0, "n": i}).job.id)
    q.commit()
    claimed: list[tuple[str, int]] = []
    lock = threading.Lock()

    def worker(name: str):
        with SessionLocal() as s:
            while True:
                job = jobs.claim(s, name, lease_s=30, kinds=["diagnostic.sleep"])
                if job is None:
                    return
                with lock:
                    claimed.append((name, job.id))
                jobs.complete(s, job.id, name)

    threads = [threading.Thread(target=worker, args=(f"w{i}",)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    got = [jid for _, jid in claimed]
    assert sorted(got) == sorted(ids), "every job claimed exactly once"
    assert len({w for w, _ in claimed}) > 1, "work was actually spread across workers"
    q.expire_all()
    assert set(q.scalars(select(Job.status).where(Job.id.in_(ids)))) == {"completed"}


@pytest.mark.postgres
def test_concurrent_duplicate_submissions_create_one_job(q):
    results = []
    barrier = threading.Barrier(6)

    def submit():
        with SessionLocal() as s:
            barrier.wait()
            r = jobs.enqueue(s, "diagnostic.sleep", {"seconds": 0}, idempotency_key="race-key")
            s.commit()
            results.append((r.created, r.job.id))

    threads = [threading.Thread(target=submit) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sum(c for c, _ in results) == 1 and len({i for _, i in results}) == 1


def _spawn_worker(lease: float) -> subprocess.Popen:
    env = {**os.environ, "PYTHONPATH": str(REPO_ROOT)}
    return subprocess.Popen(
        [
            sys.executable,
            "-m",
            "rcp.cli",
            "worker",
            "--kinds",
            "diagnostic.sleep",
            "--lease",
            str(lease),
            "--poll",
            "0.1",
        ],
        cwd=REPO_ROOT,
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )


def test_worker_process_killed_mid_job_is_recovered_by_another_worker(q):
    """SIGKILL a real worker process while it runs a job; a new worker reaps the lease and finishes it."""
    j = jobs.enqueue(q, "diagnostic.sleep", {"seconds": 60, "seconds_on_retry": 0.1}, max_attempts=3).job
    q.commit()
    first = _spawn_worker(lease=1.5)
    try:
        deadline = time.monotonic() + 30
        while _job(q, j.id).status != "running":
            assert time.monotonic() < deadline, (
                first.stderr.read().decode()[-2000:] if first.poll() else "not claimed"
            )
            time.sleep(0.1)
        first.send_signal(signal.SIGKILL)
        first.wait(10)
    finally:
        if first.poll() is None:
            first.kill()
    assert _job(q, j.id).status == "running"  # orphaned: its worker is gone
    second = _spawn_worker(lease=5)
    try:
        deadline = time.monotonic() + 45
        while _job(q, j.id).status != "completed":
            if _job(q, j.id).status == "retrying":  # skip the backoff wait in the test
                q.execute(
                    update(Job)
                    .where(Job.id == j.id, Job.status == "retrying")
                    .values(run_after=datetime.now(UTC))
                )
                q.commit()
            assert time.monotonic() < deadline, f"not recovered: {_job(q, j.id).status}"
            time.sleep(0.2)
    finally:
        second.send_signal(signal.SIGTERM)
        second.wait(15)
    done = _job(q, j.id)
    assert done.attempts == 2 and "lease expired" in done.error_history[0]["error"]
    assert second.returncode == 0  # graceful shutdown on SIGTERM


def test_investigation_survives_api_restart_and_runs_on_a_worker(client, auth, db):
    """The API only writes the job; a fresh process (simulated by dropping every cached engine/session)
    still finds it, and a worker completes the investigation."""
    from rcp.db import reset_caches

    inc = Incident(title="t", started_at=datetime.now(UTC), affected_services=["a"], summary={})
    db.add(inc)
    db.commit()
    r = client.post(f"/api/incidents/{inc.id}/investigate", headers=auth["reviewer"])
    assert r.status_code == 202, r.text
    dup = client.post(f"/api/incidents/{inc.id}/investigate", headers=auth["reviewer"]).json()
    assert dup["deduplicated"] and dup["investigation_id"] == r.json()["investigation_id"]
    assert db.scalar(select(Investigation).where(Investigation.incident_id == inc.id)) is not None
    assert len(db.scalars(select(Investigation).where(Investigation.incident_id == inc.id)).all()) == 1

    reset_caches()  # "restart": no in-process state survives
    get_settings.cache_clear()
    w = Worker(worker_id="after-restart", lease_s=60, kinds=["investigation"])
    assert w.run_once()
    db.expire_all()
    job = db.get(Job, r.json()["job_id"])
    inv = db.get(Investigation, r.json()["investigation_id"])
    assert job is not None and inv is not None
    assert job.status == "completed", job.error_history
    assert inv.status in ("completed", "failed")  # the agent ran to a terminal state either way
    assert client.get(f"/api/jobs/{job.id}", headers=auth["viewer"]).json()["status"] == "completed"
