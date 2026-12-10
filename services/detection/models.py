"""Loads trained/calibrated artifacts produced by ``ml.experiments.run_experiments``."""

from __future__ import annotations

import json
import pickle
from functools import lru_cache
from pathlib import Path

from ml.artifacts import verify_artifact
from ml.baselines.detectors import (
    Detector,
    ErrorRateDetector,
    LatencyDetector,
    ZScoreDetector,
)
from rcp.config import get_settings
from rcp.logging import get_logger

log = get_logger(__name__)


def artifact_dir() -> Path:
    d = get_settings().model_dir
    primary = f"{get_settings().localization_model}.pt"
    if (d / primary).exists():
        return d
    quick = d / "quick"
    return quick if (quick / primary).exists() else d


@lru_cache
def load_detectors() -> dict[str, Detector]:
    path = artifact_dir() / "detectors.pkl"
    if path.exists():
        # integrity (sha256) and scikit-learn version are checked *before* unpickling; any problem
        # raises ModelIntegrityError / ModelCompatibilityError instead of loading a broken model
        verify_artifact(path)
        with path.open("rb") as fh:
            return pickle.load(fh)  # noqa: S301  # nosec B301 - sha256-verified artifact (ml/artifacts.py)
    log.warning("no calibrated detectors found; using uncalibrated defaults (run `make experiments`)")
    return {
        d.name: d
        for d in (ZScoreDetector(threshold=6.0, min_consecutive=2), LatencyDetector(), ErrorRateDetector())
    }


@lru_cache
def primary_detector_name() -> str:
    for name in ("summary.json", "summary_quick.json"):
        p = get_settings().results_dir / name
        if p.exists():
            return json.loads(p.read_text()).get("best_detector", "zscore")
    return "zscore"


@lru_cache
def load_ranker(name: str):
    from ml.gnn.train import Ranker

    path = artifact_dir() / f"{name}.pt"
    if not path.exists():
        return None
    return Ranker.load(path)
