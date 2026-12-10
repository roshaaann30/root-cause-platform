"""Training / inference utilities for the GNN rankers."""

from __future__ import annotations

import json
import pickle
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
import torch
from torch_geometric.data import Data
from torch_geometric.loader import DataLoader
from torch_geometric.utils import softmax

from ml.artifacts import RETRAIN_HINT, ModelCompatibilityError, verify_artifact, write_metadata
from ml.features import FEATURE_NAMES
from ml.gnn.models import build_model, graph_nll


@dataclass
class GraphSample:
    """One incident graph: node features, call edges and the true root (or None if unknown)."""

    x: np.ndarray
    edge_index: np.ndarray
    kinds: list[str]
    names: list[str]
    root: int | None
    meta: dict = field(default_factory=dict)


@dataclass
class TrainConfig:
    model: str = "graphsage"
    hidden: int = 64
    layers: int = 3
    dropout: float = 0.1
    lr: float = 3e-3
    weight_decay: float = 1e-4
    epochs: int = 80
    patience: int = 15
    batch_size: int = 32
    seed: int = 0
    directions: tuple[str, ...] = ("from_callers", "from_callees")
    feature_mask: list[bool] | None = None


class Scaler:
    def __init__(self, mean: np.ndarray, std: np.ndarray) -> None:
        self.mean, self.std = mean, std

    @classmethod
    def fit(cls, xs: list[np.ndarray]) -> Scaler:
        X = np.concatenate(xs)
        return cls(X.mean(0), X.std(0) + 1e-6)

    def __call__(self, x: np.ndarray) -> np.ndarray:
        return ((x - self.mean) / self.std).astype(np.float32)


def _mask(cfg: TrainConfig) -> np.ndarray:
    return np.array(cfg.feature_mask) if cfg.feature_mask is not None else np.ones(len(FEATURE_NAMES), bool)


def to_data(s: GraphSample, scaler: Scaler, mask: np.ndarray) -> Data:
    x = torch.from_numpy(scaler(s.x)[:, mask])
    y = torch.zeros(s.x.shape[0], dtype=torch.bool)
    if s.root is not None:
        y[s.root] = True
    return Data(x=x, edge_index=torch.from_numpy(s.edge_index).long(), y=y, num_nodes=s.x.shape[0])


class Ranker:
    """A trained model + its preprocessing, usable for evaluation and live inference."""

    def __init__(self, cfg: TrainConfig, model: torch.nn.Module, scaler: Scaler) -> None:
        self.cfg, self.model, self.scaler = cfg, model, scaler
        self.mask = _mask(cfg)

    @torch.no_grad()
    def predict_proba(self, s: GraphSample) -> np.ndarray:
        self.model.eval()
        d = to_data(s, self.scaler, self.mask)
        logits = self.model(d.x, d.edge_index)
        return softmax(logits, torch.zeros(d.num_nodes, dtype=torch.long)).numpy()

    def save(self, path: Path) -> None:
        """Tensors and plain Python containers only, so loading works with ``weights_only=True``."""
        path.parent.mkdir(parents=True, exist_ok=True)
        cfg = asdict(self.cfg)
        cfg["directions"] = list(cfg["directions"])
        torch.save(
            {
                "state": self.model.state_dict(),
                "cfg": cfg,
                "scaler_mean": torch.from_numpy(np.asarray(self.scaler.mean, dtype=np.float64)),
                "scaler_std": torch.from_numpy(np.asarray(self.scaler.std, dtype=np.float64)),
                "feature_names": list(FEATURE_NAMES),
            },
            path,
        )
        write_metadata(path, "torch-state", {"model": self.cfg.model, "feature_names": list(FEATURE_NAMES)})

    @classmethod
    def load(cls, path: Path, *, verify: bool = True) -> Ranker:
        """Load a ranker. ``verify`` checks checksum + library compatibility first (always on in the
        platform; tests of the save/load round trip may disable it)."""
        if verify:
            verify_artifact(path, feature_names=list(FEATURE_NAMES))
        try:
            blob = torch.load(path, weights_only=True, map_location="cpu")
        except pickle.UnpicklingError as exc:  # legacy files that pickled numpy arrays
            raise ModelCompatibilityError(
                f"{path.name}: legacy (unsafe) serialization format; {RETRAIN_HINT}"
            ) from exc
        cfg_d: dict[str, Any] = dict(blob["cfg"])
        cfg_d["directions"] = tuple(cfg_d["directions"])
        cfg = TrainConfig(**cfg_d)
        if list(blob["feature_names"]) != list(FEATURE_NAMES):
            raise ModelCompatibilityError(
                "feature schema changed since this model was trained; " + RETRAIN_HINT
            )
        model = _make(cfg)
        model.load_state_dict(blob["state"])
        return cls(cfg, model, Scaler(blob["scaler_mean"].numpy(), blob["scaler_std"].numpy()))


def _make(cfg: TrainConfig) -> torch.nn.Module:
    in_dim = int(_mask(cfg).sum())
    kw: dict[str, Any] = {"hidden": cfg.hidden, "layers": cfg.layers, "dropout": cfg.dropout}
    if cfg.model == "graphsage":
        kw["directions"] = cfg.directions
    return build_model(cfg.model, in_dim, **kw)


def _val_mrr(model: torch.nn.Module, loader: DataLoader) -> float:
    model.eval()
    rr = []
    with torch.no_grad():
        for b in loader:
            logits = model(b.x, b.edge_index)
            for g in range(b.num_graphs):
                sel = b.batch == g
                lg, yy = logits[sel], b.y[sel]
                rank = int((lg > lg[yy]).sum()) + 1
                rr.append(1.0 / rank)
    return float(np.mean(rr))


def train_ranker(train: list[GraphSample], val: list[GraphSample], cfg: TrainConfig) -> tuple[Ranker, dict]:
    torch.manual_seed(cfg.seed)
    np.random.seed(cfg.seed)
    mask = _mask(cfg)
    scaler = Scaler.fit([s.x for s in train])
    tr = DataLoader([to_data(s, scaler, mask) for s in train], batch_size=cfg.batch_size, shuffle=True)
    va = DataLoader([to_data(s, scaler, mask) for s in val], batch_size=128)
    model = _make(cfg)
    opt = torch.optim.AdamW(model.parameters(), lr=cfg.lr, weight_decay=cfg.weight_decay)
    sched = torch.optim.lr_scheduler.CosineAnnealingLR(opt, T_max=cfg.epochs)
    best, best_state, bad, history = -1.0, None, 0, []
    for epoch in range(cfg.epochs):
        model.train()
        losses = []
        for b in tr:
            opt.zero_grad()
            loss = graph_nll(model(b.x, b.edge_index), b.batch, b.y)
            loss.backward()
            torch.nn.utils.clip_grad_norm_(model.parameters(), 2.0)
            opt.step()
            losses.append(loss.item())
        sched.step()
        mrr = _val_mrr(model, va)
        history.append({"epoch": epoch, "loss": float(np.mean(losses)), "val_mrr": mrr})
        if mrr > best + 1e-4:
            best, bad = mrr, 0
            best_state = {k: v.clone() for k, v in model.state_dict().items()}
        else:
            bad += 1
            if bad >= cfg.patience:
                break
    assert best_state is not None
    model.load_state_dict(best_state)
    return Ranker(cfg, model, scaler), {"best_val_mrr": best, "epochs_run": len(history), "history": history}


def dump_history(path: Path, info: dict) -> None:
    path.write_text(json.dumps(info, indent=1))
