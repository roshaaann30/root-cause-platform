"""Experiment tracking: MLflow when available, always mirrored to a local JSONL log."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any

from rcp.config import REPO_ROOT

# experiments must not phone home (and must work offline / behind an egress allowlist)
os.environ.setdefault("MLFLOW_DISABLE_TELEMETRY", "true")
os.environ.setdefault("DO_NOT_TRACK", "true")


class Tracker:
    def __init__(self, experiment: str) -> None:
        self.jsonl = REPO_ROOT / "ml" / "experiments" / "results" / f"{experiment}-runs.jsonl"
        self.jsonl.parent.mkdir(parents=True, exist_ok=True)
        self.jsonl.write_text("")
        self._mlflow: Any
        try:
            os.environ.setdefault("MLFLOW_DISABLE_AGENT_HINT", "1")
            import mlflow

            store = REPO_ROOT / "mlruns"
            store.mkdir(exist_ok=True)
            mlflow.set_tracking_uri(os.environ.get("MLFLOW_TRACKING_URI", f"sqlite:///{store / 'mlflow.db'}"))
            if mlflow.get_experiment_by_name(experiment) is None:
                mlflow.create_experiment(
                    experiment, artifact_location=(store / "artifacts" / experiment).as_uri()
                )
            mlflow.set_experiment(experiment)
            self._mlflow = mlflow
        except Exception as exc:  # pragma: no cover - depends on environment
            print(f"[tracking] MLflow unavailable ({exc}); logging to {self.jsonl} only")
            self._mlflow = None

    def log_run(
        self, name: str, params: dict[str, Any], metrics: dict[str, Any], history: list[dict] | None = None
    ) -> None:
        clean = {k: float(v) for k, v in metrics.items() if isinstance(v, int | float)}
        with self.jsonl.open("a") as fh:
            fh.write(json.dumps({"run": name, "params": params, "metrics": clean}, default=str) + "\n")
        if not self._mlflow:
            return
        with self._mlflow.start_run(run_name=name):
            self._mlflow.log_params({k: str(v)[:250] for k, v in params.items()})
            self._mlflow.log_metrics(clean)
            for h in history or []:
                self._mlflow.log_metrics({"train_loss": h["loss"], "val_mrr": h["val_mrr"]}, step=h["epoch"])

    def log_artifact(self, path: Path) -> None:
        if self._mlflow:
            with self._mlflow.start_run(run_name="summary"), tempfile.TemporaryDirectory():
                self._mlflow.log_artifact(str(path))
