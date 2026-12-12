"""Pre-registered sensitivity analysis of the RCAEval adapter (docs/SENSITIVITY_PROTOCOL.md).

    python -m evaluation.rcaeval_sensitivity --cases data/rcaeval --out evaluation/results/rcaeval-sensitivity

Runs the same cases through every mapping variant in ``ml.external.rcaeval.VARIANTS`` and reports AC@1 per
method, overall and for resource faults (cpu, mem, disk) vs network faults (delay, loss, socket). The models
and cases are identical across variants, so every difference is caused by the mapping, not by sampling.
"""

from __future__ import annotations

import argparse
import json
from collections import defaultdict
from pathlib import Path
from typing import Any

import ml.external.rcaeval as adapter
from evaluation.run_external_eval import rank_case

NETWORK = {"delay", "loss", "socket"}
RESOURCE = {"cpu", "mem", "disk"}
FOCUS = ("mlp", "zscore_sum", "graph_pagerank", "graphsage", "gat")
THRESHOLD = 0.20  # pre-registered: see the protocol


def ac1(rows: list[dict[str, Any]], method: str) -> float | None:
    rs = [r["ranks"][method] for r in rows if method in r.get("ranks", {})]
    return sum(x == 1 for x in rs) / len(rs) if rs else None


def run(cases: Path, out: Path) -> dict[str, Any]:
    dirs = sorted(p for p in cases.iterdir() if p.is_dir() and not p.name.startswith("."))
    results: dict[str, Any] = {}
    out.mkdir(parents=True, exist_ok=True)
    for variant in adapter.VARIANTS:
        adapter.VARIANT = variant
        rows = [rank_case(d) for d in dirs]
        (out / f"cases_{variant}.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
        ok = [r for r in rows if "ranks" in r]
        groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for r in ok:
            groups["all"].append(r)
            groups[
                "network" if r["fault"] in NETWORK else "resource" if r["fault"] in RESOURCE else "other"
            ].append(r)
        results[variant] = {
            g: {"n": len(rs), **{m: ac1(rs, m) for m in FOCUS}} for g, rs in groups.items()
        } | {"skipped": len(rows) - len(ok)}
        print(variant, json.dumps({g: v for g, v in results[variant].items() if g != "skipped"}), flush=True)
    adapter.VARIANT = "baseline"
    return results


def report(results: dict[str, Any]) -> str:
    base = results["baseline"]
    lines = [
        "# RCAEval adapter sensitivity (pre-registered)",
        "",
        "AC@1 per mapping variant. Same cases and models in every row, so differences come from the mapping only.",
        "",
        "| variant | group | n | " + " | ".join(FOCUS) + " |",
        "|---|---|---|" + "---|" * len(FOCUS),
    ]
    for v, groups in results.items():
        for g in ("all", "resource", "network"):
            if g in groups:
                row = groups[g]
                cells = ["n/a" if row[m] is None else f"{row[m]:.2f}" for m in FOCUS]
                lines.append(f"| {v} | {g} | {row['n']} | " + " | ".join(cells) + " |")
    lines += ["", "## Decision (rule fixed in docs/SENSITIVITY_PROTOCOL.md before running)", ""]
    b = base.get("network", {}).get("mlp")
    best = max(
        (
            (v, g["network"]["mlp"])
            for v, g in results.items()
            if "network" in g and g["network"]["mlp"] is not None
        ),
        key=lambda t: t[1],
        default=(None, None),
    )
    if b is None or best[1] is None:
        lines.append("Not decidable: no network-fault cases.")
    elif best[1] - b >= THRESHOLD:
        lines.append(
            f"**Supported.** MLP AC@1 on network faults rises from {b:.2f} (baseline) to {best[1]:.2f} with "
            f"`{best[0]}` (>= {THRESHOLD:.2f}): the metric mapping explains a substantial part of the gap."
        )
    else:
        lines.append(
            f"**Not supported.** No variant raises MLP AC@1 on network faults by {THRESHOLD:.2f} or more (baseline "
            f"{b:.2f}, best {best[1]:.2f} with `{best[0]}`): the mapping does not explain the gap; distribution shift "
            "between simulated and real fault signatures remains the main explanation."
        )
    return "\n".join(lines) + "\n"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cases", type=Path, required=True)
    ap.add_argument("--out", type=Path, default=Path("evaluation/results/rcaeval-sensitivity"))
    a = ap.parse_args()
    results = run(a.cases, a.out)
    (a.out / "summary.json").write_text(json.dumps(results, indent=1))
    text = report(results)
    (a.out / "REPORT.md").write_text(text)
    print(text)


if __name__ == "__main__":
    main()
