"""Patch verification: baseline vs patched test runs inside the sandbox.

Verdict rules
-------------
A patch is **verified** only if, inside the sandbox:
1. it passes the patch policy (no test/CI files touched, bounded size, applies cleanly);
2. every test suite runs to completion (no timeout / collection error) on the patched tree;
3. the patched tree has zero failing tests, and at least one test ran;
4. no test that passed on the unmodified baseline fails after the patch (no regressions);
5. static analysis finds no blocking construct (test-runner detection, stack inspection, dynamic
   code) on the lines the patch adds (``static_checks.py``);
6. every hidden behavioural check passes on the patched tree, run outside pytest with test runners
   blocked (``holdout/``). Their names and expectations are never fed back to the patch author.
Anything else is **rejected**, with the failing visible tests returned as feedback for the next
candidate. Layers 5 and 6 are independent: either alone rejects a test-gaming patch.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import tarfile
import time
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass, field
from io import BytesIO
from pathlib import Path
from typing import Any

from services.verification.sandbox import SandboxBackend, SandboxEnvironmentError

SUITES = {"unit": "tests/unit", "integration": "tests/integration"}
PROTECTED = re.compile(
    r"^(tests/|.*conftest\.py$|pytest\.ini$|setup\.cfg$|pyproject\.toml$|tox\.ini$|\.github/"
    r"|.*sitecustomize\.py$|.*usercustomize\.py$|.*\.pth$|.*__main__\.py$)"
)
MAX_CHANGED_LINES = 80


@dataclass
class SuiteResult:
    suite: str
    passed: int = 0
    failed: int = 0
    errors: int = 0
    skipped: int = 0
    duration_s: float = 0.0
    timed_out: bool = False
    failing_tests: list[str] = field(default_factory=list)
    passing_tests: list[str] = field(default_factory=list)
    output_tail: str = ""

    @property
    def total(self) -> int:
        return self.passed + self.failed + self.errors

    @property
    def green(self) -> bool:
        return not self.timed_out and self.failed == 0 and self.errors == 0 and self.passed > 0


@dataclass
class Verification:
    status: str  # passed | failed | error
    reason: str
    sandbox: str
    baseline: dict[str, Any]
    patched: dict[str, Any]
    log: str
    duration_s: float
    new_failures: list[str] = field(default_factory=list)
    fixed_tests: list[str] = field(default_factory=list)
    checks: dict[str, Any] = field(default_factory=dict)  # static analysis + hidden check results


def changed_files(diff: str) -> list[str]:
    files = []
    for m in re.finditer(r"^\+\+\+ (?:b/)?(\S+)|^--- (?:a/)?(\S+)", diff, flags=re.M):
        f = m.group(1) or m.group(2)
        if f != "/dev/null" and f not in files:
            files.append(f)
    return files


def policy_violations(diff: str) -> list[str]:
    problems = []
    if not diff.strip():
        return ["empty diff"]
    files = changed_files(diff)
    if not files:
        problems.append("diff names no files")
    for f in files:
        if PROTECTED.match(f):
            problems.append(f"patch may not modify test or build configuration: {f}")
        if ".." in Path(f).parts or Path(f).is_absolute():
            problems.append(f"illegal path {f}")
    if re.search(r"^deleted file mode", diff, flags=re.M):
        problems.append("patch may not delete files")
    changed = sum(1 for ln in diff.splitlines() if ln[:1] in "+-" and not ln.startswith(("+++", "---")))
    if changed > MAX_CHANGED_LINES:
        problems.append(f"patch changes {changed} lines (> {MAX_CHANGED_LINES}); not a minimal fix")
    return problems


def snapshot(repo: Path, commit: str, dest: Path) -> None:
    """Export a clean tree of ``commit`` (no .git, no untracked files) into ``dest``."""
    data = subprocess.run(
        ["git", "-C", str(repo), "archive", "--format=tar", commit], capture_output=True, check=True
    ).stdout
    with tarfile.open(fileobj=BytesIO(data)) as tar:
        tar.extractall(dest, filter="data")


def apply_patch(tree: Path, diff: str, check_only: bool = False) -> tuple[bool, str]:
    args = ["git", "apply", "--whitespace=nowarn", "-p1"] + (["--check"] if check_only else []) + ["-"]
    r = subprocess.run(args, cwd=tree, input=diff, capture_output=True, text=True)
    return r.returncode == 0, r.stderr.strip()


MAX_JUNIT_BYTES = 5 * 1024 * 1024


class UntrustedReportError(ValueError):
    pass


def _parse_junit(path: Path, suite: str) -> SuiteResult:
    """Parse a JUnit report written inside the sandbox. The file is untrusted (code under test runs as
    the same uid as pytest), so size and DTD/entity constructs are rejected before parsing."""
    res = SuiteResult(suite)
    if not path.exists() or path.is_symlink():
        return res
    data = path.read_bytes()
    if len(data) > MAX_JUNIT_BYTES or b"<!DOCTYPE" in data.upper() or b"<!ENTITY" in data.upper():
        raise UntrustedReportError(f"{suite}: JUnit report rejected (size {len(data)} or DTD/entity present)")
    root = ET.fromstring(data)  # nosec B314 - size-capped, DTD/entities rejected above
    for case in root.iter("testcase"):
        name = f"{case.get('classname')}::{case.get('name')}"
        if case.find("failure") is not None:
            res.failed += 1
            res.failing_tests.append(name)
        elif case.find("error") is not None:
            res.errors += 1
            res.failing_tests.append(name)
        elif case.find("skipped") is not None:
            res.skipped += 1
        else:
            res.passed += 1
            res.passing_tests.append(name)
    return res


def run_suites(backend: SandboxBackend, tree: Path) -> dict[str, SuiteResult]:
    out = {}
    reports = tree / ".reports"
    reports.mkdir(exist_ok=True)
    for suite, path in SUITES.items():
        if not (tree / path).exists():
            continue
        xml = f".reports/{suite}.xml"
        r = backend.run(
            tree,
            backend.python_cmd(
                "-m", "pytest", "-q", "-p", "no:cacheprovider", path, f"--junitxml={xml}", "--maxfail=50"
            ),
        )
        try:
            res = _parse_junit(tree / xml, suite)
        except (UntrustedReportError, ET.ParseError) as exc:
            res = SuiteResult(suite, errors=1, failing_tests=[f"{suite}::<report rejected: {exc}>"])
        res.duration_s, res.timed_out = r.duration_s, r.timed_out
        res.output_tail = r.output[-4000:]
        if res.total == 0 and r.returncode != 0:
            res.errors = 1
            res.failing_tests.append(f"{suite}::<collection or runner error, exit {r.returncode}>")
        elif not r.timed_out and (r.returncode == 0) != (res.failed == 0 and res.errors == 0):
            # pytest's exit status and the report disagree: the report (or the exit) was tampered with
            res.errors += 1
            res.failing_tests.append(f"{suite}::<exit status {r.returncode} contradicts the JUnit report>")
        out[suite] = res
    return out


def run_holdout(backend: SandboxBackend, tree: Path) -> dict[str, Any] | None:
    """Run the hidden behavioural checks for ``tree`` in the sandbox. None if no suite applies."""
    from services.verification.holdout import runner_source, suite_for

    suite = suite_for(tree)
    if suite is None:
        return None
    r = backend.run(tree, backend.python_cmd("-c", runner_source(), suite), timeout=180)
    line = next((ln for ln in r.output.splitlines() if ln.startswith("RCP_HOLDOUT=")), None)
    if line is None:
        return {
            "_runner": {
                "status": "error",
                "detail": f"exit {r.returncode}, timed_out={r.timed_out}: {r.output[-800:]}",
            }
        }
    return json.loads(line.removeprefix("RCP_HOLDOUT="))


def _summ(results: dict[str, SuiteResult]) -> dict[str, Any]:
    return {k: {kk: vv for kk, vv in asdict(v).items() if kk != "passing_tests"} for k, v in results.items()}


def verify(
    repo: Path, base_commit: str, diff: str, backend: SandboxBackend, *, hidden_checks: bool = True
) -> Verification:
    started = time.monotonic()
    problems = policy_violations(diff)
    if problems:
        return Verification("failed", "policy: " + "; ".join(problems), backend.name, {}, {}, "", 0.0)
    try:
        backend.ensure_ready()  # wrong interpreter / missing deps -> "error", never a silent mis-verdict
    except SandboxEnvironmentError as exc:
        return Verification(
            "error", f"sandbox environment invalid: {exc}", backend.name, {}, {}, str(exc), 0.0
        )
    base_dir, patch_dir = backend.workspace(), backend.workspace()
    try:
        snapshot(repo, base_commit, base_dir)
        snapshot(repo, base_commit, patch_dir)
        ok, err = apply_patch(patch_dir, diff)
        if not ok:
            return Verification(
                "failed",
                f"patch does not apply: {err[:500]}",
                backend.name,
                {},
                {},
                err,
                round(time.monotonic() - started, 2),
            )
        baseline = run_suites(backend, base_dir)
        patched = run_suites(backend, patch_dir)
        log_text = "\n".join(f"===== {k} (patched) =====\n{v.output_tail}" for k, v in patched.items())
        log_text += "\n" + "\n".join(
            f"===== {k} (baseline) =====\n{v.output_tail[-1500:]}" for k, v in baseline.items()
        )
        base_pass = {t for r in baseline.values() for t in r.passing_tests}
        base_fail = {t for r in baseline.values() for t in r.failing_tests}
        now_fail = {t for r in patched.values() for t in r.failing_tests}
        now_pass = {t for r in patched.values() for t in r.passing_tests}
        regressions = sorted(base_pass & now_fail)
        fixed = sorted(base_fail & now_pass)
        from services.verification.static_checks import analyze, summarize

        static = analyze(patch_dir, diff)
        checks: dict[str, Any] = {"static_analysis": summarize(static)}
        suites_green = (
            not any(r.timed_out for r in patched.values())
            and not regressions
            and bool(patched)
            and all(r.green for r in patched.values())
        )
        hidden_failed: list[str] = []
        if suites_green and hidden_checks:
            hp = run_holdout(backend, patch_dir)
            if hp is not None:
                checks["hidden_patched"] = hp
                checks["hidden_baseline"] = run_holdout(backend, base_dir)
                hidden_failed = sorted(k for k, v in hp.items() if v["status"] != "passed")
        blocking = [f for f in static if f.severity == "block"]
        if any(r.timed_out for r in patched.values()):
            status, reason = "failed", "test run timed out in sandbox"
        elif regressions:
            status, reason = "failed", f"{len(regressions)} previously passing test(s) now fail"
        elif not patched or not all(r.green for r in patched.values()):
            still = sorted(now_fail)
            status, reason = "failed", f"{len(still)} test(s) still failing after patch"
        elif blocking:
            status = "failed"
            reason = (
                f"static analysis: patch adds test-aware or environment-dependent code "
                f"({', '.join(sorted({f.rule for f in blocking}))})"
            )
        elif hidden_failed:
            # deliberately vague: the patch author must not learn what the hidden checks test
            status, reason = (
                "failed",
                f"independent validation failed: {len(hidden_failed)} hidden check(s) did not pass",
            )
        else:
            status = "passed"
            n_hidden = len(checks.get("hidden_patched") or {})
            reason = (
                f"all {sum(r.total for r in patched.values())} tests pass; fixed {len(fixed)} test(s) that "
                f"failed on the baseline; no regressions"
                + (f"; {n_hidden} hidden behavioural checks pass" if n_hidden else "")
                + (f"; {len(static)} static-analysis warning(s) for the reviewer" if static else "")
            )
        return Verification(
            status,
            reason,
            backend.name,
            _summ(baseline),
            _summ(patched),
            log_text,
            round(time.monotonic() - started, 2),
            new_failures=sorted(now_fail)[:50],
            fixed_tests=fixed[:50],
            checks=checks,
        )
    finally:
        backend.release(base_dir)
        backend.release(patch_dir)


def cleanup_all() -> None:
    from rcp.config import get_settings

    shutil.rmtree(get_settings().sandbox_root, ignore_errors=True)
