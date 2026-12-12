"""A minimal state-machine runner for the investigation workflow.

It replaces LangGraph, which was used for exactly this: named nodes that return partial state updates,
fixed edges, conditional edges chosen by a router, and a step limit. Dropping it removed langgraph,
langgraph-sdk and langsmith from the dependencies, and with them orjson, which had four unfixed security
advisories (PYSEC-2026-4403..4406). Semantics kept from LangGraph: each node gets the current state and
returns a dict of keys to overwrite (or None); the result of ``invoke`` is the final state.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

END = "__end__"

Node = Callable[[Any], Mapping[str, Any] | None]
Router = Callable[[Any], str]


class RecursionLimit(RuntimeError):
    """The workflow took more steps than allowed (a loop that never reaches END)."""


class Workflow:
    def __init__(self) -> None:
        self.nodes: dict[str, Node] = {}
        self.edges: dict[str, str] = {}
        self.routers: dict[str, tuple[Router, frozenset[str]]] = {}
        self.entry: str | None = None

    def add_node(self, name: str, fn: Node) -> None:
        if name in self.nodes or name == END:
            raise ValueError(f"duplicate or reserved node name {name!r}")
        self.nodes[name] = fn

    def set_entry_point(self, name: str) -> None:
        self.entry = name

    def add_edge(self, src: str, dst: str) -> None:
        self.edges[src] = dst

    def add_conditional_edges(self, src: str, router: Router, targets: list[str]) -> None:
        self.routers[src] = (router, frozenset(targets))

    def compile(self) -> Workflow:
        """Check the wiring once, before anything runs."""
        known = set(self.nodes) | {END}
        if self.entry not in self.nodes:
            raise ValueError(f"entry point {self.entry!r} is not a node")
        for src in set(self.edges) | set(self.routers):
            if src not in self.nodes:
                raise ValueError(f"edge from unknown node {src!r}")
            if src in self.edges and src in self.routers:
                raise ValueError(f"node {src!r} has both a fixed and a conditional edge")
        for dst in self.edges.values():
            if dst not in known:
                raise ValueError(f"edge to unknown node {dst!r}")
        for _, targets in self.routers.values():
            if not targets <= known:
                raise ValueError(f"router targets unknown nodes: {sorted(targets - known)}")
        missing = set(self.nodes) - set(self.edges) - set(self.routers)
        if missing:
            raise ValueError(f"nodes with no outgoing edge: {sorted(missing)}")
        return self

    def invoke(self, state: Mapping[str, Any], config: Mapping[str, Any] | None = None) -> dict[str, Any]:
        limit = int((config or {}).get("recursion_limit", 25))
        current: dict[str, Any] = dict(state)
        node = self.entry
        steps = 0
        while node != END:
            steps += 1
            if steps > limit:
                raise RecursionLimit(f"no END after {limit} steps (last node {node!r})")
            assert node is not None
            update = self.nodes[node](current)
            if update:
                current.update(update)
            if node in self.routers:
                router, targets = self.routers[node]
                nxt = router(current)
                if nxt not in targets:
                    raise ValueError(f"router of {node!r} returned undeclared target {nxt!r}")
                node = nxt
            else:
                node = self.edges[node]
        return current
