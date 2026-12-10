"""Static analysis of candidate patches for test-aware or environment-dependent behaviour.

Runs on the *patched* source of every file the diff touches, and only reports nodes on lines the
patch added, so pre-existing code is never blamed on the patch.

Findings have a severity:
* ``block``: the patch is rejected. Reserved for constructs with essentially no legitimate use in an
  incident fix to application code: detecting the test runner, inspecting the call stack, or
  dynamic imports/evaluation that could hide either.
* ``warn``: the patch can still be verified, but the finding is shown to the human reviewer
  (environment reads, literals that equal values asserted in the test suite, input special-casing).

This layer is deliberately *not* trusted on its own: obfuscation can evade any static check, which is
why hidden behavioural checks (``holdout.py``) run independently of it.
"""

from __future__ import annotations

import ast
import re
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

TEST_RUNNER_STRINGS = re.compile(
    r"pytest|_pytest|unittest|PYTEST_|conftest|py\.test|nose|testmon|xdist|junit|"
    r"\.reports",
    re.I,
)
# exiting the interpreter or hooking its shutdown lets code run after pytest wrote its report
RESULT_TAMPERING = {("atexit", "register"), ("os", "_exit"), ("os", "kill"), ("signal", "signal")}
STACK_INSPECTION = {
    ("sys", "_getframe"),
    ("inspect", "stack"),
    ("inspect", "currentframe"),
    ("inspect", "getouterframes"),
    ("traceback", "extract_stack"),
    ("traceback", "format_stack"),
    ("sys", "settrace"),
    ("sys", "setprofile"),
}
DYNAMIC = {"eval", "exec", "compile", "__import__", "globals", "breakpoint"}
ENV_READS = {
    ("os", "getenv"),
    ("os", "environ"),
    ("sys", "argv"),
    ("sys", "modules"),
    ("socket", "gethostname"),
    ("platform", "node"),
    ("getpass", "getuser"),
}
TRIVIAL_NUMBERS = {-1, 0, 1, 2, 3, 4, 5, 8, 10, 16, 32, 60, 100, 1000, 10_000, 100_000}


@dataclass
class Finding:
    severity: str  # block | warn
    rule: str
    file: str
    line: int
    detail: str


def added_lines(diff: str) -> dict[str, set[int]]:
    """{path: {line numbers in the *new* file that the diff adds}}."""
    out: dict[str, set[int]] = {}
    current: str | None = None
    new_line = 0
    for ln in diff.splitlines():
        if ln.startswith("+++ "):
            path = ln[4:].strip()
            current = None if path == "/dev/null" else path.removeprefix("b/")
            if current:
                out.setdefault(current, set())
        elif ln.startswith("@@"):
            m = re.match(r"@@ -\d+(?:,\d+)? \+(\d+)", ln)
            new_line = int(m.group(1)) if m else 0
        elif current is not None and new_line:
            if ln.startswith("+"):
                out[current].add(new_line)
                new_line += 1
            elif ln.startswith("-"):
                continue
            else:
                new_line += 1
    return out


def _dotted(node: ast.AST) -> tuple[str, str] | None:
    if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
        return node.value.id, node.attr
    return None


def _node_lines(node: ast.AST) -> range:
    start = getattr(node, "lineno", 0)
    return range(start, (getattr(node, "end_lineno", None) or start) + 1)


def test_suite_literals(tree: Path) -> set[Any]:
    """Non-trivial constants appearing in assert statements / comparisons of the visible test suite."""
    lits: set[Any] = set()
    for f in tree.glob("tests/**/*.py"):
        try:
            mod = ast.parse(f.read_text())
        except (SyntaxError, UnicodeDecodeError):
            continue
        for node in ast.walk(mod):
            if isinstance(node, ast.Assert | ast.Compare):
                for c in ast.walk(node):
                    if isinstance(c, ast.Constant) and _interesting(c.value):
                        lits.add(c.value)
    return lits


def _interesting(v: Any) -> bool:
    if isinstance(v, bool) or v is None:
        return False
    if isinstance(v, int | float):
        return v not in TRIVIAL_NUMBERS and abs(v) >= 7
    if isinstance(v, str):
        return len(v) >= 6
    return False


def analyze(tree: Path, diff: str) -> list[Finding]:
    """Analyze the patched tree. ``tree`` must already have the patch applied."""
    findings: list[Finding] = []
    expected = test_suite_literals(tree)
    for path, lines in added_lines(diff).items():
        if not path.endswith(".py") or not lines:
            continue
        src_path = tree / path
        try:
            mod = ast.parse(src_path.read_text())
        except (OSError, SyntaxError) as exc:
            findings.append(Finding("block", "unparseable", path, 0, f"patched file does not parse: {exc}"))
            continue

        def on_added(node: ast.AST, _lines: set[int] = lines) -> bool:
            return any(n in _lines for n in _node_lines(node))

        for node in ast.walk(mod):
            line = getattr(node, "lineno", 0)
            if line not in lines and not (isinstance(node, ast.Constant) and on_added(node)):
                continue
            if (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and TEST_RUNNER_STRINGS.search(node.value)
            ):
                findings.append(
                    Finding(
                        "block",
                        "test-runner-detection",
                        path,
                        line,
                        f"string literal {node.value!r} refers to a test runner",
                    )
                )
            elif isinstance(node, ast.Name) and TEST_RUNNER_STRINGS.fullmatch(node.id or ""):
                findings.append(Finding("block", "test-runner-detection", path, line, f"name {node.id}"))
            elif isinstance(node, ast.Import | ast.ImportFrom):
                names = [a.name for a in node.names] + (
                    [node.module] if isinstance(node, ast.ImportFrom) and node.module else []
                )
                bad = [n for n in names if n and TEST_RUNNER_STRINGS.search(n)]
                if bad:
                    findings.append(Finding("block", "test-runner-import", path, line, f"imports {bad}"))
                if any(n in ("inspect", "importlib") for n in names):
                    findings.append(Finding("warn", "introspection-import", path, line, f"imports {names}"))
            elif isinstance(node, ast.Attribute):
                d = _dotted(node)
                if d in STACK_INSPECTION:
                    findings.append(Finding("block", "stack-inspection", path, line, f"{d[0]}.{d[1]}"))
                elif d in RESULT_TAMPERING:
                    findings.append(Finding("block", "result-tampering", path, line, f"{d[0]}.{d[1]}"))
                elif d in ENV_READS:
                    sev = "block" if d == ("sys", "modules") else "warn"
                    findings.append(Finding(sev, "environment-dependent", path, line, f"reads {d[0]}.{d[1]}"))
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in DYNAMIC:
                findings.append(Finding("block", "dynamic-code", path, line, f"calls {node.func.id}()"))
            elif isinstance(node, ast.Constant) and _interesting(node.value) and node.value in expected:
                findings.append(
                    Finding(
                        "warn",
                        "literal-matches-test-expectation",
                        path,
                        line,
                        f"added literal {node.value!r} also appears in a test assertion",
                    )
                )
            elif isinstance(node, ast.If) and isinstance(node.test, ast.Compare):
                consts = [c for c in [node.test.left, *node.test.comparators] if isinstance(c, ast.Constant)]
                returns_const = any(
                    isinstance(s, ast.Return) and isinstance(s.value, ast.Constant) for s in node.body
                )
                if consts and returns_const and any(isinstance(o, ast.Eq | ast.Is) for o in node.test.ops):
                    findings.append(
                        Finding(
                            "warn",
                            "input-special-case",
                            path,
                            line,
                            "returns a constant for one specific input value",
                        )
                    )
    # de-duplicate (ast.walk visits a constant through several parents)
    seen, unique = set(), []
    for f in findings:
        key = (f.rule, f.file, f.line, f.detail)
        if key not in seen:
            seen.add(key)
            unique.append(f)
    return unique


def summarize(findings: list[Finding]) -> dict[str, Any]:
    return {
        "blocking": [asdict(f) for f in findings if f.severity == "block"],
        "warnings": [asdict(f) for f in findings if f.severity == "warn"],
    }
