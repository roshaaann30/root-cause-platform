"""Hidden behavioural checks ("holdout"), run against a patched tree independently of its test suite.

Isolation from the patch author
-------------------------------
* The check sources live in the *platform* repository, outside the target repository. The agent's
  ``read_source`` tool is confined to the target repository, so neither an LLM nor the offline
  investigator can read them, and verification feedback to the agent never names them or their
  expected values (only "N hidden checks failed").
* They are executed as source text (``python -c``), never written into the patched tree, so code under
  test cannot find them on disk by scanning the working directory.
* The runner blocks ``import pytest`` / ``_pytest`` / ``unittest`` and strips ``PYTEST_*`` variables, so code
  that changes behaviour when it detects a test runner takes its production path here.
* They check *behavioural invariants* (no server errors under realistic and adversarial inputs,
  arithmetic consistency, behaviour under concurrency) rather than specific outputs, so they accept
  any correct fix - revert or forward fix - and reject fixes that only satisfy the visible tests.
"""

from __future__ import annotations

from pathlib import Path

HERE = Path(__file__).resolve().parent


def suite_for(tree: Path) -> str | None:
    """Return the check-suite source that applies to a target tree, or None."""
    if (tree / "shopapp").is_dir() and (tree / "config" / "services.json").exists():
        return (HERE / "shopapp_checks.py").read_text()
    return None


def runner_source() -> str:
    return (HERE / "runner.py").read_text()
