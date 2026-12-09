"""Evaluation metrics for detection and localization."""

from __future__ import annotations

from collections.abc import Sequence

import numpy as np


def rank_of(scores: np.ndarray, root: int | None) -> int:
    """1-based rank of the true root (ties broken pessimistically)."""
    if root is None:
        raise ValueError("sample has no root label")
    return int((scores > scores[root]).sum() + (scores == scores[root]).sum())


def localization_summary(ranks: Sequence[int], sizes: Sequence[int] | None = None) -> dict[str, float]:
    r = np.asarray(ranks)
    out = {
        "n": int(len(r)),
        "top1": float((r <= 1).mean()) if len(r) else float("nan"),
        "top3": float((r <= 3).mean()) if len(r) else float("nan"),
        "top5": float((r <= 5).mean()) if len(r) else float("nan"),
        "mrr": float((1 / r).mean()) if len(r) else float("nan"),
        "mean_rank": float(r.mean()) if len(r) else float("nan"),
    }
    if sizes is not None and len(r):
        s = np.asarray(sizes)
        out["random_top3_expected"] = float(np.mean(np.minimum(3, s) / s))
    return out


def binary_metrics(y_true: np.ndarray, y_pred: np.ndarray) -> dict[str, float]:
    y_true, y_pred = np.asarray(y_true, bool), np.asarray(y_pred, bool)
    tp = int((y_true & y_pred).sum())
    fp = int((~y_true & y_pred).sum())
    fn = int((y_true & ~y_pred).sum())
    tn = int((~y_true & ~y_pred).sum())
    precision = tp / (tp + fp) if tp + fp else 0.0
    recall = tp / (tp + fn) if tp + fn else 0.0
    f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
    return {"precision": precision, "recall": recall, "f1": f1, "tp": tp, "fp": fp, "fn": fn, "tn": tn}


def mean_std(values: Sequence[float]) -> dict[str, float]:
    v = np.asarray(values, dtype=float)
    return {"mean": float(v.mean()), "std": float(v.std(ddof=1)) if len(v) > 1 else 0.0}
