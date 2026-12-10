"""End-to-end orchestration used by the CLI, the demo script and the API."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from rcp.config import get_settings
from rcp.db import session_scope
from rcp.logging import get_logger
from rcp.models import Incident
from services.detection.service import detect
from services.ingestion.pipeline import ingest_run, wipe_evidence
from services.injection.engine import run_scenario
from services.investigation.agent import InvestigationRunner, start_investigation

log = get_logger(__name__)


@dataclass
class PipelineResult:
    telemetry_dir: str
    ground_truth: dict[str, Any] | None = None
    ingest: dict[str, Any] = field(default_factory=dict)
    incidents: list[int] = field(default_factory=list)
    investigations: list[int] = field(default_factory=list)


def simulate(scenario: str, baseline_s: float, fault_s: float, rps: float, seed: int = 7):
    s = get_settings()
    return run_scenario(
        scenario,
        target_repo=s.target_repo,
        telemetry_root=s.telemetry_dir,
        fault_config=s.fault_config_path,
        labels_path=s.data_dir / "labels" / "injections.jsonl",
        baseline_s=baseline_s,
        fault_s=fault_s,
        rps=rps,
        seed=seed,
    )


def ingest_and_detect(telemetry_dir: Path, *, fresh: bool = True) -> PipelineResult:
    s = get_settings()
    result = PipelineResult(telemetry_dir=str(telemetry_dir))
    with session_scope() as session:
        if fresh:
            wipe_evidence(session)
    with session_scope() as session:
        result.ingest = ingest_run(session, telemetry_dir, s.target_repo, s.window_seconds).as_dict()
    with session_scope() as session:
        incidents = detect(session)
        result.incidents = [i.id for i in incidents]
    return result


def investigate(incident_id: int) -> int:
    with session_scope() as session:
        inv = start_investigation(session, incident_id)
        inv_id = inv.id
    InvestigationRunner(inv_id).run()
    return inv_id


def primary_incident(incident_ids: list[int]) -> int | None:
    """The incident with the most affected services / highest severity (demo convenience)."""
    order = {"critical": 0, "high": 1, "medium": 2, "low": 3}
    with session_scope() as session:
        incs: list[Incident] = [i for i in (session.get(Incident, x) for x in incident_ids) if i is not None]
        if not incs:
            return None
        # chosen without looking at ground truth: most severe, then widest blast radius, then earliest
        return sorted(
            incs, key=lambda i: (order.get(i.severity, 9), -len(i.affected_services), i.started_at)
        )[0].id
