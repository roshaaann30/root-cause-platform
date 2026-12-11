"""Every request does bounded work, whatever the size of history."""

from __future__ import annotations

from collections import Counter
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import event, func, select

from rcp.models import Anomaly, Deployment, Incident, Investigation, Patch, ServiceWindow
from services.detection import service as detection
from tests.integration.test_detection_api import episode  # noqa: F401 - fixture

pytestmark = pytest.mark.xfail(strict=True, reason="unbounded queries / non-incremental detection")


@contextmanager
def count_loads(*models):
    """Count ORM objects materialised per model while the block runs."""
    seen: Counter[str] = Counter()
    handlers = []
    for m in models:

        def on_load(target, _ctx, _name=m.__name__):
            seen[_name] += 1

        event.listen(m, "load", on_load)
        handlers.append((m, on_load))
    try:
        yield seen
    finally:
        for m, h in handlers:
            event.remove(m, "load", h)


def _incidents(db, n, same_time=False):
    t0 = datetime(2026, 1, 1, tzinfo=UTC)
    for i in range(n):
        db.add(Incident(title=f"i{i}", started_at=t0 if same_time else t0 + timedelta(minutes=i)))
    db.commit()


def test_list_endpoints_are_keyset_paginated(client, auth, db):
    _incidents(db, 75, same_time=True)  # ties on the sort key must not lose or repeat rows
    h = auth["viewer"]
    r = client.get("/api/incidents", headers=h)
    assert r.status_code == 200 and len(r.json()) == 50
    seen = [x["id"] for x in r.json()]
    cursor = r.headers.get("X-Next-Cursor")
    while cursor:
        r = client.get("/api/incidents", params={"cursor": cursor, "limit": 20}, headers=h)
        seen += [x["id"] for x in r.json()]
        cursor = r.headers.get("X-Next-Cursor")
    assert len(seen) == len(set(seen)) == 75
    assert client.get("/api/incidents", params={"limit": 1000}, headers=h).status_code == 422
    assert client.get("/api/incidents", params={"cursor": "garbage"}, headers=h).status_code == 400
    for path in ("/api/investigations", "/api/patches", "/api/jobs", "/api/services"):
        assert client.get(path, params={"limit": 5}, headers=h).status_code == 200, path


def test_overview_does_not_load_all_history(client, auth, db):
    _incidents(db, 300)
    for inc in db.scalars(select(Incident).limit(50)):
        db.add(Investigation(incident_id=inc.id, provider="offline", status="completed"))
    db.commit()
    with count_loads(Incident, Investigation) as loads:
        r = client.get("/api/overview", headers=auth["viewer"])
    assert r.status_code == 200
    body = r.json()
    assert body["totals"]["incidents"] == 300
    assert len(body["recent_incidents"]) == 8
    assert loads["Incident"] <= 8 and loads["Investigation"] == 0, dict(loads)


def test_incident_detail_does_not_scan_all_deployments(client, auth, db):
    t0 = datetime(2026, 3, 1, tzinfo=UTC)
    inc = Incident(title="x", started_at=t0)
    db.add(inc)
    for i in range(400):  # months of older deploy history
        db.add(
            Deployment(
                service=f"s{i % 5}", commit_hash=f"{i:040x}", deployed_at=t0 - timedelta(days=60, minutes=i)
            )
        )
    db.add(Deployment(service="s1", commit_hash="f" * 40, deployed_at=t0 - timedelta(minutes=1)))
    db.commit()
    with count_loads(Deployment) as loads:
        r = client.get(f"/api/incidents/{inc.id}", headers=auth["viewer"])
    assert r.status_code == 200
    assert [d["commit"] for d in r.json()["deployments"]] == ["f" * 40]  # still detects the change
    assert loads["Deployment"] <= 10, dict(loads)


def test_rerunning_detection_does_not_duplicate(db, episode):  # noqa: F811
    assert detection.detect(db)
    db.commit()
    n_anomalies = db.scalar(select(func.count()).select_from(Anomaly))
    n_incidents = db.scalar(select(func.count()).select_from(Incident))
    assert detection.detect(db) == [], "re-running detection over the same windows must not reopen incidents"
    db.commit()
    assert db.scalar(select(func.count()).select_from(Anomaly)) == n_anomalies
    assert db.scalar(select(func.count()).select_from(Incident)) == n_incidents


def test_detection_reads_only_from_its_watermark(db, episode, monkeypatch):  # noqa: F811
    detection.detect(db)
    db.commit()
    calls = []
    real = detection.load_windows

    def spy(session, *args, **kwargs):
        calls.append(kwargs.get("since"))
        return real(session, *args, **kwargs)

    monkeypatch.setattr(detection, "load_windows", spy)
    detection.detect(db)
    last = db.scalar(select(func.max(ServiceWindow.window_start)))
    assert calls and calls[0] is not None, "detection must not select every window ever stored"
    assert calls[0] >= last - timedelta(hours=1)


@pytest.fixture(autouse=True)
def _clean(db):
    yield
    db.rollback()
    for m in (Patch, Investigation, Deployment, Incident):
        db.query(m).delete()
    db.commit()
