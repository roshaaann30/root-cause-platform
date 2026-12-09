import numpy as np

from ml.experiments.prep import episode_cube, episode_sample
from ml.features import FEATURE_NAMES, feature_mask
from ml.simulation.dataset import SplitConfig, config_hash, generate_split
from ml.simulation.simulator import FAULT_TYPES, choose_fault, simulate_episode
from ml.simulation.topology import generate_topology


def test_topology_is_a_dag_with_databases_as_leaves():
    rng = np.random.default_rng(3)
    topo = generate_topology(rng, 15, "t")
    order = topo.topo_order()
    pos = {v: i for i, v in enumerate(order)}
    assert all(pos[e.src] < pos[e.dst] for e in topo.edges)
    assert all(not topo.callees(v) for v, k in enumerate(topo.kinds) if k == "database")


def test_simulation_is_deterministic_and_labelled():
    def run():
        rng = np.random.default_rng(11)
        topo = generate_topology(rng, 10, "t")
        f = choose_fault(topo, rng, 30, "error_burst")
        return simulate_episode(topo, rng, f, "e")

    a, b = run(), run()
    assert a.windows.equals(b.windows)
    assert a.fault.fault_type == "error_burst" and 0 <= a.fault.root < a.topology.n


def test_error_fault_raises_root_error_rate():
    rng = np.random.default_rng(5)
    topo = generate_topology(rng, 10, "t")
    f = choose_fault(topo, rng, 30, "error_burst")
    f.intensity = 1.0
    ep = simulate_episode(topo, rng, f, "e", confounders=False)
    w = ep.windows[ep.windows.service == ep.root_name]
    rate = (w.error_count / w.request_count).to_numpy()
    assert rate[f.start + 1 :].mean() > rate[: f.start].mean() + 0.3


def test_splits_use_disjoint_topologies():
    a = generate_split(SplitConfig("a", 1, 2, 8, 9, 1, 0))
    b = generate_split(SplitConfig("b", 2, 2, 8, 9, 1, 0))
    assert not {e.topology.topology_id for e in a} & {e.topology.topology_id for e in b}
    assert config_hash([SplitConfig("a", 1, 2, 8, 9)]) != config_hash([SplitConfig("a", 1, 3, 8, 9)])


def test_feature_matrix_shape_and_root_signal():
    rng = np.random.default_rng(9)
    topo = generate_topology(rng, 12, "t")
    f = choose_fault(topo, rng, 30, "latency")
    f.intensity = 1.0
    ep = simulate_episode(topo, rng, f, "e", confounders=False)
    s = episode_sample(ep, episode_cube(ep))
    assert s.x.shape == (12, len(FEATURE_NAMES)) and np.isfinite(s.x).all()
    zi = FEATURE_NAMES.index("z_lat_p95")
    assert s.x[f.root, zi] > 1.0


def test_feature_mask_drops_groups():
    m = feature_mask(["deploy"])
    assert not m[FEATURE_NAMES.index("deploy_recent")] and m.sum() == len(FEATURE_NAMES) - 1
    assert FAULT_TYPES  # sanity
