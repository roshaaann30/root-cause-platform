"""Random microservice topologies (layered call DAGs) for the labeled dataset generator."""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np


@dataclass
class Edge:
    src: int
    dst: int
    call_prob: float  # probability a request to src calls dst
    timeout_ms: float  # src's client timeout for dst
    retries: int  # src retries failed calls to dst
    fallback_p: float  # probability src degrades gracefully when dst fails


@dataclass
class Topology:
    topology_id: str
    names: list[str]
    kinds: list[str]  # gateway | service | database
    self_latency_ms: np.ndarray  # median self time per node
    latency_sigma: np.ndarray  # lognormal sigma per node
    base_error: np.ndarray
    parallel: np.ndarray  # bool: callees invoked concurrently (latency = max) vs sequentially (sum)
    entry_rps: float
    edges: list[Edge] = field(default_factory=list)

    @property
    def n(self) -> int:
        return len(self.names)

    def callees(self, v: int) -> list[Edge]:
        return [e for e in self.edges if e.src == v]

    def callers(self, v: int) -> list[Edge]:
        return [e for e in self.edges if e.dst == v]

    def topo_order(self) -> list[int]:
        indeg = np.zeros(self.n, dtype=int)
        for e in self.edges:
            indeg[e.dst] += 1
        order, stack = [], [v for v in range(self.n) if indeg[v] == 0]
        while stack:
            v = stack.pop()
            order.append(v)
            for e in self.callees(v):
                indeg[e.dst] -= 1
                if indeg[e.dst] == 0:
                    stack.append(e.dst)
        assert len(order) == self.n, "topology must be a DAG"
        return order

    def edge_index(self) -> np.ndarray:
        return np.array([[e.src for e in self.edges], [e.dst for e in self.edges]], dtype=np.int64)


_SERVICE_WORDS = [
    "auth",
    "cart",
    "checkout",
    "search",
    "recommend",
    "pricing",
    "shipping",
    "billing",
    "profile",
    "review",
    "media",
    "notify",
    "ledger",
    "quote",
    "promo",
    "geo",
    "fraud",
    "session",
    "catalog",
    "orders",
    "payments",
    "inventory",
    "tax",
    "wishlist",
    "loyalty",
    "audit",
    "export",
    "report",
]
_DB_WORDS = ["postgres", "redis", "mongo", "kafka", "elastic", "mysql", "cassandra", "memcache"]


def generate_topology(rng: np.random.Generator, n_nodes: int, topology_id: str) -> Topology:
    n_db = max(1, int(round(n_nodes * rng.uniform(0.15, 0.3))))
    n_entry = 1 if n_nodes < 14 else int(rng.integers(1, 3))
    n_mid = n_nodes - n_db - n_entry
    n_layers = int(rng.integers(2, 4))
    # assign middle services to layers 1..n_layers
    mid_layers = np.sort(rng.integers(1, n_layers + 1, size=n_mid))
    mid_layers[: min(n_layers, n_mid)] = np.arange(1, min(n_layers, n_mid) + 1)  # every layer non-empty
    mid_layers = np.sort(mid_layers)
    layers = [0] * n_entry + list(mid_layers) + [n_layers + 1] * n_db
    kinds = ["gateway"] * n_entry + ["service"] * n_mid + ["database"] * n_db

    words = rng.permutation(_SERVICE_WORDS)
    names = [f"gateway-{i}" if n_entry > 1 else "gateway" for i in range(n_entry)]
    names += [f"{words[i % len(words)]}{'' if i < len(words) else i}" for i in range(n_mid)]
    dbw = rng.permutation(_DB_WORDS)
    names += [f"{dbw[i % len(dbw)]}-{i}" for i in range(n_db)]

    n = n_nodes
    self_lat = np.where(
        np.array(kinds) == "database", rng.lognormal(np.log(4), 0.5, n), rng.lognormal(np.log(12), 0.6, n)
    )
    edges: dict[tuple[int, int], Edge] = {}

    def add_edge(src: int, dst: int) -> None:
        if (src, dst) in edges or src == dst:
            return
        edges[(src, dst)] = Edge(
            src=src,
            dst=dst,
            call_prob=float(rng.uniform(0.35, 1.0)),
            timeout_ms=float(rng.uniform(600, 2000)),
            retries=int(rng.choice([0, 0, 1, 2])),
            fallback_p=float(rng.choice([0.0, 0.0, 0.0, rng.uniform(0.5, 0.95)])),
        )

    layer_arr = np.array(layers)
    for v in range(n):
        if layer_arr[v] == 0:
            continue
        # at least one caller from a shallower, non-database layer
        cands = np.where((layer_arr < layer_arr[v]) & (np.array(kinds) != "database"))[0]
        add_edge(int(rng.choice(cands)), v)
    for v in range(n):
        if kinds[v] == "database":
            continue
        deeper = np.where(layer_arr > layer_arr[v])[0]
        if len(deeper) == 0:
            continue
        k = int(rng.integers(1, min(3, len(deeper)) + 1))
        for dst in rng.choice(deeper, size=k, replace=False):
            add_edge(v, int(dst))
    # every non-database service talks to something (avoid accidental leaves)
    for v in range(n):
        if kinds[v] != "database" and not any(e.src == v for e in edges.values()):
            dbs = [i for i in range(n) if kinds[i] == "database"]
            add_edge(v, int(rng.choice(dbs)))

    return Topology(
        topology_id=topology_id,
        names=names,
        kinds=kinds,
        self_latency_ms=self_lat,
        latency_sigma=rng.uniform(0.25, 0.6, n),
        base_error=rng.uniform(0.0, 0.004, n),
        parallel=rng.random(n) < 0.3,
        entry_rps=float(rng.uniform(40, 160)),
        edges=list(edges.values()),
    )
