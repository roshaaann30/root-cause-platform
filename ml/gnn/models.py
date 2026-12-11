"""Ranking model for root-cause localization: score every service of an incident, softmax over the graph.

The serving model is the MLP over per-node features (which already include neighbourhood features computed
in ``ml/features.py``). In a controlled 5-seed comparison GraphSAGE and GAT gave no improvement over it
(docs/ML_MODEL_COMPARISON.md), so they live in ``ml/experiments/gnn.py`` and are not used at runtime.
"""

from __future__ import annotations

import torch
from torch import nn
from torch_geometric.utils import softmax


class _Backbone(nn.Module):
    def __init__(self, in_dim: int, hidden: int, layers: int, dropout: float) -> None:
        super().__init__()
        self.inp = nn.Sequential(nn.Linear(in_dim, hidden), nn.ELU())
        self.norms = nn.ModuleList([nn.LayerNorm(hidden) for _ in range(layers)])
        self.dropout = nn.Dropout(dropout)
        self.out = nn.Sequential(nn.Linear(hidden, hidden // 2), nn.ELU(), nn.Linear(hidden // 2, 1))

    def layer(self, i: int, x: torch.Tensor, edge_index: torch.Tensor) -> torch.Tensor:  # pragma: no cover
        raise NotImplementedError

    def forward(self, x: torch.Tensor, edge_index: torch.Tensor) -> torch.Tensor:
        h = self.inp(x)
        for i, norm in enumerate(self.norms):
            h = norm(h + self.dropout(nn.functional.elu(self.layer(i, h, edge_index))))
        return self.out(h).squeeze(-1)


class MLPRanker(_Backbone):
    """Graph-free ablation: the same backbone with message passing removed."""

    def __init__(self, in_dim: int, hidden: int = 64, layers: int = 3, dropout: float = 0.1) -> None:
        super().__init__(in_dim, hidden, layers, dropout)
        self.lins = nn.ModuleList([nn.Linear(hidden, hidden) for _ in range(layers)])

    def layer(self, i, x, edge_index):
        return self.lins[i](x)


def graph_nll(logits: torch.Tensor, batch: torch.Tensor, root_mask: torch.Tensor) -> torch.Tensor:
    """Listwise loss: negative log-softmax (over each graph's nodes) of the true root."""
    prob = softmax(logits, batch)
    return -(torch.log(prob[root_mask] + 1e-12)).mean()


def build_model(kind: str, in_dim: int, **kw) -> nn.Module:
    if kind == "mlp":
        return MLPRanker(in_dim, **kw)
    if kind in ("graphsage", "gat"):  # experiments only
        from ml.experiments.gnn import build_gnn

        return build_gnn(kind, in_dim, **kw)
    raise ValueError(kind)
