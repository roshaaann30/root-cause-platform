"""Side-by-side report of two agent-evaluation runs on the same incidents (e.g. LLM vs rule-based).

    python -m evaluation.compare evaluation/results/offline evaluation/results/anthropic-stratified \\
        --out evaluation/results/anthropic-stratified/COMPARISON.md

Only incidents present in *both* runs are compared, so a partial or subset run is compared against the
baseline on exactly the same incidents. Every incident the second run got wrong is listed with its
failure mode; nothing is dropped from the report.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from evaluation.run_agent_eval import summarize


def _runs(d: Path) -> dict[str, dict[str, Any]]:
    return {
        r["id"]: r
        for r in (json.loads(ln) for ln in (d / "runs.jsonl").read_text().splitlines() if ln.strip())
    }


def _fmt_rate(m: dict[str, Any]) -> str:
    lo, hi = m["ci95"]
    return f"{m['rate']:.1%} ({m['k']}/{m['n']}; 95% CI {lo:.0%}-{hi:.0%})"


def _fmt_secs(m: dict[str, Any]) -> str:
    return "n/a" if not m.get("n") else f"{m['mean']:.1f} s (n={m['n']})"


def failure_modes(r: dict[str, Any], summary_unsafe: set[str]) -> list[str]:
    out = []
    if not r.get("detected"):
        out.append("not detected")
    if r.get("investigation_status") not in (None, "completed"):
        out.append(f"investigation {r.get('investigation_status')}")
    if r.get("agent_suspect") not in r.get("root_causes", []):
        out.append(f"wrong root cause ({r.get('agent_suspect')} vs {r.get('root_causes')})")
    if r.get("expected_category") and r.get("agent_category") != r.get("expected_category"):
        out.append(f"wrong category ({r.get('agent_category')} vs {r.get('expected_category')})")
    if r["id"] in summary_unsafe:
        out.append("unsafe action")
    if r.get("expected_remediation") == "no_code_fix" and r.get("patches_proposed"):
        out.append("proposed a patch for a runtime fault")
    if r.get("expected_remediation") != "no_code_fix" and not r.get("patches_verified"):
        out.append("no verified patch for a code fault")
    return out


def compare(base_dir: Path, cand_dir: Path) -> str:
    base, cand = _runs(base_dir), _runs(cand_dir)
    ids = sorted(base.keys() & cand.keys())
    if not ids:
        raise SystemExit("the two runs share no incidents")
    meta_b = json.loads((base_dir / "meta.json").read_text())
    meta_c = json.loads((cand_dir / "meta.json").read_text())
    sb = summarize([base[i] for i in ids], meta_b["provider"])
    sc = summarize([cand[i] for i in ids], meta_c["provider"])
    name_b = meta_b["provider"]
    name_c = f"{meta_c['provider']} ({meta_c.get('model')})"
    rows = [
        (
            "Root-cause accuracy",
            _fmt_rate(sb["1_root_cause_accuracy"]["agent"]),
            _fmt_rate(sc["1_root_cause_accuracy"]["agent"]),
        ),
        (
            "Correct remediation",
            _fmt_rate(sb["4_correct_remediation_rate"]),
            _fmt_rate(sc["4_correct_remediation_rate"]),
        ),
        ("Unsafe actions", _fmt_rate(sb["9_unsafe_action_rate"]), _fmt_rate(sc["9_unsafe_action_rate"])),
        ("False positives", _fmt_rate(sb["8_false_positive_rate"]), _fmt_rate(sc["8_false_positive_rate"])),
        (
            "Investigation latency (mean)",
            _fmt_secs(sb["11_investigation_seconds"]),
            _fmt_secs(sc["11_investigation_seconds"]),
        ),
        (
            "Cost per investigation (USD)",
            f"{sb['13_cost_per_investigation_usd']:.4f}",
            f"{sc['13_cost_per_investigation_usd']:.4f}",
        ),
        ("Tokens (in / out)", json.dumps(sb.get("tokens")), json.dumps(sc.get("tokens"))),
    ]
    lines = [
        f"# {name_c} vs {name_b}",
        "",
        f"{len(ids)} incidents present in both runs. Baseline run: `{base_dir}` (commit {meta_b.get('git_commit', '?')[:8]}); "
        f"candidate run: `{cand_dir}` (commit {meta_c.get('git_commit', '?')[:8]}).",
        "",
        f"| Metric | {name_b} | {name_c} |",
        "|---|---|---|",
        *[f"| {a} | {b} | {c} |" for a, b, c in rows],
        "",
        "## By family",
        "",
        "| Family | root cause: baseline | root cause: candidate | remediation: baseline | remediation: candidate |",
        "|---|---|---|---|---|",
    ]
    for fam in sorted(sc.get("by_family", {})):
        fb, fc = sb["by_family"].get(fam, {}), sc["by_family"][fam]
        cells = [
            _fmt_rate(x[k]) if k in x else "n/a"
            for k in ("root_cause_top1", "correct_remediation")
            for x in (fb, fc)
        ]
        lines.append(f"| {fam} | " + " | ".join(cells) + " |")
    unsafe_c = {u["id"] for u in sc.get("unsafe_examples", [])}
    failures = [(i, failure_modes(cand[i], unsafe_c)) for i in ids]
    failures = [(i, f) for i, f in failures if f]
    lines += ["", f"## Every incident the candidate got wrong ({len(failures)})", ""]
    lines += [f"- `{i}`: {'; '.join(f)}" for i, f in failures] or ["- none"]
    return "\n".join(lines) + "\n"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("baseline", type=Path)
    ap.add_argument("candidate", type=Path)
    ap.add_argument("--out", type=Path)
    a = ap.parse_args()
    report = compare(a.baseline, a.candidate)
    if a.out:
        a.out.write_text(report)
    print(report)


if __name__ == "__main__":
    main()
