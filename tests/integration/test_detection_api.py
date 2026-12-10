"""Detection + localization + API over simulated windows (no live services needed)."""

import numpy as np
import pytest
from fastapi.testclient import TestClient

from ml.simulation.simulator import choose_fault, simulate_episode
from ml.simulation.topology import generate_topology
from rcp.models import Dependency, Service, ServiceWindow
from services.detection.service import detect


@pytest.fixture
def episode(db):
    rng = np.random.default_rng(21)
    topo = generate_topology(rng, 9, "api-test")
    fault = choose_fault(topo, rng, 30, "error_burst")
    fault.intensity = 0.9
    ep = simulate_episode(topo, rng, fault, "e", confounders=False)
    for name, kind in zip(topo.names, topo.kinds, strict=True):
        db.add(Service(name=name, kind=kind))
    for e in topo.edges:
        db.add(Dependency(source=topo.names[e.src], target=topo.names[e.dst], call_count=100))
    for r in ep.windows.to_dict("records"):
        r["window_start"] = r["window_start"].to_pydatetime()
        r["window_seconds"] = 5
        r["cpu_percent"] = None if np.isnan(r["cpu_percent"]) else r["cpu_percent"]
        r["memory_mb"] = None if np.isnan(r["memory_mb"]) else r["memory_mb"]
        db.add(ServiceWindow(**r))
    db.commit()
    return ep


def test_detect_opens_incident_and_localizes(db, episode):
    incidents = detect(db)
    db.commit()
    assert incidents, "fault should open an incident"
    from rcp.models import LocalizationResult

    ranks = {r.method: [x["service"] for x in r.ranking] for r in db.query(LocalizationResult)}
    assert "graph_deepest_anomalous" in ranks
    assert episode.root_name in ranks["graph_deepest_anomalous"][:3]


def test_api_endpoints(db, episode, auth):
    detect(db)
    db.commit()
    from services.api.main import app

    c = TestClient(app)
    h = auth["viewer"]
    assert c.get("/api/health").json()["status"] == "ok"
    incs = c.get("/api/incidents", headers=h).json()
    assert incs
    detail = c.get(f"/api/incidents/{incs[0]['id']}", headers=h).json()
    assert detail["localization"] and detail["series"]
    graph = c.get(f"/api/graph?incident_id={incs[0]['id']}", headers=h).json()
    assert len(graph["nodes"]) == 9
    assert c.get("/api/incidents/99999", headers=h).status_code == 404
    assert c.post("/api/patches/99999/approve", json={}, headers=auth["reviewer"]).status_code == 404
    assert "rcp_api_requests_total" in c.get("/metrics").text
