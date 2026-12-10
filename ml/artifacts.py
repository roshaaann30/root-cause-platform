"""Model artifact metadata, integrity and compatibility checks.

Every serialized model is written together with a sidecar ``<file>.meta.json``::

    {"format": 1, "kind": "sklearn-pickle" | "torch-state",
     "sha256": "...", "created_at": "...", "git_commit": "...", "command": "...",
     "libraries": {"python": "3.12.3", "scikit-learn": "1.10.0", "torch": "2.15.0", ...},
     "feature_names": [...]}

Loading rules
-------------
* No metadata, checksum mismatch or unreadable metadata -> ``ModelIntegrityError``.
  A pickle is never unpickled before its checksum matches, because unpickling runs code.
* A scikit-learn pickle loads only under the **same major.minor** scikit-learn version that wrote
  it (scikit-learn does not guarantee cross-version pickle compatibility, and 1.9 -> 1.10 already
  breaks IsolationForest). Torch state dicts load under the same torch major version.
* Any mismatch raises ``ModelCompatibilityError`` with the retrain command. Nothing falls back
  silently.
"""

from __future__ import annotations

import hashlib
import json
import platform
import subprocess
import sys
from datetime import UTC, datetime
from importlib import metadata as importlib_metadata
from pathlib import Path
from typing import Any

FORMAT_VERSION = 1
RETRAIN_HINT = (
    "retrain with `make models` (full) or `make models-quick`, see docs/DEPLOYMENT.md#model-artifacts"
)
TRACKED_LIBRARIES = ("numpy", "scikit-learn", "torch", "torch-geometric")


class ModelIntegrityError(RuntimeError):
    """Artifact or its metadata is missing, unreadable or does not match its checksum."""


class ModelCompatibilityError(RuntimeError):
    """Artifact was produced by an incompatible library version or feature schema."""


def meta_path(path: Path) -> Path:
    return path.with_name(path.name + ".meta.json")


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def library_versions() -> dict[str, str]:
    out = {"python": platform.python_version()}
    for lib in TRACKED_LIBRARIES:
        try:
            out[lib] = importlib_metadata.version(lib)
        except importlib_metadata.PackageNotFoundError:
            continue
    return out


def _git_commit() -> str | None:
    try:
        r = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=5,
            cwd=Path(__file__).resolve().parent,
        )
        return r.stdout.strip() or None
    except (OSError, subprocess.TimeoutExpired):
        return None


def write_metadata(path: Path, kind: str, extra: dict[str, Any] | None = None) -> dict[str, Any]:
    meta = {
        "format": FORMAT_VERSION,
        "kind": kind,
        "file": path.name,
        "sha256": sha256_file(path),
        "created_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "git_commit": _git_commit(),
        "command": " ".join([Path(sys.argv[0]).name, *sys.argv[1:]]),
        "libraries": library_versions(),
        **(extra or {}),
    }
    meta_path(path).write_text(json.dumps(meta, indent=2))
    return meta


def read_metadata(path: Path) -> dict[str, Any]:
    mp = meta_path(path)
    if not mp.exists():
        raise ModelIntegrityError(f"{path.name}: metadata {mp.name} is missing; {RETRAIN_HINT}")
    try:
        meta = json.loads(mp.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        raise ModelIntegrityError(f"{path.name}: unreadable metadata: {exc}") from exc
    if meta.get("format") != FORMAT_VERSION:
        raise ModelCompatibilityError(
            f"{path.name}: metadata format {meta.get('format')} != {FORMAT_VERSION}; {RETRAIN_HINT}"
        )
    return meta


def _major_minor(v: str) -> tuple[int, ...]:
    parts = []
    for p in v.split("+")[0].split(".")[:2]:
        digits = "".join(ch for ch in p if ch.isdigit())
        parts.append(int(digits or 0))
    return tuple(parts)


def check_compatibility(meta: dict[str, Any], current: dict[str, str] | None = None) -> list[str]:
    """Return a list of human-readable incompatibilities (empty = compatible)."""
    current = current or library_versions()
    trained = meta.get("libraries", {})
    problems: list[str] = []
    kind = meta.get("kind")
    if kind == "sklearn-pickle":
        want, have = trained.get("scikit-learn"), current.get("scikit-learn")
        if want is None or have is None or _major_minor(want) != _major_minor(have):
            problems.append(
                f"scikit-learn {want} (trained) vs {have} (installed): pickles are only "
                f"compatible within the same minor version"
            )
    if kind == "torch-state":
        want, have = trained.get("torch"), current.get("torch")
        if want is None or have is None or _major_minor(want)[:1] != _major_minor(have)[:1]:
            problems.append(f"torch {want} (trained) vs {have} (installed): different major version")
    return problems


def verify_artifact(path: Path, *, feature_names: list[str] | None = None) -> dict[str, Any]:
    """Integrity + compatibility gate. Call before deserializing ``path``. Returns the metadata."""
    if not path.exists():
        raise ModelIntegrityError(f"{path} does not exist; {RETRAIN_HINT}")
    meta = read_metadata(path)
    actual = sha256_file(path)
    if actual != meta.get("sha256"):
        raise ModelIntegrityError(
            f"{path.name}: sha256 {actual[:12]} does not match metadata "
            f"{str(meta.get('sha256'))[:12]} (file modified or replaced)"
        )
    problems = check_compatibility(meta)
    if feature_names is not None and meta.get("feature_names") not in (None, feature_names):
        problems.append("feature schema changed since this model was trained")
    if problems:
        raise ModelCompatibilityError(f"{path.name}: " + "; ".join(problems) + f"; {RETRAIN_HINT}")
    return meta


def write_manifest(directory: Path) -> Path:
    """Summarize every artifact in ``directory`` (checksums + versions) into MANIFEST.json."""
    entries = {}
    for mp in sorted(directory.glob("*.meta.json")):
        meta = json.loads(mp.read_text())
        entries[meta["file"]] = {
            k: meta.get(k) for k in ("kind", "sha256", "created_at", "git_commit", "libraries")
        }
    out = directory / "MANIFEST.json"
    out.write_text(json.dumps({"format": FORMAT_VERSION, "artifacts": entries}, indent=2))
    return out


def verify_directory(directory: Path) -> dict[str, str]:
    """Verify every artifact with metadata in ``directory``. Returns {file: 'ok' | error}."""
    status: dict[str, str] = {}
    for mp in sorted(directory.glob("*.meta.json")):
        f = directory / mp.name.removesuffix(".meta.json")
        try:
            verify_artifact(f)
            status[f.name] = "ok"
        except (ModelIntegrityError, ModelCompatibilityError) as exc:
            status[f.name] = str(exc)
    for f in sorted(directory.iterdir()):
        if f.suffix in (".pkl", ".pt") and f.name not in status:
            status[f.name] = "no metadata (refusing to load)"
    return status
