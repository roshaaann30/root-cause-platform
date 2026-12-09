"""Extract commits, changed files and diffs from the target repository."""

from __future__ import annotations

import json
import re
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Any

_SEP = "\x1e"


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True
    ).stdout


def services_for_change(path: str, diff: str, known_services: set[str]) -> set[str]:
    """Map a changed file to the services it affects."""
    parts = Path(path).parts
    if len(parts) >= 2 and parts[0] == "shopapp" and parts[1] in known_services:
        return {parts[1]}
    if len(parts) >= 2 and parts[0] == "shopapp" and parts[1] == "common":
        return set(known_services)  # shared library: every service is affected
    if path.startswith("config/"):
        changed = [ln[1:] for ln in diff.splitlines() if ln[:1] in "+-" and not ln.startswith(("+++", "---"))]
        hit = {s for s in known_services if any(re.search(rf'"{re.escape(s)}"\s*:', ln) for ln in changed)}
        return hit
    return set()


def read_commits(repo: Path, known_services: set[str], max_count: int = 200) -> list[dict[str, Any]]:
    fmt = _SEP.join(["%H", "%an <%ae>", "%cI", "%B"]) + "\x1d"
    out = _git(repo, "log", f"--max-count={max_count}", f"--format={fmt}")
    commits: list[dict[str, Any]] = []
    for record in out.split("\x1d"):
        record = record.strip("\n")
        if not record:
            continue
        sha, author, when, message = record.split(_SEP, 3)
        files = [f for f in _git(repo, "show", "--name-only", "--format=", sha).splitlines() if f]
        diff = _git(repo, "show", "--format=", "--unified=3", sha)
        services: set[str] = set()
        for f in files:
            file_diff = _git(repo, "show", "--format=", sha, "--", f)
            services |= services_for_change(f, file_diff, known_services)
        commits.append(
            {
                "hash": sha,
                "author": author,
                "committed_at": datetime.fromisoformat(when),
                "message": message.strip(),
                "files": files,
                "services": sorted(services),
                "diff": diff,
            }
        )
    return commits


def known_services_from_config(repo: Path) -> set[str]:
    cfg = json.loads((repo / "config" / "services.json").read_text())
    return set(cfg["services"]) | set(cfg.get("databases", {}))
