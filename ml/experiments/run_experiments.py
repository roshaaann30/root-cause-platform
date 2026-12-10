"""Reproducible experiment suite: detection + localization + ablations + error analysis.

Usage::

    python -m ml.experiments.run_experiments            # full suite
    python -m ml.experiments.run_experiments --quick    # CI smoke run (tiny dataset, 1 seed)

Outputs (all numbers are measured, nothing is hand-written):
    ml/experiments/results/summary.json      - every metric reported in docs/results.md
    ml/experiments/artifacts/*.pt|json|pkl   - trained models + calibrated thresholds
    mlruns/                                  - MLflow runs (params, metrics, artifacts)
"""

from __future__ import annotations

import argparse
import json
import pickle
import time
from collections import defaultdict
from dataclasses import asdict, replace
from typing import Any

import numpy as np

from ml.artifacts import write_manifest, write_metadata
from ml.baselines.detectors import (
    Detector,
    ErrorRateDetector,
    IsolationForestDetector,
    LatencyDetector,
    ZScoreDetector,
)
from ml.baselines.localization import HEURISTICS, IsolationForestLocalizer
from ml.evaluation.metrics import binary_metrics, localization_summary, mean_std, rank_of
from ml.experiments.prep import episode_cube, episode_sample, healthy_node_features
from ml.experiments.tracking import Tracker
from ml.features import FEATURE_NAMES, feature_mask
from ml.gnn.train import GraphSample, TrainConfig, train_ranker
from ml.simulation.dataset import DEFAULT_SPLITS, SplitConfig, config_hash, load_or_generate
from rcp.config import REPO_ROOT

RESULTS = REPO_ROOT / "ml" / "experiments" / "results"
ARTIFACTS = REPO_ROOT / "ml" / "experiments" / "artifacts"
DETECT_WINDOW = 6  # windows after onset in which a detection counts (30 s at 5 s windows)


# ----------------------------------------------------------------------------- detection --
def _labels(ep, T: int) -> np.ndarray:
    y = np.zeros(T, bool)
    if ep.fault:
        y[ep.fault.start :] = True
    return y


def _system_alarms(det: Detector, scores: np.ndarray) -> np.ndarray:
    return det.alarms(scores).any(axis=1)


def _event_eval(episodes, alarms_list: list[np.ndarray], warmup: int = 4) -> dict[str, Any]:
    """Event-level evaluation: each maximal run of alarming windows is one raised incident."""
    tp_inc = fp_inc = detected = n_fault = 0
    delays: list[int] = []
    per_type: dict[str, list[bool]] = defaultdict(list)
    for ep, alarms in zip(episodes, alarms_list, strict=True):
        a = alarms.copy()
        a[:warmup] = False
        runs, t = [], 0
        while t < len(a):
            if a[t]:
                s = t
                while t < len(a) and a[t]:
                    t += 1
                runs.append((s, t - 1))
            t += 1
        hit = False
        for s, e in runs:
            if ep.fault and e >= ep.fault.start and s <= ep.fault.start + DETECT_WINDOW:
                tp_inc += 1  # incident raised (or already open) within the detection window
                if not hit:
                    delays.append(max(0, s - ep.fault.start))
                hit = True
            elif ep.fault and s > ep.fault.start + DETECT_WINDOW:
                continue  # late alarm on a real fault: neither a timely detection nor a false alarm
            else:
                fp_inc += 1  # alarm before onset, or in a fault-free episode
        if ep.fault:
            n_fault += 1
            detected += hit
            per_type[ep.fault.fault_type].append(hit)
    precision = tp_inc / (tp_inc + fp_inc) if tp_inc + fp_inc else 0.0
    recall = detected / n_fault if n_fault else 0.0
    return {
        "precision": precision,
        "recall": recall,
        "f1": 2 * precision * recall / (precision + recall) if precision + recall else 0.0,
        "true_incidents": tp_inc,
        "false_incidents": fp_inc,
        "mean_delay_windows": float(np.mean(delays)) if delays else None,
        "recall_by_fault_type": {k: float(np.mean(v)) for k, v in sorted(per_type.items())},
    }


def run_detection(data, cubes, tracker: Tracker, quick: bool) -> tuple[dict[str, Any], dict[str, Detector]]:
    train_normal = [cubes["train"][i] for i, ep in enumerate(data["train"]) if ep.fault is None]
    detectors: list[Detector] = [
        ZScoreDetector(),
        LatencyDetector(),
        ErrorRateDetector(),
        IsolationForestDetector(n_estimators=100 if quick else 200).fit(train_normal),
    ]
    grids = {
        "zscore": np.linspace(2, 15, 27),
        "latency": np.linspace(0.1, 1.5, 29),
        "error_rate": np.linspace(2, 20, 37),
        "isolation_forest": np.linspace(0.45, 0.8, 36),
    }
    out: dict[str, Any] = {}
    calibrated: dict[str, Detector] = {}
    for det in detectors:
        val_scores = [det.scores(c) for c in cubes["val"]]
        best: tuple[float, float, int] = (-1.0, det.threshold, det.min_consecutive)
        for k in (1, 2):
            for th in grids[det.name]:
                d = replace(det, threshold=float(th), min_consecutive=k)
                ev = _event_eval(data["val"], [_system_alarms(d, s) for s in val_scores])
                if ev["f1"] > best[0]:
                    best = (ev["f1"], float(th), k)
        det = replace(det, threshold=best[1], min_consecutive=best[2])
        calibrated[det.name] = det
        res: dict[str, Any] = {
            "threshold": det.threshold,
            "min_consecutive": det.min_consecutive,
            "val_event_f1": best[0],
        }
        for split in ("test", "test_ood_large"):
            scores = [det.scores(c) for c in cubes[split]]
            alarms = [_system_alarms(det, s) for s in scores]
            ev = _event_eval(data[split], alarms)
            y = np.concatenate([_labels(ep, len(a))[4:] for ep, a in zip(data[split], alarms, strict=True)])
            p = np.concatenate([a[4:] for a in alarms])
            res[split] = {"event": ev, "window": binary_metrics(y, p)}
        out[det.name] = res
        tracker.log_run(
            f"detect-{det.name}",
            {"threshold": det.threshold, "min_consecutive": det.min_consecutive},
            {
                "test_event_precision": res["test"]["event"]["precision"],
                "test_event_recall": res["test"]["event"]["recall"],
                "test_event_f1": res["test"]["event"]["f1"],
                "test_window_f1": res["test"]["window"]["f1"],
            },
        )
        print(
            f"[detect] {det.name:17s} th={det.threshold:.2f} k={det.min_consecutive} "
            f"test P={res['test']['event']['precision']:.3f} R={res['test']['event']['recall']:.3f}"
        )
    return out, calibrated


# -------------------------------------------------------------------------- localization --
def _eval_scores(samples: list[GraphSample], score_fn, rng) -> tuple[dict, list[int]]:
    ranks = [rank_of(score_fn(s), s.root) for s in samples]
    return localization_summary(ranks, [s.x.shape[0] for s in samples]), ranks


def _breakdown(samples: list[GraphSample], ranks: list[int], key: str) -> dict[str, dict]:
    groups: dict[str, list[int]] = defaultdict(list)
    for s, r in zip(samples, ranks, strict=True):
        v = s.meta[key]
        if key == "intensity":
            v = "weak(<0.35)" if v < 0.35 else ("strong(>0.7)" if v > 0.7 else "medium")
        groups[str(v)].append(r)
    return {k: localization_summary(v) for k, v in sorted(groups.items())}


def run_localization(samples, normal_samples, tracker: Tracker, seeds: list[int], quick: bool):
    rng = np.random.default_rng(0)
    results: dict[str, Any] = {"methods": {}, "breakdowns": {}, "per_episode": {}}
    eval_splits = ("test", "test_ood_large")

    # --- heuristics + isolation forest ---------------------------------------------------
    iforest = IsolationForestLocalizer(seed=0).fit(healthy_node_features(normal_samples["train"], rng))
    methods = dict(HEURISTICS)
    methods["isolation_forest"] = iforest
    for name, fn in methods.items():
        entry = {}
        for split in eval_splits:
            summary, ranks = _eval_scores(
                samples[split], lambda s, fn=fn: fn(s.x, s.edge_index, s.kinds, rng), rng
            )
            entry[split] = summary
            if split == "test":
                results["breakdowns"][name] = {
                    k: _breakdown(samples[split], ranks, k) for k in ("fault_type", "intensity", "root_kind")
                }
                results["per_episode"][name] = ranks
        results["methods"][name] = {"kind": "baseline", **entry}
        tracker.log_run(f"loc-{name}", {"method": name}, {f"test_{k}": v for k, v in entry["test"].items()})
        print(
            f"[loc] {name:26s} top1={entry['test']['top1']:.3f} top3={entry['test']['top3']:.3f} "
            f"ood_top3={entry['test_ood_large']['top3']:.3f}"
        )

    # --- GNNs + graph-free ablation --------------------------------------------------------
    epochs = 25 if quick else 80
    trained: dict[str, Any] = {}
    for model in ("graphsage", "gat", "mlp"):
        per_seed: dict[str, list[dict]] = defaultdict(list)
        for seed in seeds:
            cfg = TrainConfig(model=model, seed=seed, epochs=epochs)
            t0 = time.time()
            ranker, info = train_ranker(samples["train"], samples["val"], cfg)
            train_s = time.time() - t0
            for split in eval_splits:
                summary, ranks = _eval_scores(samples[split], ranker.predict_proba, rng)
                per_seed[split].append(summary)
                if split == "test" and seed == seeds[0]:
                    results["breakdowns"][model] = {
                        k: _breakdown(samples[split], ranks, k)
                        for k in ("fault_type", "intensity", "root_kind")
                    }
                    results["per_episode"][model] = ranks
            tracker.log_run(
                f"loc-{model}-s{seed}",
                {**asdict(cfg), "feature_mask": "all"},
                {
                    **{f"test_{k}": v for k, v in per_seed["test"][-1].items()},
                    "best_val_mrr": info["best_val_mrr"],
                    "epochs_run": info["epochs_run"],
                    "train_seconds": train_s,
                },
                history=info["history"],
            )
            if seed == seeds[0]:
                trained[model] = ranker
            print(
                f"[loc] {model:10s} seed={seed} top1={per_seed['test'][-1]['top1']:.3f} "
                f"top3={per_seed['test'][-1]['top3']:.3f} ({train_s:.0f}s, {info['epochs_run']} ep)"
            )
        results["methods"][model] = {
            "kind": "learned",
            "seeds": seeds,
            **{
                split: {
                    m: mean_std([r[m] for r in per_seed[split]])
                    for m in ("top1", "top3", "top5", "mrr", "mean_rank")
                }
                for split in eval_splits
            },
        }
    results["random_top3_expected_test"] = localization_summary(
        [1] * len(samples["test"]), [s.x.shape[0] for s in samples["test"]]
    )["random_top3_expected"]
    return results, trained, iforest


def run_ablations(samples, tracker: Tracker, seeds: list[int], quick: bool) -> dict[str, Any]:
    variants: dict[str, TrainConfig] = {
        "full": TrainConfig(),
        "no_deploy_feature": TrainConfig(feature_mask=feature_mask(["deploy"]).tolist()),
        "no_resource_features": TrainConfig(feature_mask=feature_mask(["resource"]).tolist()),
        "no_latency_features": TrainConfig(feature_mask=feature_mask(["latency"]).tolist()),
        "no_error_features": TrainConfig(feature_mask=feature_mask(["errors"]).tolist()),
        "messages_from_callees_only": TrainConfig(directions=("from_callees",)),
        "messages_from_callers_only": TrainConfig(directions=("from_callers",)),
        "undirected_messages": TrainConfig(directions=("undirected",)),
        "no_graph (MLP)": TrainConfig(model="mlp"),
    }
    out = {}
    for name, base in variants.items():
        tops = defaultdict(list)
        for seed in seeds:
            cfg = replace(base, seed=seed, epochs=25 if quick else 60)
            ranker, info = train_ranker(samples["train"], samples["val"], cfg)
            summary, _ = _eval_scores(samples["test"], ranker.predict_proba, None)
            for m in ("top1", "top3", "mrr"):
                tops[m].append(summary[m])
            tracker.log_run(
                f"ablation-{name}-s{seed}",
                {"variant": name, **asdict(cfg)},
                {f"test_{k}": v for k, v in summary.items()},
            )
        out[name] = {m: mean_std(v) for m, v in tops.items()}
        print(
            f"[ablation] {name:28s} top1={out[name]['top1']['mean']:.3f} top3={out[name]['top3']['mean']:.3f}"
        )
    return out


def run_end_to_end(data, cubes, detector: Detector, ranker, split: str = "test") -> dict[str, Any]:
    """Localization when the onset comes from the calibrated detector instead of the label."""
    ranks, missed = [], 0
    eps = [(ep, c) for ep, c in zip(data[split], cubes[split], strict=True) if ep.fault]
    for ep, cube in eps:
        alarms = _system_alarms(detector, detector.scores(cube))
        hits = [
            t
            for t in range(max(4, ep.fault.start - 1), min(len(alarms), ep.fault.start + DETECT_WINDOW + 1))
            if alarms[t]
        ]
        if not hits:
            missed += 1
            ranks.append(ep.topology.n)  # undetected incident: no localization
            continue
        s = episode_sample(ep, cube, onset=hits[0])
        ranks.append(rank_of(ranker.predict_proba(s), s.root))
    return {"detector": detector.name, "missed_incidents": missed, **localization_summary(ranks)}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--quick", action="store_true", help="tiny dataset, one seed (CI smoke test)")
    ap.add_argument("--seeds", type=int, default=3)
    ap.add_argument("--skip-ablations", action="store_true")
    args = ap.parse_args()

    splits = DEFAULT_SPLITS
    if args.quick:
        splits = [
            SplitConfig(s.name, s.seed_offset, max(3, s.n_topologies // 15), s.min_nodes, s.max_nodes, 4, 1)
            for s in DEFAULT_SPLITS
        ]
    seeds = [0] if args.quick else list(range(args.seeds))
    started = time.time()
    tracker = Tracker(experiment="rca-quick" if args.quick else "rca-suite")

    data = load_or_generate(REPO_ROOT / "data" / "synthetic", splits)
    print({k: len(v) for k, v in data.items()}, f"dataset {time.time() - started:.0f}s")
    cubes = {k: [episode_cube(ep) for ep in v] for k, v in data.items()}
    samples = {
        k: [episode_sample(ep, c) for ep, c in zip(v, cubes[k], strict=True) if ep.fault]
        for k, v in data.items()
    }
    normal_samples = {
        k: [episode_sample(ep, c) for ep, c in zip(v, cubes[k], strict=True) if not ep.fault]
        for k, v in data.items()
    }

    detection, calibrated = run_detection(data, cubes, tracker, args.quick)
    localization, trained, iforest = run_localization(samples, normal_samples, tracker, seeds, args.quick)
    ablations = (
        {}
        if args.skip_ablations
        else run_ablations(samples, tracker, seeds[:2] if not args.quick else seeds, args.quick)
    )
    best_det = max(calibrated.values(), key=lambda d: detection[d.name]["val_event_f1"])
    e2e = {m: run_end_to_end(data, cubes, best_det, trained[m]) for m in ("graphsage", "gat")}

    out_dir = ARTIFACTS / ("quick" if args.quick else "")
    out_dir.mkdir(parents=True, exist_ok=True)
    for name, ranker in trained.items():
        ranker.save(out_dir / f"{name}.pt")
    for fname, obj in (("isolation_forest_localizer.pkl", iforest), ("detectors.pkl", calibrated)):
        with (out_dir / fname).open("wb") as fh:
            pickle.dump(obj, fh)
        write_metadata(out_dir / fname, "sklearn-pickle", {"feature_names": FEATURE_NAMES})
    (out_dir / "detectors.json").write_text(
        json.dumps(
            {
                n: {"threshold": d.threshold, "min_consecutive": d.min_consecutive}
                for n, d in calibrated.items()
            },
            indent=2,
        )
    )

    summary = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "runtime_seconds": round(time.time() - started, 1),
        "quick": args.quick,
        "dataset": {
            "config_hash": config_hash(splits),
            "splits": [asdict(s) for s in splits],
            "episodes": {k: len(v) for k, v in data.items()},
            "fault_episodes": {k: len(v) for k, v in samples.items()},
            "mean_nodes": {k: float(np.mean([s.x.shape[0] for s in v])) for k, v in samples.items()},
        },
        "features": FEATURE_NAMES,
        "detection": detection,
        "best_detector": best_det.name,
        "localization": {k: v for k, v in localization.items() if k != "per_episode"},
        "ablations": ablations,
        "end_to_end": e2e,
    }
    RESULTS.mkdir(parents=True, exist_ok=True)
    name = "summary_quick.json" if args.quick else "summary.json"
    (RESULTS / name).write_text(json.dumps(summary, indent=2))
    (RESULTS / name.replace("summary", "per_episode_ranks")).write_text(
        json.dumps(localization["per_episode"])
    )
    write_manifest(out_dir)
    tracker.log_artifact(RESULTS / name)
    print(f"done in {time.time() - started:.0f}s -> {RESULTS / name}")


if __name__ == "__main__":
    main()
