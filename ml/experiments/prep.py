"""Turn simulated episodes into metric cubes and localization graph samples."""

from __future__ import annotations

import numpy as np

from ml.features import MetricCube, build_cube, node_features
from ml.gnn.train import GraphSample
from ml.simulation.simulator import Episode


def episode_cube(ep: Episode) -> MetricCube:
    return build_cube(ep.windows, ep.topology.names)


def episode_sample(ep: Episode, cube: MetricCube, onset: int | None = None) -> GraphSample:
    topo = ep.topology
    ei = topo.edge_index()
    t0 = onset if onset is not None else (ep.fault.start if ep.fault else len(cube.times) // 2)
    x = node_features(cube, topo.kinds, ei, t0)
    return GraphSample(
        x=x,
        edge_index=ei,
        kinds=topo.kinds,
        names=topo.names,
        root=ep.fault.root if ep.fault else None,
        meta={
            "episode_id": ep.episode_id,
            "fault_type": ep.fault.fault_type if ep.fault else None,
            "intensity": ep.fault.intensity if ep.fault else None,
            "root_kind": topo.kinds[ep.fault.root] if ep.fault else None,
            "n_nodes": topo.n,
            "onset": t0,
            "confounders": [c["type"] for c in ep.confounders],
        },
    )


def healthy_node_features(
    samples: list[GraphSample], rng: np.random.Generator, per_graph: int = 6
) -> np.ndarray:
    """Feature rows of non-root nodes, used to fit unsupervised node-outlier models."""
    rows = []
    for s in samples:
        idx = [i for i in range(s.x.shape[0]) if i != s.root]
        rows.append(s.x[rng.choice(idx, size=min(per_graph, len(idx)), replace=False)])
    return np.concatenate(rows)
