"""Background worker: claims jobs from the durable queue (``rcp/jobs.py``) and runs them.

Run with ``rcp worker`` (one process per container / systemd unit; scale by running more). Delivery is
at-least-once, so every handler is idempotent:

* ``investigation``: no-op if the investigation already completed; otherwise any patch left in
  ``proposed``/``verifying`` by an interrupted attempt is marked rejected and the investigation is
  re-run from the start (tools are read-only, so re-running is safe).
* ``verification``: appends a new ``VerificationRun``; re-running only adds evidence.
* ``diagnostic.sleep``: used by crash-recovery tests and smoke checks.

Shutdown: SIGTERM/SIGINT stop claiming and let the current job finish. A hard kill leaves the job's
lease to expire; any worker's reaper then returns it to the queue.
"""

from __future__ import annotations

import os
import signal
import socket
import threading
import time
import traceback
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select

from rcp import jobs
from rcp.config import get_settings
from rcp.db import SessionLocal
from rcp.logging import get_logger
from rcp.models import Investigation, InvestigationStep, Job, Patch, VerificationRun

log = get_logger("rcp.worker")


class PermanentJobError(Exception):
    """Raise from a handler for failures that retrying cannot fix (bad payload, missing rows)."""


Handler = Callable[[Job], dict[str, Any]]


# ------------------------------------------------------------------------------ handlers --
def handle_investigation(job: Job) -> dict[str, Any]:
    from services.investigation.agent import InvestigationRunner

    inv_id = int(job.payload["investigation_id"])
    with SessionLocal() as s:
        inv = s.get(Investigation, inv_id)
        if inv is None:
            raise PermanentJobError(f"investigation {inv_id} does not exist")
        if inv.status == "completed":
            return {"investigation_id": inv_id, "skipped": "already completed"}
        if job.attempts > 1:  # resume after a crash or failure: invalidate half-finished artifacts
            stale = s.scalars(
                select(Patch).where(
                    Patch.investigation_id == inv_id, Patch.status.in_(["proposed", "verifying"])
                )
            ).all()
            for p in stale:
                p.status = "rejected"
                s.add(
                    VerificationRun(
                        patch_id=p.id,
                        status="error",
                        sandbox="none",
                        duration_s=0.0,
                        verdict_reason=f"interrupted: attempt {job.attempts - 1} did not finish",
                    )
                )
            seq = max([st.seq for st in inv.steps], default=0) + 1
            s.add(
                InvestigationStep(
                    investigation_id=inv_id,
                    seq=seq,
                    kind="node",
                    title=f"Retrying investigation (attempt {job.attempts} of {job.max_attempts})",
                    detail={"previous_error": job.last_error, "stale_patches": [p.id for p in stale]},
                )
            )
            inv.status, inv.error, inv.finished_at = "queued", None, None
            s.commit()
    InvestigationRunner(inv_id).run()
    with SessionLocal() as s:
        inv = s.get(Investigation, inv_id)
        assert inv is not None
        return {
            "investigation_id": inv_id,
            "status": inv.status,
            "verified_patch_id": (inv.report or {}).get("verified_patch_id"),
        }


def handle_verification(job: Job) -> dict[str, Any]:
    from services.verification.sandbox import select_backend
    from services.verification.verifier import verify

    patch_id = int(job.payload["patch_id"])
    with SessionLocal() as s:
        patch = s.get(Patch, patch_id)
        if patch is None:
            raise PermanentJobError(f"patch {patch_id} does not exist")
        v = verify(get_settings().target_repo, patch.base_commit, patch.diff, select_backend())
        if v.status == "error":  # environment problem, not a verdict: retry later
            raise RuntimeError(v.reason)
        s.add(
            VerificationRun(
                patch_id=patch.id,
                status=v.status,
                sandbox=v.sandbox,
                baseline=v.baseline,
                patched=v.patched,
                verdict_reason=v.reason,
                checks=v.checks,
                log=v.log[-60000:],
                duration_s=v.duration_s,
            )
        )
        if patch.status in ("verified", "rejected", "proposed"):
            patch.status = "verified" if v.status == "passed" else "rejected"
        s.commit()
        return {"patch_id": patch_id, "status": v.status}


def handle_promote_patch(job: Job) -> dict[str, Any]:
    """Create the staging branch of an approved patch (outbox consumer; idempotent)."""
    from services.verification import approval

    patch_id = int(job.payload["patch_id"])
    with SessionLocal() as s:
        try:
            branch = approval.promote(s, get_settings().target_repo, patch_id)
        except approval.ApprovalError as exc:
            raise PermanentJobError(str(exc)) from exc
    return {"patch_id": patch_id, "staging_branch": branch}


def handle_sleep(job: Job) -> dict[str, Any]:
    p = job.payload
    seconds = (
        float(p.get("seconds_on_retry", p.get("seconds", 0)))
        if job.attempts > 1
        else float(p.get("seconds", 0))
    )
    time.sleep(seconds)
    if job.attempts <= int(p.get("fail_times", 0)):
        raise RuntimeError(f"diagnostic failure on attempt {job.attempts}")
    return {"slept": seconds, "attempt": job.attempts, "pid": os.getpid()}


HANDLERS: dict[str, Handler] = {
    "investigation": handle_investigation,
    "verification": handle_verification,
    "promote_patch": handle_promote_patch,
    "diagnostic.sleep": handle_sleep,
}


# -------------------------------------------------------------------------------- worker --
class Worker:
    def __init__(
        self,
        worker_id: str | None = None,
        *,
        lease_s: float | None = None,
        heartbeat_s: float | None = None,
        poll_s: float = 1.0,
        reap_every_s: float = 5.0,
        kinds: list[str] | None = None,
        handlers: dict[str, Handler] | None = None,
    ) -> None:
        s = get_settings()
        self.id = worker_id or f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:6]}"
        self.lease_s = lease_s or s.worker_lease_seconds
        self.heartbeat_s = heartbeat_s or max(1.0, self.lease_s / 3)
        self.poll_s, self.reap_every_s = poll_s, reap_every_s
        self.kinds = kinds
        self.handlers = handlers or HANDLERS
        self.stop = threading.Event()
        self._last_reap = 0.0
        self._last_maintenance = 0.0
        self.processed = 0

    def _heartbeat_loop(self, job_id: int, done: threading.Event, lost: threading.Event) -> None:
        while not done.wait(self.heartbeat_s):
            try:
                with SessionLocal() as s:
                    if not jobs.heartbeat(s, job_id, self.id, self.lease_s):
                        lost.set()
                        log.error("lost lease", extra={"job_id": job_id, "worker": self.id})
                        return
            except Exception:  # noqa: BLE001 - transient DB error: keep trying until the lease runs out
                log.exception("heartbeat failed", extra={"job_id": job_id})

    def reap(self) -> None:
        with SessionLocal() as s:
            for job_id, status in jobs.reap_expired(s):
                log.warning("reaped expired job", extra={"job_id": job_id, "new_status": status})
                if status in ("retrying", "failed"):
                    self._sync_investigation(job_id, status)

    def maintain_partitions(self) -> None:
        from rcp.partitions import maintain

        s = get_settings()
        with SessionLocal() as session:
            out = maintain(session, s.partition_days_ahead, s.telemetry_retention_days)
            from rcp.throttle import purge_stale

            purged = purge_stale(session)
            session.commit()
        if out["created"] or out["dropped"] or purged:
            log.info("maintenance", extra={**out, "login_throttle_purged": purged})

    def run_once(self) -> bool:
        if time.monotonic() - self._last_reap >= self.reap_every_s:
            self._last_reap = time.monotonic()
            self.reap()
        if time.monotonic() - self._last_maintenance >= get_settings().partition_maintenance_interval_s:
            self._last_maintenance = time.monotonic()
            try:
                self.maintain_partitions()
            except Exception:  # noqa: BLE001 - maintenance must never stop job processing
                log.exception("partition maintenance failed")
        with SessionLocal() as s:
            job = jobs.claim(s, self.id, self.lease_s, self.kinds)
            if job is None:
                return False
            s.expunge(job)
        handler = self.handlers.get(job.kind)
        log.info(
            "job started",
            extra={"job_id": job.id, "kind": job.kind, "attempt": job.attempts, "worker": self.id},
        )
        done, lost = threading.Event(), threading.Event()
        hb = threading.Thread(target=self._heartbeat_loop, args=(job.id, done, lost), daemon=True)
        hb.start()
        started = time.monotonic()
        try:
            if handler is None:
                raise PermanentJobError(f"no handler for job kind {job.kind!r}")
            result = handler(job)
        except Exception as exc:  # noqa: BLE001 - every failure is recorded on the job
            done.set()
            retryable = not isinstance(exc, PermanentJobError)
            err = f"{type(exc).__name__}: {exc}\n{traceback.format_exc(limit=8)}"
            with SessionLocal() as s:
                status = jobs.fail(s, job.id, self.id, err, retryable=retryable)
            log.warning("job failed", extra={"job_id": job.id, "new_status": status, "error": str(exc)[:300]})
            if status:
                self._sync_investigation(job.id, status)
        else:
            done.set()
            with SessionLocal() as s:
                ok = jobs.complete(
                    s, job.id, self.id, {**result, "seconds": round(time.monotonic() - started, 3)}
                )
            if not ok:
                log.error("completed after losing the lease; result discarded", extra={"job_id": job.id})
            else:
                log.info("job completed", extra={"job_id": job.id, "kind": job.kind})
        finally:
            done.set()
            hb.join(timeout=5)
        self.processed += 1
        return True

    @staticmethod
    def _sync_investigation(job_id: int, status: str) -> None:
        """Keep the investigation row's status consistent with its job (dashboard shows retries)."""
        with SessionLocal() as s:
            job = s.get(Job, job_id)
            if job is None or job.kind != "investigation":
                return
            inv = s.get(Investigation, int(job.payload.get("investigation_id", 0)))
            if inv is None or inv.status == "completed":
                return
            inv.status = "retrying" if status == "retrying" else "failed"
            if status == "failed":
                inv.error = (job.last_error or "")[:2000]
                inv.finished_at = datetime.now(UTC)
            s.commit()

    def run_forever(self, max_jobs: int | None = None) -> None:
        log.info("worker started", extra={"worker": self.id, "lease_s": self.lease_s, "kinds": self.kinds})
        while not self.stop.is_set():
            try:
                ran = self.run_once()
            except Exception:  # noqa: BLE001 - e.g. database restart; back off and keep serving
                log.exception("worker loop error")
                ran = False
                self.stop.wait(min(30.0, self.poll_s * 5))
            if max_jobs is not None and self.processed >= max_jobs:
                break
            if not ran:
                self.stop.wait(self.poll_s)
        log.info("worker stopped", extra={"worker": self.id, "processed": self.processed})

    def install_signal_handlers(self) -> None:
        def _graceful(signum, _frame):
            log.info("shutdown requested; finishing current job", extra={"signal": signum})
            self.stop.set()

        signal.signal(signal.SIGTERM, _graceful)
        signal.signal(signal.SIGINT, _graceful)


def start_embedded(n: int = 1) -> list[Worker]:
    """Development convenience: run workers as daemon threads inside the API process."""
    workers = [Worker() for _ in range(n)]
    for w in workers:
        threading.Thread(target=w.run_forever, daemon=True, name=f"embedded-{w.id}").start()
    return workers
