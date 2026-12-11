"""Login throttling: per client address and per username, stored in PostgreSQL.

Why
---
A failed login costs one scrypt evaluation (~32 MiB, tens of ms of CPU). Without throttling, anyone who
can reach the login endpoint can burn the API's CPU and memory with wrong passwords, and the old hard
lockout (10 failures -> 15 minutes) let them lock any account they could name.

Policy
------
* Two independent counters per attempt: ``ip:<address>`` and ``user:<lower-cased username>``. Unknown
  usernames get a counter too, so probing for accounts costs the same as attacking one.
* The first ``free`` failures in a window cost nothing extra. Each failure after that sets a delay that
  doubles (1 s, 2 s, 4 s, ...) up to ``cap``. While a key is delayed, attempts are rejected with 429
  **before** the password is hashed and without writing anything.
* There is no hard lockout. The per-username delay is capped at 60 s, so an attacker can slow a real user
  down but not lock them out; the per-address delay grows to 15 minutes, which is what stops spraying.
* Counters reset after ``window`` without failures. A successful login clears the username counter, never
  the address counter (an attacker with one valid account must not be able to reset their own throttle).

Race: two concurrent attempts can both pass the check before either records its failure, so the extra
cost is bounded by request concurrency, not by attempt count.

State lives in the database, not in process memory, so it holds across API worker processes and restarts.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, select, update
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.orm import Session

from rcp.models import LoginThrottle


def utcnow() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True)
class Policy:
    free: int
    cap: timedelta
    window: timedelta = timedelta(hours=1)

    def delay(self, failures: int) -> timedelta:
        over = failures - self.free
        if over <= 0:
            return timedelta(0)
        return min(self.cap, timedelta(seconds=2 ** min(over - 1, 20)))


IP_POLICY = Policy(free=10, cap=timedelta(minutes=15))
USER_POLICY = Policy(free=5, cap=timedelta(seconds=60))


class Throttled(Exception):
    def __init__(self, retry_after: timedelta) -> None:
        super().__init__("too many failed login attempts")
        self.retry_after_s = max(1, math.ceil(retry_after.total_seconds()))


def keys(ip: str, username: str) -> dict[str, Policy]:
    return {f"ip:{ip}"[:200]: IP_POLICY, f"user:{username.lower()}"[:200]: USER_POLICY}


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def check(session: Session, ip: str, username: str) -> None:
    """Raise Throttled if either key is still delayed. Read-only and cheap: no hashing, no writes."""
    now = utcnow()
    rows = session.scalars(select(LoginThrottle).where(LoginThrottle.key.in_(list(keys(ip, username)))))
    waits = [_aware(r.next_allowed_at) - now for r in rows if r.next_allowed_at is not None]
    longest = max(waits, default=timedelta(0))
    if longest > timedelta(0):
        raise Throttled(longest)


def record_failure(session: Session, ip: str, username: str) -> None:
    now = utcnow()
    dialect = session.get_bind().dialect.name
    insert = postgresql.insert if dialect == "postgresql" else sqlite.insert
    for key, policy in keys(ip, username).items():
        stale = LoginThrottle.last_failure_at < now - policy.window
        ins = insert(LoginThrottle).values(key=key, failures=1, first_failure_at=now, last_failure_at=now)
        stmt = ins.on_conflict_do_update(
            index_elements=[LoginThrottle.key],
            set_={
                # a window without failures starts the count over
                "failures": _case(stale, 1, LoginThrottle.failures + 1),
                "first_failure_at": _case(stale, now, LoginThrottle.first_failure_at),
                "last_failure_at": now,
            },
        ).returning(LoginThrottle.failures)
        failures = int(session.execute(stmt).scalar_one())
        wait = policy.delay(failures)
        session.execute(
            update(LoginThrottle)
            .where(LoginThrottle.key == key)
            .values(next_allowed_at=now + wait if wait else None)
        )


def record_success(session: Session, username: str) -> None:
    session.execute(delete(LoginThrottle).where(LoginThrottle.key == f"user:{username.lower()}"[:200]))


def purge_stale(session: Session, older_than: timedelta = timedelta(days=1)) -> int:
    """Housekeeping (run by the worker): drop counters with no recent failures."""
    res = session.execute(delete(LoginThrottle).where(LoginThrottle.last_failure_at < utcnow() - older_than))
    return int(res.rowcount or 0)  # type: ignore[attr-defined]


def _case(cond, a, b):  # type: ignore[no-untyped-def]
    from sqlalchemy import case

    return case((cond, a), else_=b)
