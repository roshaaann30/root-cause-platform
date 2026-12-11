"""Experiment tracking: one JSON line per run in ``ml/experiments/results/<experiment>-runs.jsonl``.

MLflow used to be wired in as well; every run was already mirrored here and nothing read the MLflow
store, so it was removed with its dependency. The JSONL file is versioned with the results it explains."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from rcp.config import REPO_ROOT


class Tracker:
    def __init__(self, experiment: str) -> None:
        self.jsonl = REPO_ROOT / "ml" / "experiments" / "results" / f"{experiment}-runs.jsonl"
        self.jsonl.parent.mkdir(parents=True, exist_ok=True)
        self.jsonl.write_text("")

    def log_run(
        self, name: str, params: dict[str, Any], metrics: dict[str, Any], history: list[dict] | None = None
    ) -> None:
        clean = {k: float(v) for k, v in metrics.items() if isinstance(v, int | float)}
        row: dict[str, Any] = {"run": name, "params": params, "metrics": clean}
        if history:
            row["history"] = history
        with self.jsonl.open("a") as fh:
            fh.write(json.dumps(row, default=str) + "\n")

    def log_artifact(self, path: Path) -> None:  # kept for callers; artifacts are already files on disk
        return None
