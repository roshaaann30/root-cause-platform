"""The investigation event stream must not block the API's event loop while it queries the database."""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime

import pytest
from sqlalchemy import event

from rcp.config import get_settings
from rcp.db import get_engine
from rcp.models import Incident, Investigation

SLOW_QUERY_S = 0.25


@pytest.fixture
def slow_db():
    engine = get_engine(get_settings().database_url)

    def slow(*_a, **_kw):
        time.sleep(SLOW_QUERY_S)  # a slow database, as seen from whichever thread runs the query

    event.listen(engine, "before_cursor_execute", slow)
    yield
    event.remove(engine, "before_cursor_execute", slow)


class _Req:
    async def is_disconnected(self) -> bool:
        return False


@pytest.mark.xfail(strict=True, reason="sync DB calls inside the async SSE generator")
def test_event_stream_does_not_block_the_event_loop(db, slow_db):
    from services.api.main import investigation_events

    inc = Incident(title="t", started_at=datetime.now(UTC))
    db.add(inc)
    db.flush()
    inv = Investigation(incident_id=inc.id, provider="offline", status="completed")
    db.add(inv)
    db.commit()

    async def scenario() -> float:
        resp = await investigation_events(inv.id, _Req())  # type: ignore[arg-type]
        gaps: list[float] = []
        done = asyncio.Event()

        async def heartbeat() -> None:
            last = time.monotonic()
            while not done.is_set():
                await asyncio.sleep(0.01)
                now = time.monotonic()
                gaps.append(now - last)
                last = now

        hb = asyncio.create_task(heartbeat())
        await asyncio.sleep(0.02)
        async for _ in resp.body_iterator:
            pass
        done.set()
        await hb
        return max(gaps)

    worst = asyncio.run(scenario())
    assert worst < SLOW_QUERY_S / 2, f"event loop stalled for {worst:.3f}s during a DB query"
