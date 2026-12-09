"""Error analysis on the cached test split with the saved seed-0 models.

    python -m ml.experiments.error_analysis   ->  ml/experiments/results/error_analysis.json
"""

from __future__ import annotations

import json
from collections import defaultdict

import numpy as np

from ml.baselines.localization import HEURISTICS, anomaly_strength
from ml.evaluation.metrics import rank_of
from ml.experiments.prep import episode_cube, episode_sample
from ml.experiments.run_experiments import ARTIFACTS, RESULTS
from ml.gnn.train import Ranker
from ml.simulation.dataset import load_or_generate
from rcp.config import REPO_ROOT


def main() -> None:
    data = load_or_generate(REPO_ROOT / "data" / "synthetic")
    eps = [e for e in data["test"] if e.fault]
    samples = [episode_sample(e, episode_cube(e)) for e in eps]
    rankers = {m: Ranker.load(ARTIFACTS / f"{m}.pt") for m in ("graphsage", "mlp")}
    rng = np.random.default_rng(0)
    by_variant: dict[str, dict[str, list[bool]]] = defaultdict(lambda: defaultdict(list))
    root_not_most_anomalous: dict[str, list[bool]] = defaultdict(list)
    for ep, s in zip(eps, samples, strict=True):
        assert ep.fault is not None
        variant = ep.fault.variant if ep.fault.variant in ("amplify", "co_located") else "plain"
        for name in ("graph_deepest_anomalous", "graph_pagerank"):
            by_variant[variant][name].append(rank_of(HEURISTICS[name](s.x, s.edge_index, s.kinds, rng), s.root) == 1)
        for name, r in rankers.items():
            by_variant[variant][name].append(rank_of(r.predict_proba(s), s.root) == 1)
        a = anomaly_strength(s.x)
        root_not_most_anomalous[ep.fault.fault_type].append(bool(a[s.root] < a.max() - 1e-9))
    out = {
        "top1_by_variant": {v: {m: {"top1": float(np.mean(x)), "n": len(x)} for m, x in d.items()}
                            for v, d in by_variant.items()},
        "root_not_most_anomalous_rate_by_fault_type": {k: float(np.mean(v)) for k, v in
                                                       sorted(root_not_most_anomalous.items())},
    }
    (RESULTS / "error_analysis.json").write_text(json.dumps(out, indent=2))
    print(json.dumps(out, indent=2))


if __name__ == "__main__":
    main()
