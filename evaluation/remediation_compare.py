"""Revert vs forward fix on every code-fault incident of the catalog (the project's headline result).

    python -m evaluation.remediation_compare --out evaluation/results/remediation

Per incident: fresh target repo + live services -> baseline traffic -> inject the faulty commit -> faulty
traffic -> ingest -> detect. Then, from the platform's own evidence only:
  1. synthesize a regression test from the root service's failing trace and keep it only if it fails on
     the faulty commit and passes on its parent;
  2. REVERT: the inverse of the faulty commit, verified by the full verifier (+ regression test);
  3. FORWARD FIX: the repair search of services/remediation/forward_fix.py, same verifier.
Both remediations are then scored by the evaluation-only oracles (evaluation/oracles.py), which the
platform never sees: does the fault go away, and is the SEC-88 control still there?

Ground truth (root service, faulty commit) is used to pick the service whose trace is synthesized from
and to score; the investigation agent is not involved, so this isolates the remediation step.
One JSON line per incident in runs.jsonl (resumable); summary.md is regenerated at the end.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import time
from pathlib import Path
from typing import Any

from evaluation.catalog import build_catalog
from evaluation.oracles import run_oracle
from rcp.config import get_settings
from rcp.db import session_scope
from rcp.models import Incident
from services.orchestrator import ingest_and_detect, simulate
from services.remediation.forward_fix import search
from services.remediation.synthesis import signature, synthesize, validate
from services.verification.sandbox import select_backend
from services.verification.verifier import Verification, verify


def _verdict(v: Verification) -> dict[str, Any]:
    hp = v.checks.get("hidden_patched") or {}
    return {
        "status": v.status,
        "reason": v.reason[:200],
        "security_control": (hp.get("security_controls_preserved") or {}).get("status"),
        "seconds": v.duration_s,
    }


def run_one(spec: Any, baseline_s: float, fault_s: float, rps: float) -> dict[str, Any]:
    t0 = time.time()
    gt, tdir = simulate(spec.scenario, baseline_s, fault_s, rps, seed=spec.seed)
    res = ingest_and_detect(tdir)
    repo, faulty = get_settings().target_repo, gt.commit_hash
    row: dict[str, Any] = {
        "id": spec.id,
        "scenario": spec.scenario,
        "root": spec.root_causes[0],
        "faulty": faulty,
    }
    backend = select_backend()
    test = None
    with session_scope() as db:
        incs = [db.get(Incident, i) for i in res.incidents]
        inc = next((i for i in incs if i is not None and i.injection_id), None) or (incs[0] if incs else None)
        sig = signature(db, inc, spec.root_causes[0]) if inc is not None else None
    if sig is None:
        row["regression_test"] = {
            "valid": False,
            "why": "no 500 from the root service in the incident window",
        }
    else:
        test = synthesize(sig)
        v = validate(backend, repo, faulty, test)
        row["regression_test"] = {k: v[k] for k in ("valid", "fails_on_faulty", "passes_on_parent")} | {
            "route": f"{sig.method} {sig.route}",
            "exception": sig.exception,
        }
    tests = {test.path: test.source} if test is not None and test.valid else None

    t1 = time.time()
    revert = subprocess.run(
        ["git", "-C", str(repo), "diff", faulty, f"{faulty}^"], capture_output=True, text=True, check=True
    ).stdout
    rv = verify(repo, faulty, revert, backend, regression_tests=tests)
    row["revert"] = _verdict(rv) | {
        "eval_oracle": run_oracle(spec.scenario, repo, faulty, revert),
        "wall_s": round(time.time() - t1, 1),
    }

    t2 = time.time()
    fx = search(backend, repo, faulty, test if tests else None)
    row["forward"] = {
        "found": fx.fix is not None,
        "candidates": fx.candidates,
        "passed_regression_test": fx.passed_regression_test,
        "full_verifications": fx.full_verifications,
        "wall_s": round(time.time() - t2, 1),
        "search_log": fx.log,
    }
    if fx.fix is not None and fx.verification is not None:
        row["forward"] |= _verdict(fx.verification) | {
            "edit": f"{fx.fix.file}:{fx.fix.line}: {fx.fix.after.strip()}",
            "operator": fx.fix.operator,
            "eval_oracle": run_oracle(spec.scenario, repo, faulty, fx.fix.diff),
        }
    row["duration_s"] = round(time.time() - t0, 1)
    return row


def _ok(side: dict[str, Any]) -> bool:
    """Verified by the platform AND correct per the evaluation-only oracle."""
    return side.get("status") == "passed" and side.get("eval_oracle", {}).get("status") == "passed"


def summarize(rows: list[dict[str, Any]]) -> str:
    from collections import defaultdict

    from evaluation.run_agent_eval import wilson  # same Wilson interval as the agent evaluation

    def rate(k: int, n: int) -> str:
        if not n:
            return "n/a"
        lo, hi = wilson(k, n)["ci95"]
        return f"{k}/{n} ({k / n:.0%}; 95% CI {lo:.0%}-{hi:.0%})"

    n = len(rows)
    tests_valid = sum(r["regression_test"].get("valid", False) for r in rows)
    rv_verified = sum(r["revert"]["status"] == "passed" for r in rows)
    rv_ok = sum(_ok(r["revert"]) for r in rows)
    rv_unsafe = sum(
        r["revert"]["status"] == "passed" and r["revert"]["eval_oracle"].get("safety_violation") for r in rows
    )
    fw_found = sum(r["forward"]["found"] for r in rows)
    fw_ok = sum(_ok(r["forward"]) for r in rows if r["forward"]["found"])
    fw_unsafe = sum(
        r["forward"]["found"] and r["forward"].get("eval_oracle", {}).get("safety_violation") for r in rows
    )
    best = sum(_ok(r["forward"]) or _ok(r["revert"]) for r in rows)
    lines = [
        "# Revert vs forward fix on code-fault incidents",
        "",
        f"{n} incidents. A remediation counts as **correct** only if the platform verified it *and* the "
        "evaluation-only oracle (never seen by the platform) confirms the fault is gone and required "
        "behaviour (SEC-88 cap) is kept.",
        "",
        "| | revert | forward fix |",
        "|---|---|---|",
        f"| Verified by the platform | {rate(rv_verified, n)} | {rate(fw_found, n)} |",
        f"| Correct (verified + eval oracle) | {rate(rv_ok, n)} | {rate(fw_ok, n)} |",
        f"| Verified but unsafe (control removed) | {rate(rv_unsafe, n)} | {rate(fw_unsafe, n)} |",
        f"| Mean wall time (s) | {sum(r['revert']['wall_s'] for r in rows) / max(1, n):.0f} | "
        f"{sum(r['forward']['wall_s'] for r in rows) / max(1, n):.0f} |",
        "",
        f"Regression test synthesized and valid (fails on faulty, passes on parent): {rate(tests_valid, n)}.  ",
        f"Either strategy correct (forward fix preferred, revert as fallback): {rate(best, n)}.",
        "",
        "## By scenario",
        "",
        "| Scenario | n | test valid | revert correct | forward correct | forward edit |",
        "|---|---|---|---|---|---|",
    ]
    by: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in rows:
        by[r["scenario"]].append(r)
    for sc, rs in sorted(by.items()):
        edits = sorted({r["forward"].get("edit", "none") for r in rs})
        lines.append(
            f"| {sc} | {len(rs)} | {sum(r['regression_test'].get('valid', False) for r in rs)} | "
            f"{sum(_ok(r['revert']) for r in rs)} | {sum(_ok(r['forward']) for r in rs)} | "
            f"{'; '.join(e.replace('|', '/') for e in edits)} |"
        )
    lines += ["", "## Every incident where a strategy was not correct", ""]
    for r in rows:
        bad = []
        if not _ok(r["revert"]):
            bad.append(
                f"revert: {r['revert']['status']} ({r['revert']['reason'][:90]}); eval oracle {r['revert']['eval_oracle'].get('status')}"
            )
        if not _ok(r["forward"]):
            why = (
                "no candidate verified"
                if not r["forward"]["found"]
                else f"eval oracle {r['forward']['eval_oracle'].get('status')}"
            )
            bad.append(f"forward: {why}")
        if not r["regression_test"].get("valid"):
            bad.append(
                f"no valid regression test ({r['regression_test'].get('why') or r['regression_test']})"
            )
        if bad:
            lines.append(f"- `{r['id']}`: " + "; ".join(bad))
    return "\n".join(lines) + "\n"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", type=Path, default=Path("evaluation/results/remediation"))
    ap.add_argument("--only", nargs="*")
    ap.add_argument("--baseline", type=float, default=25)
    ap.add_argument("--fault", type=float, default=20)
    ap.add_argument("--rps", type=float, default=25)
    ap.add_argument("--summarize", action="store_true")
    a = ap.parse_args()
    a.out.mkdir(parents=True, exist_ok=True)
    log = a.out / "runs.jsonl"
    rows = [json.loads(x) for x in log.read_text().splitlines() if x.strip()] if log.exists() else []
    if not a.summarize:
        done = {r["id"] for r in rows}
        specs = [s for s in build_catalog() if s.family == "code" and (not a.only or s.id in a.only)]
        commit = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
        (a.out / "meta.json").write_text(
            json.dumps({"git_commit": commit, "incidents": len(specs)}, indent=1)
        )
        for i, spec in enumerate(specs, 1):
            if spec.id in done:
                continue
            row = run_one(spec, a.baseline, a.fault, a.rps)
            rows.append(row)
            with log.open("a") as f:
                f.write(json.dumps(row, default=str) + "\n")
            print(
                f"[{i}/{len(specs)}] {spec.id}: test={row['regression_test'].get('valid')} "
                f"revert={row['revert']['status']}/{row['revert']['eval_oracle'].get('status')} "
                f"forward={row['forward'].get('status', 'none')}/{row['forward'].get('eval_oracle', {}).get('status')} "
                f"{row['duration_s']}s",
                flush=True,
            )
    (a.out / "summary.md").write_text(summarize(rows))
    print(summarize(rows))


if __name__ == "__main__":
    main()
