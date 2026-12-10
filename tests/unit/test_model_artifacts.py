"""Model artifacts are never loaded unless their checksum and library versions match."""

import json
import pickle

import numpy as np
import pytest

from ml.artifacts import (
    ModelCompatibilityError,
    ModelIntegrityError,
    check_compatibility,
    meta_path,
    verify_artifact,
    verify_directory,
    write_metadata,
)


def _pickle(tmp_path, obj=None):
    path = tmp_path / "model.pkl"
    path.write_bytes(pickle.dumps(obj or {"threshold": 3.0}))
    return path


def test_valid_artifact_passes(tmp_path):
    path = _pickle(tmp_path)
    meta = write_metadata(path, "sklearn-pickle")
    assert verify_artifact(path)["sha256"] == meta["sha256"]
    assert verify_directory(tmp_path) == {"model.pkl": "ok"}


def test_missing_metadata_is_refused(tmp_path):
    path = _pickle(tmp_path)
    with pytest.raises(ModelIntegrityError, match="metadata"):
        verify_artifact(path)
    assert "refusing" in verify_directory(tmp_path)["model.pkl"]


def test_tampered_artifact_is_refused_before_unpickling(tmp_path):
    path = _pickle(tmp_path)
    write_metadata(path, "sklearn-pickle")
    path.write_bytes(pickle.dumps({"threshold": 999.0}))  # replaced after metadata was written
    with pytest.raises(ModelIntegrityError, match="sha256"):
        verify_artifact(path)


def test_sklearn_minor_version_mismatch_is_refused(tmp_path):
    """Reproduces the original defect: 1.9.1 pickles loaded under 1.10 crashed IsolationForest."""
    path = _pickle(tmp_path)
    meta = write_metadata(path, "sklearn-pickle")
    meta["libraries"]["scikit-learn"] = "1.9.1"
    meta_path(path).write_text(json.dumps(meta))
    with pytest.raises(ModelCompatibilityError, match="scikit-learn 1.9.1"):
        verify_artifact(path)


def test_compatibility_rules():
    sk = {"kind": "sklearn-pickle", "libraries": {"scikit-learn": "1.10.0"}}
    assert check_compatibility(sk, {"scikit-learn": "1.10.2"}) == []
    assert check_compatibility(sk, {"scikit-learn": "1.11.0"})
    th = {"kind": "torch-state", "libraries": {"torch": "2.15.0"}}
    assert check_compatibility(th, {"torch": "2.16.1+cpu"}) == []
    assert check_compatibility(th, {"torch": "3.0.0"})


def test_ranker_roundtrip_uses_safe_loading(tmp_path):
    torch = pytest.importorskip("torch")
    from ml.features import FEATURE_NAMES
    from ml.gnn.train import GraphSample, Ranker, TrainConfig, train_ranker

    rng = np.random.default_rng(0)
    samples = []
    for _ in range(6):
        x = rng.normal(size=(5, len(FEATURE_NAMES))).astype(np.float32)
        samples.append(
            GraphSample(
                x=x,
                edge_index=np.array([[0, 1, 2, 3], [1, 2, 3, 4]]),
                kinds=["service"] * 5,
                names=[f"s{i}" for i in range(5)],
                root=int(rng.integers(5)),
            )
        )
    ranker, _ = train_ranker(samples, samples, TrainConfig(model="mlp", epochs=2))
    path = tmp_path / "mlp.pt"
    ranker.save(path)
    torch.load(path, weights_only=True)  # contains only tensors + plain containers
    again = Ranker.load(path)
    np.testing.assert_allclose(again.predict_proba(samples[0]), ranker.predict_proba(samples[0]), rtol=1e-5)
    path.write_bytes(path.read_bytes() + b"\0")
    with pytest.raises(ModelIntegrityError):
        Ranker.load(path)
