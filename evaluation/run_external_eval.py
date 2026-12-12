"""Evaluate the localization models and baselines on public RCAEval cases (external validity).

    python -m evaluation.run_external_eval --cases data/rcaeval --out evaluation/results/rcaeval

``--cases`` is a directory of RCAEval case directories (see ml/external/rcaeval.py for the layout and
how to download). Every case goes through the same feature pipeline as live incidents: windows -> cube
-> node features at the injection time -> each ranker. Metrics: AC@1, AC@3 and Avg@5 (the RCAEval
paper's measures) per method, overall and per system/fault, next to the simulator's numbers from
ml/experiments/results/summary.json. Nothing is tuned on these cases.
"""

from __future__ import annotations

import argparse
import json
from collections import defaultdict
from pathlib import Path
from typing import Any

import numpy as np

from ml.baselines.localization import HEURISTICS
from ml.external.rcaeval import graph_for, read_case, to_service_windows
from ml.features import build_cube, node_features
from ml.gnn.train import GraphSample
from rcp.config import REPO_ROOT
from services.detection.models import load_ranker

METHODS_MODELS = ("mlp", "graphsage", "gat")
METHODS_HEURISTIC = ("graph_deepest_anomalous", "graph_pagerank", "zscore_sum")
HISTORY_WINDOWS = 20  # same as live localization


def rank_case(case_dir: Path, window_s: int = 5) -> dict[str, Any]:
    case = read_case(case_dir)
    if case.root_cause is None or case.inject_time is None:
        return {"case": case.name, "skipped": "no ground truth (root cause / inject time)"}
    w = to_service_windows(case.metrics, window_s)
    names = sorted(set(w["service"]))
    if case.root_cause not in names:
        return {"case": case.name, "skipped": f"root cause {case.root_cause} has no metrics"}
    kinds, ei = graph_for(case.system, names)
    cube = build_cube(w, names)
    times = [t.timestamp() for t in cube.times]
    onset = next((i for i, t in enumerate(times) if t >= case.inject_time), None)
    if onset is None or onset < 4:
        return {"case": case.name, "skipped": "injection outside the metric range"}
    start = max(0, onset - HISTORY_WINDOWS)
    sub = build_cube(w[w["window_start"] >= cube.times[start]], names)
    x = node_features(sub, kinds, ei, onset - start)
    root = names.index(case.root_cause)
    ranks: dict[str, int] = {}
    rng = np.random.default_rng(0)
    for m in METHODS_MODELS:
        r = load_ranker(m)
        if r is not None:
            scores = r.predict_proba(GraphSample(x=x, edge_index=ei, kinds=kinds, names=names, root=None))
            ranks[m] = int((np.argsort(-scores) == root).nonzero()[0][0]) + 1
    for h in METHODS_HEURISTIC:
        scores = HEURISTICS[h](x, ei, kinds, rng)
        ranks[h] = int((np.argsort(-scores) == root).nonzero()[0][0]) + 1
    return {
        "case": case.name,
        "system": case.system,
        "fault": case.fault,
        "root": case.root_cause,
        "n_services": len(names),
        "graph_edges": int(ei.shape[1]),
        "ranks": ranks,
    }


def metrics(ranks: list[int]) -> dict[str, float]:
    r = np.array(ranks)
    return {
        "n": len(r),
        "AC@1": float((r <= 1).mean()),
        "AC@3": float((r <= 3).mean()),
        "Avg@5": float(np.mean([(r <= k).mean() for k in range(1, 6)])),
    }


def summarize(rows: list[dict[str, Any]]) -> dict[str, Any]:
    ok = [r for r in rows if "ranks" in r]
    methods = sorted({m for r in ok for m in r["ranks"]})
    out: dict[str, Any] = {
        "cases": len(rows),
        "evaluated": len(ok),
        "skipped": [r for r in rows if "skipped" in r],
        "overall": {m: metrics([r["ranks"][m] for r in ok if m in r["ranks"]]) for m in methods},
        "by_system_fault": {},
    }
    # exact chance level (a uniformly random ranking), from each case's number of services
    ns = [r["n_services"] for r in ok]
    out["overall"]["chance"] = {
        "n": len(ns),
        "AC@1": float(np.mean([1 / n for n in ns])),
        "AC@3": float(np.mean([min(3, n) / n for n in ns])),
        "Avg@5": float(np.mean([np.mean([min(k, n) / n for k in range(1, 6)]) for n in ns])),
    }
    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in ok:
        groups[f"{r['system']}/{r['fault']}"].append(r)
    for g, rs in sorted(groups.items()):
        out["by_system_fault"][g] = {
            m: metrics([r["ranks"][m] for r in rs if m in r["ranks"]]) for m in methods
        }
    sim = REPO_ROOT / "ml/experiments/results/summary.json"
    if sim.exists():
        loc = json.loads(sim.read_text())["localization"]["methods"]
        out["simulator_top1"] = {
            m: (v["test"]["top1"]["mean"] if isinstance(v["test"]["top1"], dict) else v["test"]["top1"])
            for m, v in loc.items()
        }
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cases", type=Path, required=True)
    ap.add_argument("--out", type=Path, default=Path("evaluation/results/rcaeval"))
    a = ap.parse_args()
    dirs = sorted(p for p in a.cases.iterdir() if p.is_dir() and not p.name.startswith("."))
    if not dirs:
        raise SystemExit(f"no case directories under {a.cases}")
    rows = [rank_case(d) for d in dirs]
    a.out.mkdir(parents=True, exist_ok=True)
    (a.out / "cases.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    s = summarize(rows)
    (a.out / "summary.json").write_text(json.dumps(s, indent=1))
    print(json.dumps(s["overall"], indent=1))


if __name__ == "__main__":
    main()
