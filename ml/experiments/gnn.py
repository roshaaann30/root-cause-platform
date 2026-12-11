"""Experimental graph neural network rankers (GraphSAGE, GATv2), kept for the model comparison only.

Edges point caller -> callee. Faults propagate *against* call direction (callers inherit callee symptoms),
so each model receives messages along both directions with separate parameters (or an explicit direction
attribute for attention). They share the backbone of the serving MLP so the comparison isolates message
passing. Result: no improvement over the MLP (docs/ML_MODEL_COMPARISON.md), hence not used at runtime.
"""

from __future__ import annotations

import torch
from torch import nn
from torch_geometric.nn import GATv2Conv, SAGEConv

from ml.gnn.models import _Backbone


class DirectionalSAGELayer(nn.Module):
    def __init__(self, dim: int, directions: tuple[str, ...]) -> None:
        super().__init__()
        self.directions = directions
        self.self_lin = nn.Linear(dim, dim)
        self.convs = nn.ModuleDict(
            {d: SAGEConv(dim, dim, aggr=["mean", "max"], root_weight=False) for d in directions}
        )

    def forward(self, x: torch.Tensor, edge_index: torch.Tensor) -> torch.Tensor:
        h = self.self_lin(x)
        rev = edge_index.flip(0)
        for d, conv in self.convs.items():
            if d == "from_callers":
                h = h + conv(x, edge_index)
            elif d == "from_callees":
                h = h + conv(x, rev)
            elif d == "undirected":
                h = h + conv(x, torch.cat([edge_index, rev], dim=1))
        return h


class GraphSAGERanker(_Backbone):
    def __init__(
        self,
        in_dim: int,
        hidden: int = 64,
        layers: int = 3,
        dropout: float = 0.1,
        directions: tuple[str, ...] = ("from_callers", "from_callees"),
    ) -> None:
        super().__init__(in_dim, hidden, layers, dropout)
        self.convs = nn.ModuleList([DirectionalSAGELayer(hidden, directions) for _ in range(layers)])

    def layer(self, i, x, edge_index):
        return self.convs[i](x, edge_index)


class GATRanker(_Backbone):
    def __init__(
        self, in_dim: int, hidden: int = 64, layers: int = 3, dropout: float = 0.1, heads: int = 4
    ) -> None:
        super().__init__(in_dim, hidden, layers, dropout)
        self.convs = nn.ModuleList(
            [
                GATv2Conv(
                    hidden, hidden // heads, heads=heads, edge_dim=2, add_self_loops=True, fill_value="mean"
                )
                for _ in range(layers)
            ]
        )

    def layer(self, i, x, edge_index):
        rev = edge_index.flip(0)
        ei = torch.cat([edge_index, rev], dim=1)
        e = edge_index.size(1)
        attr = torch.zeros(2 * e, 2, device=x.device)
        attr[:e, 0] = 1.0  # message from caller
        attr[e:, 1] = 1.0  # message from callee
        return self.convs[i](x, ei, attr)


def build_gnn(kind: str, in_dim: int, **kw) -> nn.Module:
    if kind == "graphsage":
        return GraphSAGERanker(in_dim, **kw)
    if kind == "gat":
        return GATRanker(in_dim, **kw)
    raise ValueError(kind)
