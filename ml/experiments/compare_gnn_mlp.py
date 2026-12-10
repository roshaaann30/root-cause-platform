"""Does the graph neural network earn its place? A controlled GraphSAGE / GAT / MLP comparison.

    python -m ml.experiments.compare_gnn_mlp            # ~25 min on 2 CPU cores
    python -m ml.experiments.compare_gnn_mlp --quick    # smoke run

Protocol (identical for every model)
------------------------------------
* Same dataset and topology-disjoint splits as the main suite (train / val / test / test_ood_large),
  same features, same scaler fitted on train, same listwise loss, same early stopping on val MRR.
* Hyperparameters: a small grid (hidden x layers) per model, selected on **validation** MRR with seed 0.
  The test splits are never used for selection.
* Final models: the selected config trained with 5 seeds.
* Control for "does the graph carry information?": GraphSAGE trained and evaluated on graphs whose edges
  are randomly rewired (same node count and edge count, structure destroyed).
* Metrics: top-1/top-3/MRR (ranking), pooled node-level ROC-AUC and average precision (root vs not),
  train/val/test MRR (overfitting gap), in-distribution vs larger out-of-distribution graphs,
  training time, parameter count, CPU inference latency per incident (median / p95).
* Statistics: mean +- std over seeds with t-based 95% CIs; per-seed paired McNemar exact tests on top-1
  correctness (GraphSAGE vs MLP, same episodes); paired bootstrap CI of the per-episode reciprocal-rank
  difference averaged over seeds.

Writes ml/experiments/results/gnn_vs_mlp.json; docs/ML_MODEL_COMPARISON.md reports it.
"""

from __future__ import annotations

import argparse
import json
import math
import time
from dataclasses import asdict, replace
from typing import Any

import numpy as np
import torch
from scipy import stats
from sklearn.metrics import average_precision_score, roc_auc_score

from ml.evaluation.metrics import localization_summary, rank_of
from ml.experiments.prep import episode_cube, episode_sample
from ml.gnn.train import GraphSample, TrainConfig, train_ranker
from ml.simulation.dataset import DEFAULT_SPLITS, SplitConfig, load_or_generate
from rcp.config import REPO_ROOT

OUT = REPO_ROOT / "ml" / "experiments" / "results" / "gnn_vs_mlp.json"
GRID = [{"hidden": h, "layers": nl} for h in (32, 64) for nl in (2, 3)]


def rewire(s: GraphSample, rng: np.random.Generator) -> GraphSample:
    """Same nodes, same number of edges, random endpoints (no self loops): structure destroyed."""
    n, e = s.x.shape[0], s.edge_index.shape[1]
    src = rng.integers(0, n, e)
    dst = (src + rng.integers(1, n, e)) % n
    return replace(s, edge_index=np.stack([src, dst]))


def evaluate(ranker, samples: list[GraphSample]) -> dict[str, Any]:
    ranks, scores, labels, lat = [], [], [], []
    for s in samples:
        t0 = time.perf_counter()
        p = ranker.predict_proba(s)
        lat.append((time.perf_counter() - t0) * 1000)
        ranks.append(rank_of(p, s.root))
        y = np.zeros(len(p))
        y[s.root] = 1
        scores.append(p)
        labels.append(y)
    sc, lb = np.concatenate(scores), np.concatenate(labels)
    out = localization_summary(ranks)
    out |= {
        "roc_auc": float(roc_auc_score(lb, sc)),
        "avg_precision": float(average_precision_score(lb, sc)),
        "latency_ms_median": float(np.median(lat)),
        "latency_ms_p95": float(np.percentile(lat, 95)),
    }
    return {"summary": out, "ranks": ranks}


def ci_t(values: list[float]) -> dict[str, Any]:
    a = np.asarray(values, float)
    m, sd = float(a.mean()), float(a.std(ddof=1)) if len(a) > 1 else 0.0
    h = float(stats.t.ppf(0.975, len(a) - 1) * sd / math.sqrt(len(a))) if len(a) > 1 else 0.0
    return {"mean": round(m, 4), "std": round(sd, 4), "ci95": [round(m - h, 4), round(m + h, 4)], "n": len(a)}


def mcnemar(a_ok: list[bool], b_ok: list[bool]) -> dict[str, Any]:
    b = sum(x and not y for x, y in zip(a_ok, b_ok, strict=True))  # a right, b wrong
    c = sum(y and not x for x, y in zip(a_ok, b_ok, strict=True))
    p = float(stats.binomtest(b, b + c, 0.5).pvalue) if b + c else 1.0
    return {"a_only_correct": b, "b_only_correct": c, "p_value": round(p, 4)}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--quick", action="store_true")
    ap.add_argument("--seeds", type=int, default=5)
    args = ap.parse_args()
    splits = DEFAULT_SPLITS
    if args.quick:
        splits = [
            SplitConfig(s.name, s.seed_offset, max(3, s.n_topologies // 15), s.min_nodes, s.max_nodes, 4, 1)
            for s in DEFAULT_SPLITS
        ]
    torch.set_num_threads(max(1, torch.get_num_threads()))
    data = load_or_generate(REPO_ROOT / "data" / "synthetic", splits)
    samples = {k: [episode_sample(ep, episode_cube(ep)) for ep in v if ep.fault] for k, v in data.items()}
    rng = np.random.default_rng(123)
    rewired = {k: [rewire(s, rng) for s in v] for k, v in samples.items()}
    epochs = 20 if args.quick else 80
    seeds = list(range(2 if args.quick else args.seeds))
    models = {"graphsage": samples, "gat": samples, "mlp": samples, "graphsage_rewired_edges": rewired}

    # 1. hyperparameter selection on validation MRR (seed 0)
    selected: dict[str, dict] = {}
    tuning: dict[str, list] = {}
    for name, data_k in models.items():
        kind = name.split("_")[0]
        rows = []
        for hp in GRID[:2] if args.quick else GRID:
            cfg = TrainConfig(model=kind, seed=0, epochs=epochs, hidden=hp["hidden"], layers=hp["layers"])
            _, info = train_ranker(data_k["train"], data_k["val"], cfg)
            rows.append({**hp, "val_mrr": round(info["best_val_mrr"], 4)})
        tuning[name] = rows
        selected[name] = max(rows, key=lambda r: r["val_mrr"])
        print(f"[tune] {name:24s} -> {selected[name]}", flush=True)

    # 2. final models: selected config x seeds
    results: dict[str, Any] = {}
    per_episode_rr: dict[str, list[np.ndarray]] = {}
    top1_ok: dict[str, list[list[bool]]] = {}
    for name, data_k in models.items():
        kind = name.split("_")[0]
        hp = {k: selected[name][k] for k in ("hidden", "layers")}
        rows = []
        per_episode_rr[name], top1_ok[name] = [], []
        for seed in seeds:
            cfg = TrainConfig(model=kind, seed=seed, epochs=epochs, hidden=hp["hidden"], layers=hp["layers"])
            t0 = time.time()
            ranker, info = train_ranker(data_k["train"], data_k["val"], cfg)
            train_s = time.time() - t0
            ev = {
                split: evaluate(ranker, data_k[split]) for split in ("train", "val", "test", "test_ood_large")
            }
            rows.append(
                {
                    "seed": seed,
                    "train_seconds": round(train_s, 2),
                    "epochs_run": info["epochs_run"],
                    "params": int(sum(p.numel() for p in ranker.model.parameters())),
                    **{
                        f"{split}_{m}": ev[split]["summary"][m]
                        for split in ev
                        for m in ("top1", "top3", "mrr", "roc_auc", "avg_precision")
                    },
                    "test_latency_ms_median": ev["test"]["summary"]["latency_ms_median"],
                    "test_latency_ms_p95": ev["test"]["summary"]["latency_ms_p95"],
                }
            )
            per_episode_rr[name].append(1 / np.asarray(ev["test"]["ranks"], float))
            top1_ok[name].append([r == 1 for r in ev["test"]["ranks"]])
            print(
                f"[final] {name:24s} seed={seed} test_top1={rows[-1]['test_top1']:.3f} "
                f"ood_top1={rows[-1]['test_ood_large_top1']:.3f} ({train_s:.0f}s)",
                flush=True,
            )
        agg = {k: ci_t([r[k] for r in rows]) for k in rows[0] if k != "seed"}
        agg["overfit_gap_train_minus_test_mrr"] = ci_t([r["train_mrr"] - r["test_mrr"] for r in rows])
        results[name] = {
            "config": {
                **hp,
                **{
                    k: v
                    for k, v in asdict(TrainConfig()).items()
                    if k in ("dropout", "lr", "weight_decay", "patience")
                },
            },
            "per_seed": rows,
            "aggregate": agg,
        }

    # 3. paired statistics, GraphSAGE vs MLP (and GraphSAGE vs its rewired control)
    def paired(a: str, b: str) -> dict[str, Any]:
        rr_diff = np.mean(per_episode_rr[a], axis=0) - np.mean(per_episode_rr[b], axis=0)
        brng = np.random.default_rng(0)
        boots = [float(brng.choice(rr_diff, len(rr_diff)).mean()) for _ in range(5000)]
        return {
            "mcnemar_top1_per_seed": [mcnemar(x, y) for x, y in zip(top1_ok[a], top1_ok[b], strict=True)],
            "mean_rr_difference": round(float(rr_diff.mean()), 4),
            "mean_rr_difference_ci95": [
                round(float(np.percentile(boots, 2.5)), 4),
                round(float(np.percentile(boots, 97.5)), 4),
            ],
            "seed_level_top1_ttest_p": round(
                float(
                    stats.ttest_rel(
                        [r["test_top1"] for r in results[a]["per_seed"]],
                        [r["test_top1"] for r in results[b]["per_seed"]],
                    ).pvalue
                ),
                4,
            )
            if len(seeds) > 1
            else None,
        }

    comparisons = {
        "graphsage_vs_mlp": paired("graphsage", "mlp"),
        "gat_vs_mlp": paired("gat", "mlp"),
        "graphsage_vs_rewired": paired("graphsage", "graphsage_rewired_edges"),
    }
    g, m = results["graphsage"]["aggregate"], results["mlp"]["aggregate"]
    diff = g["test_top1"]["mean"] - m["test_top1"]["mean"]
    significant = any(
        x["p_value"] < 0.05 and x["a_only_correct"] > x["b_only_correct"]
        for x in comparisons["graphsage_vs_mlp"]["mcnemar_top1_per_seed"]
    )
    gnn_wins = diff >= 0.01 and significant
    decision = {
        "rule": "GNN stays default only if its mean test top-1 beats the MLP by >= 1 point AND the paired "
        "McNemar test is significant (p < 0.05) for at least one seed; otherwise the cheaper MLP is default",
        "graphsage_minus_mlp_test_top1": round(diff, 4),
        "default_model": "graphsage" if gnn_wins else "mlp",
    }
    out = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "quick": args.quick,
        "torch": torch.__version__,
        "cpu_threads": torch.get_num_threads(),
        "seeds": seeds,
        "epochs": epochs,
        "dataset": {k: len(v) for k, v in samples.items()},
        "grid": GRID,
        "tuning": tuning,
        "results": results,
        "comparisons": comparisons,
        "decision": decision,
    }
    OUT.with_name("gnn_vs_mlp_quick.json" if args.quick else OUT.name).write_text(json.dumps(out, indent=1))
    print(json.dumps(decision, indent=1))


if __name__ == "__main__":
    main()
