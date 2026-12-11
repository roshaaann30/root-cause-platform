"""Forward-fix generation: a small, explainable repair search over the lines the faulty commit added.

Why not just revert? A revert removes *everything* the commit did, including what it was for. When a
commit bundles a security control with a regression (SEC-88), the revert restores service and silently
removes the control. A forward fix keeps the commit and repairs the faulty line.

Search space (deliberately small; every candidate is a one-line edit a reviewer can read):
  * integer constant +/- 1             ``customer_id % 4`` -> ``% 3``
  * case method swap                    ``.lower()`` <-> ``.upper()``
  * guard a divisor                     ``x // (n - 1)`` -> ``x // max(1, n - 1)``
  * total lookup in a constant table    ``TABLE[k]`` -> ``TABLE.get(k, 0)``
  * config value back to its previous value (JSON lines the commit changed)

A candidate must, in order (cheapest first, stop at the first failure):
  1. pass the patch policy;
  2. pass the synthesized regression test in the sandbox (when one exists), which the faulty commit fails;
  3. pass full verification: existing suites + regression test, static analysis, and the trusted
     out-of-process oracle, including the security-control check (SEC-88).
Candidates are tried smallest-change first; the first that verifies is the forward fix.
"""

from __future__ import annotations

import difflib
import json
import re
import subprocess
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from services.remediation.synthesis import SynthesizedTest, run_in_tree
from services.verification.sandbox import SandboxBackend
from services.verification.verifier import Verification, policy_violations, verify

MAX_FULL_VERIFICATIONS = 3


@dataclass
class Candidate:
    operator: str
    file: str
    line: int
    before: str
    after: str
    diff: str


@dataclass
class SearchResult:
    candidates: int = 0
    passed_regression_test: int = 0
    full_verifications: int = 0
    fix: Candidate | None = None
    verification: Verification | None = None
    log: list[dict[str, Any]] = field(default_factory=list)


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True).stdout


def added_lines(repo: Path, commit: str) -> dict[str, list[int]]:
    """{file: [line numbers in the commit's version]} for lines the commit added."""
    out: dict[str, list[int]] = {}
    cur, n = None, 0
    for ln in _git(repo, "show", "--format=", "-U0", commit).splitlines():
        if ln.startswith("+++ "):
            cur = ln[6:] if ln.startswith("+++ b/") else None
        elif ln.startswith("@@"):
            m = re.match(r"@@ -\d+(?:,\d+)? \+(\d+)", ln)
            n = int(m.group(1)) if m else 0
        elif cur and ln.startswith("+"):
            out.setdefault(cur, []).append(n)
            n += 1
    return out


def _mutations(line: str) -> Iterator[tuple[str, str]]:
    code, _, comment = line.partition("#")
    for m in re.finditer(r"(?<![\w.])(\d+)(?![\w.])", code):
        v = int(m.group(1))
        if v < 2 or "_" in m.group(1):
            continue  # 0/1 and big literals like 2_000_000 are not off-by-one candidates
        for nv in (v - 1, v + 1):
            yield (
                "int_const",
                code[: m.start()] + str(nv) + code[m.end() :] + (f"#{comment}" if comment else ""),
            )
    for a, b in ((".lower()", ".upper()"), (".upper()", ".lower()")):
        if a in code:
            yield "case_swap", line.replace(a, b, 1)
    div = re.search(r"(//|/) \(([^()]+)\)", code)
    if div:
        yield "guard_divisor", line.replace(div.group(0), f"{div.group(1)} max(1, {div.group(2)})", 1)
    look = re.search(r"\b([A-Z][A-Z0-9_]+)\[([^\[\]]+)\]", code)
    if look:
        yield "total_lookup", line.replace(look.group(0), f"{look.group(1)}.get({look.group(2)}, 0)", 1)


def _diff(path: str, old: list[str], new: list[str]) -> str:
    return "".join(difflib.unified_diff(old, new, f"a/{path}", f"b/{path}"))


def candidates(repo: Path, faulty: str) -> list[Candidate]:
    out: list[Candidate] = []
    for path, nums in added_lines(repo, faulty).items():
        text = _git(repo, "show", f"{faulty}:{path}")
        lines = text.splitlines(keepends=True)
        if path.endswith(".json"):
            out += _config_candidates(repo, faulty, path, lines)
            continue
        if not path.endswith(".py"):
            continue
        for n in nums:
            line = lines[n - 1]
            for op, new in _mutations(line):
                if new == line:
                    continue
                mutated = [*lines[: n - 1], new, *lines[n:]]
                out.append(
                    Candidate(op, path, n, line.rstrip("\n"), new.rstrip("\n"), _diff(path, lines, mutated))
                )
    order = {"int_const": 0, "case_swap": 0, "guard_divisor": 1, "total_lookup": 2, "config_previous": 0}
    return sorted(out, key=lambda c: (order[c.operator], c.file, c.line))


def _config_candidates(repo: Path, faulty: str, path: str, lines: list[str]) -> list[Candidate]:
    """For each JSON value the commit changed, a candidate that restores the previous value only."""
    try:
        before = json.loads(_git(repo, "show", f"{faulty}^:{path}"))
        after = json.loads("".join(lines))
    except (subprocess.CalledProcessError, ValueError):
        return []
    out = []

    def walk(a: Any, b: Any, keys: tuple[str, ...]) -> Iterator[tuple[tuple[str, ...], Any, Any]]:
        if isinstance(a, dict) and isinstance(b, dict):
            for k in b:
                if k in a:
                    yield from walk(a[k], b[k], (*keys, k))
        elif a != b:
            yield keys, a, b

    for keys, old, new in walk(before, after, ()):
        key = keys[-1]
        for i, ln in enumerate(lines):
            pat = re.compile(rf'("{re.escape(key)}"\s*:\s*){re.escape(json.dumps(new))}(?=\s*[,}}])')
            m = pat.search(ln)
            if m:
                fixed = ln[: m.start()] + m.group(1) + json.dumps(old) + ln[m.end() :]
                mutated = [*lines[:i], fixed, *lines[i + 1 :]]
                out.append(
                    Candidate(
                        "config_previous",
                        path,
                        i + 1,
                        ln.rstrip("\n"),
                        fixed.rstrip("\n"),
                        _diff(path, lines, mutated),
                    )
                )
    return out


def search(
    backend: SandboxBackend, repo: Path, faulty: str, regression: SynthesizedTest | None
) -> SearchResult:
    res = SearchResult()
    cands = candidates(repo, faulty)
    res.candidates = len(cands)
    tests = {regression.path: regression.source} if regression is not None and regression.valid else None
    for c in cands:
        entry: dict[str, Any] = {
            "operator": c.operator,
            "file": c.file,
            "line": c.line,
            "after": c.after.strip(),
        }
        res.log.append(entry)
        if policy_violations(c.diff):
            entry["result"] = "policy"
            continue
        if tests and regression is not None:
            ok, _ = _passes_regression(backend, repo, faulty, c, regression)
            if not ok:
                entry["result"] = "regression test fails"
                continue
            res.passed_regression_test += 1
        if res.full_verifications >= MAX_FULL_VERIFICATIONS:
            entry["result"] = "not verified (budget)"
            continue
        res.full_verifications += 1
        v = verify(repo, faulty, c.diff, backend, regression_tests=tests)
        entry["result"] = f"verify: {v.status}: {v.reason[:120]}"
        if v.status == "passed":
            res.fix, res.verification = c, v
            break
    return res


def _passes_regression(
    backend: SandboxBackend, repo: Path, faulty: str, c: Candidate, test: SynthesizedTest
) -> tuple[bool, str]:
    """Run only the synthesized test on the faulty commit with the candidate applied."""
    from services.verification.verifier import Trees

    trees = Trees(backend, repo, faulty, c.diff, extra_files={test.path: test.source})
    try:
        tree = trees.fresh()
        r = backend.run(
            tree, backend.python_cmd("-m", "pytest", "-q", "-p", "no:cacheprovider", test.path), timeout=120
        )
        return r.returncode == 0 and not r.timed_out, r.output[-600:]
    except Exception as exc:  # noqa: BLE001 - a candidate that does not even apply simply fails
        return False, str(exc)
    finally:
        trees.release()


__all__ = ["Candidate", "SearchResult", "candidates", "run_in_tree", "search"]
