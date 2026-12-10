"""Bootstraps the "production" git repository the live services run from.

The platform never edits this repository's working tree except through the failure-injection
engine (to simulate a bad deploy) and the approval workflow (which only creates
``staging/*`` branches). Patch verification always happens on disposable copies.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

from rcp.config import REPO_ROOT

SOURCE = REPO_ROOT / "microservices"

PYTEST_INI = """[pytest]
testpaths = tests
markers =
    anyio: async tests
"""

README = """# shopapp

Five-service e-commerce backend (gateway, catalog, orders, inventory, payments).
Run a service: `uvicorn shopapp.<service>.app:app --port <port>` (ports in config/services.json).
Tests: `pytest tests/unit` and `pytest tests/integration`.
"""


def git(repo: Path, *args: str, env: dict[str, str] | None = None, check: bool = True) -> str:
    full_env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", **(env or {})}
    proc = subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, env=full_env, check=False
    )
    if check and proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {proc.stderr.strip()}")
    return proc.stdout


def commit_all(repo: Path, message: str, author: str, when: datetime | None = None) -> str:
    when = when or datetime.now(UTC)
    name, email = author.rsplit(" <", 1)
    stamp = when.strftime("%Y-%m-%dT%H:%M:%S%z")
    env = {
        "GIT_AUTHOR_NAME": name,
        "GIT_AUTHOR_EMAIL": email.rstrip(">"),
        "GIT_COMMITTER_NAME": name,
        "GIT_COMMITTER_EMAIL": email.rstrip(">"),
        "GIT_AUTHOR_DATE": stamp,
        "GIT_COMMITTER_DATE": stamp,
    }
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", message, env=env)
    return git(repo, "rev-parse", "HEAD").strip()


def bootstrap(target: Path, *, force: bool = True) -> str:
    """Create the target repo with a short, realistic commit history. Returns HEAD."""
    if target.exists():
        if not force:
            return git(target, "rev-parse", "HEAD").strip()
        shutil.rmtree(target)
    target.mkdir(parents=True)
    ignore = shutil.ignore_patterns("__pycache__", "*.pyc", ".pytest_cache", "*.db")
    shutil.copytree(SOURCE / "shopapp", target / "shopapp", ignore=ignore)
    shutil.copytree(SOURCE / "config", target / "config", ignore=ignore)
    shutil.copytree(SOURCE / "tests", target / "tests", ignore=ignore)
    (target / "pytest.ini").write_text(PYTEST_INI)
    (target / ".gitignore").write_text("__pycache__/\n*.pyc\n*.db\n.pytest_cache/\n")

    git(target, "init", "-q", "-b", "main")
    now = datetime.now(UTC)

    chaos_test = target / "tests" / "unit" / "test_chaos.py"
    chaos_src = chaos_test.read_text()
    chaos_test.unlink()
    cfg = target / "config" / "services.json"
    cfg_src = cfg.read_text()
    cfg.write_text(
        cfg_src.replace(
            '"catalog":   {"port": 8102, "kind": "service", "timeout_s": 1.5}',
            '"catalog":   {"port": 8102, "kind": "service", "timeout_s": 1.0}',
        )
    )
    commit_all(
        target,
        "Initial import of shopapp services",
        "Priya Raman <priya@shopapp.dev>",
        now - timedelta(days=21),
    )

    (target / "README.md").write_text(README)
    commit_all(
        target,
        "docs: service overview and run instructions",
        "Priya Raman <priya@shopapp.dev>",
        now - timedelta(days=9),
    )

    chaos_test.write_text(chaos_src)
    commit_all(
        target,
        "test: cover chaos fault controller",
        "Leo Fernandes <leo@shopapp.dev>",
        now - timedelta(days=4),
    )

    cfg.write_text(cfg_src)
    return commit_all(
        target,
        "fix(catalog): raise inventory client timeout to 1.5s",
        "Leo Fernandes <leo@shopapp.dev>",
        now - timedelta(hours=26),
    )
