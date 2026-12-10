"""Failure injection engine: activates a scenario and records its ground-truth label."""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from rcp.logging import get_logger
from services.injection.live import LiveEnvironment, generate_load
from services.injection.scenarios import SCENARIOS, Scenario
from services.injection.target_repo import bootstrap, commit_all

log = get_logger(__name__)


@dataclass
class GroundTruth:
    run_id: str
    scenario: str
    fault_type: str
    root_cause: str
    started_at: str
    ended_at: str | None = None
    commit_hash: str | None = None
    params: dict[str, Any] = field(default_factory=dict)
    baseline_started_at: str | None = None
    load: dict[str, Any] = field(default_factory=dict)


class FaultInjectionEngine:
    def __init__(self, target_repo: Path, fault_config: Path, labels_path: Path) -> None:
        self.target_repo = target_repo
        self.fault_config = fault_config
        self.labels_path = labels_path

    def clear(self) -> None:
        self.fault_config.parent.mkdir(parents=True, exist_ok=True)
        self.fault_config.write_text(json.dumps({"faults": []}))

    def inject(self, scenario: Scenario, env: LiveEnvironment | None, run_id: str) -> GroundTruth:
        started = datetime.now(UTC)
        commit = None
        if scenario.chaos is not None:
            specs = [scenario.chaos, *scenario.extra_chaos]
            faults = [{"id": f"fault-{run_id}-{i}", "enabled": True, **s} for i, s in enumerate(specs)]
            self.fault_config.write_text(json.dumps({"faults": faults}))
        if scenario.edit is not None:
            scenario.edit(self.target_repo)
            commit = commit_all(self.target_repo, scenario.commit_message, scenario.commit_author)
            if env is not None:
                for svc in scenario.redeploy:
                    env.redeploy(svc)
        gt = GroundTruth(
            run_id=run_id,
            scenario=scenario.name,
            fault_type=scenario.fault_type,
            root_cause=scenario.root_cause,
            started_at=started.isoformat(),
            commit_hash=commit,
            params=dict((scenario.chaos or {}).get("params", {})),
        )
        log.info("fault injected", extra={"scenario": scenario.name, "run_id": run_id})
        return gt

    def finish(self, gt: GroundTruth) -> None:
        gt.ended_at = datetime.now(UTC).isoformat()
        self.clear()
        self.labels_path.parent.mkdir(parents=True, exist_ok=True)
        with self.labels_path.open("a") as fh:
            fh.write(json.dumps(asdict(gt)) + "\n")


def run_scenario(
    scenario_name: str,
    *,
    target_repo: Path,
    telemetry_root: Path,
    fault_config: Path,
    labels_path: Path,
    baseline_s: float = 30,
    fault_s: float = 30,
    rps: float = 25,
    seed: int = 7,
) -> tuple[GroundTruth, Path]:
    """Fresh repo + services, baseline traffic, inject, faulty traffic, tear down."""
    scenario = SCENARIOS[scenario_name]
    if (
        scenario.kind == "runtime"
        and scenario.chaos is None
        or scenario.kind == "code"
        and scenario.edit is None
    ):
        raise ValueError(f"scenario {scenario_name} has no fault to inject")
    run_id = f"{time.strftime('%Y%m%d-%H%M%S')}-{scenario_name}-{uuid.uuid4().hex[:4]}"
    telemetry_dir = telemetry_root / run_id
    bootstrap(target_repo)
    engine = FaultInjectionEngine(target_repo, fault_config, labels_path)
    engine.clear()
    env = LiveEnvironment(target_repo, telemetry_dir, fault_config)
    env.start()
    try:
        baseline_started = datetime.now(UTC).isoformat()
        base_stats = asyncio.run(generate_load(env.gateway_url, baseline_s, rps, seed=seed))
        gt = engine.inject(scenario, env, run_id)
        gt.baseline_started_at = baseline_started
        fault_stats = asyncio.run(generate_load(env.gateway_url, fault_s, rps, seed=seed + 1))
        gt.load = {"baseline": base_stats.summary(), "fault": fault_stats.summary()}
        engine.finish(gt)
    finally:
        env.stop()
    (telemetry_dir / "ground_truth.json").write_text(json.dumps(asdict(gt), indent=2))
    log.info("scenario complete", extra={"run_id": run_id, "load": gt.load})
    return gt, telemetry_dir
