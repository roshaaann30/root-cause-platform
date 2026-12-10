"""Live benchmark: inject every scenario into the real running services and score the pipeline.

    python scripts/live_benchmark.py --repeats 2

For each run: fresh repo + services -> baseline traffic -> inject -> faulty traffic -> ingest ->
detect -> localize -> investigate (agent + sandbox). Ground truth is used only for scoring.
Writes ml/experiments/results/live_benchmark.json.
"""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

import numpy as np
from sqlalchemy import select

from rcp.config import get_settings
from rcp.db import create_all, session_scope
from rcp.models import Incident, Investigation, LocalizationResult, Patch
from services.injection.scenarios import SCENARIOS
from services.orchestrator import ingest_and_detect, investigate, simulate


def run_one(name: str, seed: int, baseline_s: float, fault_s: float, rps: float) -> dict:
    t0 = time.time()
    gt, tdir = simulate(name, baseline_s, fault_s, rps, seed=seed)
    res = ingest_and_detect(tdir)
    row: dict = {
        "scenario": name,
        "seed": seed,
        "root_cause": gt.root_cause,
        "fault_type": gt.fault_type,
        "load": gt.load,
        "incidents_opened": len(res.incidents),
        "detected": False,
    }
    with session_scope() as s:
        incs = [s.get(Incident, i) for i in res.incidents]
        matched = [i for i in incs if i is not None and i.injection_id is not None]
        row["false_incidents"] = len(incs) - len(matched)
        if not matched:
            row["duration_s"] = round(time.time() - t0, 1)
            return row
        inc = matched[0]
        row["detected"] = True
        row["detection_delay_s"] = round((inc.detected_at - inc.started_at).total_seconds(), 1)
        ranks = {}
        for lr in s.scalars(select(LocalizationResult).where(LocalizationResult.incident_id == inc.id)):
            names = [r["service"] for r in lr.ranking]
            ranks[lr.method] = names.index(gt.root_cause) + 1 if gt.root_cause in names else None
        row["ranks"] = ranks
        inc_id = inc.id
    inv_id = investigate(inc_id)
    with session_scope() as s:
        inv = s.get(Investigation, inv_id)
        rep = inv.report or {}
        row.update(
            {
                "investigation_status": inv.status,
                "agent_suspect": rep.get("suspected_service"),
                "agent_category": rep.get("fault_category"),
                "agent_confidence": rep.get("confidence"),
                "agent_correct": rep.get("suspected_service") == gt.root_cause,
                "investigation_seconds": rep.get("investigation_seconds"),
                "tool_calls": inv.tool_calls,
            }
        )
        patches = s.scalars(
            select(Patch).where(Patch.investigation_id == inv_id).order_by(Patch.iteration)
        ).all()
        row["patches_proposed"] = len(patches)
        row["patches_verified"] = sum(p.status == "verified" for p in patches)
        row["patch_status"] = ("verified" if row["patches_verified"] else "rejected") if patches else None
    row["duration_s"] = round(time.time() - t0, 1)
    return row


def summarize(runs: list[dict]) -> dict:
    det = [r for r in runs if r["detected"]]
    g = [r["ranks"].get("graphsage") for r in det if r.get("ranks")]
    h = [r["ranks"].get("graph_deepest_anomalous") for r in det if r.get("ranks")]

    def topk(ranks, k):  # undetected runs count as misses
        return sum(1 for x in ranks if x is not None and x <= k) / max(1, len(runs))

    inv = [r for r in det if r.get("investigation_status")]
    return {
        "runs": len(runs),
        "detected": len(det),
        "false_incidents": sum(r.get("false_incidents", 0) for r in runs),
        "graphsage_top1": topk(g, 1),
        "graphsage_top3": topk(g, 3),
        "deepest_anomalous_top1": topk(h, 1),
        "deepest_anomalous_top3": topk(h, 3),
        "investigated": len(inv),
        "agent_correct": sum(bool(r.get("agent_correct")) for r in inv),
        "patches_proposed": sum(r.get("patches_proposed", 0) for r in inv),
        "patches_verified": sum(r.get("patches_verified", 0) for r in inv),
        "code_faults_with_verified_fix": sum(
            1
            for r in inv
            if r["fault_type"] in ("faulty_deployment", "misconfiguration") and r.get("patches_verified")
        ),
        "code_faults": sum(1 for r in runs if r["fault_type"] in ("faulty_deployment", "misconfiguration")),
        "max_investigation_seconds": max((r["investigation_seconds"] or 0) for r in inv) if inv else None,
        "mean_investigation_seconds": float(np.mean([r["investigation_seconds"] or 0 for r in inv]))
        if inv
        else None,
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--repeats", type=int, default=1)
    ap.add_argument("--scenarios", nargs="*", default=list(SCENARIOS))
    ap.add_argument("--baseline", type=float, default=35)
    ap.add_argument("--fault", type=float, default=30)
    ap.add_argument("--rps", type=float, default=25)
    args = ap.parse_args()
    create_all()
    runs = []
    for rep in range(args.repeats):
        for name in args.scenarios:
            row = run_one(name, 100 + rep, args.baseline, args.fault, args.rps)
            runs.append(row)
            print(
                json.dumps(
                    {
                        k: row.get(k)
                        for k in (
                            "scenario",
                            "detected",
                            "ranks",
                            "agent_suspect",
                            "agent_correct",
                            "patch_status",
                            "duration_s",
                        )
                    }
                ),
                flush=True,
            )
    out = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "config": vars(args),
        "summary": summarize(runs),
        "runs": runs,
    }
    path: Path = get_settings().results_dir / "live_benchmark.json"
    path.write_text(json.dumps(out, indent=2, default=str))
    print(json.dumps(out["summary"], indent=2))


if __name__ == "__main__":
    main()
