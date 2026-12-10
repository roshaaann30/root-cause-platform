"""Labeled dataset generation with topology-disjoint splits.

Leakage prevention: every split is generated from its own disjoint range of topology seeds,
so no service graph (or its parameters) seen during training appears in validation or test.
An additional out-of-distribution split uses *larger* graphs than any training graph.
"""

from __future__ import annotations

import hashlib
import json
import pickle
from dataclasses import asdict, dataclass
from pathlib import Path

import numpy as np

from ml.simulation.simulator import FAULT_TYPES, SIMULATOR_VERSION, Episode, choose_fault, simulate_episode
from ml.simulation.topology import generate_topology


@dataclass(frozen=True)
class SplitConfig:
    name: str
    seed_offset: int
    n_topologies: int
    min_nodes: int
    max_nodes: int
    fault_episodes_per_topology: int = 8
    normal_episodes_per_topology: int = 2
    n_windows: int = 30


DEFAULT_SPLITS = [
    SplitConfig("train", 10_000, 120, 8, 20),
    SplitConfig("val", 20_000, 30, 8, 20),
    SplitConfig("test", 30_000, 40, 8, 20),
    SplitConfig("test_ood_large", 40_000, 20, 24, 32),
]


def generate_split(cfg: SplitConfig) -> list[Episode]:
    episodes: list[Episode] = []
    for t in range(cfg.n_topologies):
        rng = np.random.default_rng(cfg.seed_offset + t)
        n_nodes = int(rng.integers(cfg.min_nodes, cfg.max_nodes + 1))
        topo = generate_topology(rng, n_nodes, f"{cfg.name}-topo{t:03d}")
        # balanced fault types per topology (cycled), randomized roots/intensities
        types = [FAULT_TYPES[(t + i) % len(FAULT_TYPES)] for i in range(cfg.fault_episodes_per_topology)]
        for i, ft in enumerate(types):
            fault = choose_fault(topo, rng, cfg.n_windows, ft)
            episodes.append(simulate_episode(topo, rng, fault, f"{topo.topology_id}-f{i}", cfg.n_windows))
        for i in range(cfg.normal_episodes_per_topology):
            episodes.append(simulate_episode(topo, rng, None, f"{topo.topology_id}-n{i}", cfg.n_windows))
    return episodes


def config_hash(splits: list[SplitConfig]) -> str:
    payload = {"simulator": SIMULATOR_VERSION, "splits": [asdict(s) for s in splits]}
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()[:12]


def load_or_generate(out_dir: Path, splits: list[SplitConfig] | None = None) -> dict[str, list[Episode]]:
    splits = splits or DEFAULT_SPLITS
    out_dir.mkdir(parents=True, exist_ok=True)
    h = config_hash(splits)
    path = out_dir / f"dataset-{h}.pkl"
    if path.exists():
        from ml.artifacts import ModelCompatibilityError, ModelIntegrityError, verify_artifact

        try:
            verify_artifact(path)  # cache is only unpickled if its sha256 matches what we wrote
            with path.open("rb") as fh:
                return pickle.load(fh)  # nosec B301 - sha256-verified local cache
        except (ModelIntegrityError, ModelCompatibilityError):
            path.unlink()  # unverifiable cache: regenerate deterministically from the seeds
    data = {cfg.name: generate_split(cfg) for cfg in splits}
    with path.open("wb") as fh:
        pickle.dump(data, fh)
    from ml.artifacts import write_metadata

    write_metadata(path, "dataset-cache", {"config_hash": h})
    meta = {
        "config_hash": h,
        "splits": [asdict(s) for s in splits],
        "counts": {
            name: {
                "episodes": len(eps),
                "fault_episodes": sum(e.fault is not None for e in eps),
                "topologies": len({e.topology.topology_id for e in eps}),
                "fault_types": {
                    ft: sum(1 for e in eps if e.fault and e.fault.fault_type == ft) for ft in FAULT_TYPES
                },
                "mean_nodes": float(np.mean([e.topology.n for e in eps])),
            }
            for name, eps in data.items()
        },
    }
    (out_dir / f"dataset-{h}.json").write_text(json.dumps(meta, indent=2))
    return data
