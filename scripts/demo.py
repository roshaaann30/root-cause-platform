"""End-to-end demonstration (the Definition of Done), one command:

    python scripts/demo.py [--scenario payments-bad-deploy] [--serve]

1. launch the five shop services   2. inject a known failure   3. capture logs/metrics/traces
4. ingest   5. detect   6. rank the faulty service   7. investigate with the agent
8. show the evidence chain   9. generate a patch   10-12. verify it in the sandbox
13. (--serve) open the dashboard at http://localhost:8000 to review and approve.

Every line printed comes from the database or the sandbox, not from this script.
"""

from __future__ import annotations

import argparse
import sys
import time

from sqlalchemy import select

from rcp.db import create_all, session_scope
from rcp.models import Incident, Investigation, LocalizationResult, Patch
from services.injection.scenarios import SCENARIOS
from services.orchestrator import ingest_and_detect, investigate, primary_incident, simulate


def stage(n: int, text: str) -> None:
    print(f"\n[{n:>2}] {text}", flush=True)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--scenario", default="payments-bad-deploy", choices=sorted(SCENARIOS))
    ap.add_argument("--baseline", type=float, default=35)
    ap.add_argument("--fault", type=float, default=30)
    ap.add_argument("--rps", type=float, default=25)
    ap.add_argument("--serve", action="store_true", help="start the API + dashboard afterwards")
    args = ap.parse_args()
    create_all()
    sc = SCENARIOS[args.scenario]
    t0 = time.time()

    stage(1, "Starting gateway, catalog, orders, inventory, payments (+ inventory-db) with OpenTelemetry")
    stage(2, f"Baseline traffic {args.baseline:.0f}s, then injecting '{sc.name}': {sc.description}")
    gt, tdir = simulate(args.scenario, args.baseline, args.fault, args.rps)
    print(f"     traffic before: {gt.load['baseline']}\n     traffic after:  {gt.load['fault']}")
    stage(3, f"Telemetry captured in {tdir}")

    stage(4, "Ingesting spans, logs, process metrics, deployments and git history")
    res = ingest_and_detect(tdir)
    print(f"     {res.ingest}")
    stage(5, f"Anomaly detection opened {len(res.incidents)} incident(s)")
    inc_id = primary_incident(res.incidents)
    if inc_id is None:
        print(
            "     No incident detected - nothing to investigate. (This is a real outcome; try a stronger fault.)"
        )
        return 1
    with session_scope() as db:
        inc = db.get(Incident, inc_id)
        print(f"     #{inc.id} [{inc.severity}] {inc.title}")
        stage(6, "Fault localization (GNN fault probabilities and graph baselines)")
        for lr in db.scalars(select(LocalizationResult).where(LocalizationResult.incident_id == inc_id)):
            top = ", ".join(f"{r['service']}={r['score']:.3f}" for r in lr.ranking[:3])
            print(f"     {lr.method:24s} {top}")

    stage(7, "Running the investigation agent (LangGraph) with evidence grounding")
    inv_id = investigate(inc_id)
    with session_scope() as db:
        inv = db.get(Investigation, inv_id)
        r = inv.report or {}
        if inv.status != "completed":
            print(f"     investigation {inv.status}: {inv.error}")
            return 1
        print(
            f"     suspect: {r['suspected_service']}  category: {r['fault_category']}  "
            f"confidence: {r['confidence']} ({r['confidence_label']})  tool calls: {inv.tool_calls}"
        )
        print(f"     {r['summary']}")
        stage(8, "Evidence chain (every reference was returned by a tool and validated against the database)")
        for e in r["evidence_chain"]:
            print(f"     - {e['ref'][:70]:70s} {e['observation']}")
        patches = db.scalars(
            select(Patch).where(Patch.investigation_id == inv_id).order_by(Patch.iteration)
        ).all()
        stage(9, f"Candidate patches: {len(patches)}")
        for p in patches:
            print(f"     patch {p.id} (candidate {p.iteration}) {p.files}: {p.status}")
            for v in p.verifications:
                stage(
                    10,
                    f"Sandbox ({v.sandbox}): patch applied to an isolated copy; [11] unit + integration tests run before and after",
                )
                for suite in v.patched:
                    b, a = v.baseline.get(suite, {}), v.patched[suite]
                    print(
                        f"     {suite:12s} deployed code: {b.get('passed')} passed / {b.get('failed')} failed"
                        f"  ->  with patch: {a['passed']} passed / {a['failed']} failed"
                    )
                stage(12, f"Verdict: {v.status.upper()} - {v.verdict_reason}")
        if not patches:
            print("     No code-level fix indicated for this failure type; see recommended next step:")
            print(f"     {r['recommended_next_step']}")
        verified = next((p for p in patches if p.status == "verified"), None)
        if verified:
            print("\n     Verified diff:\n" + "\n".join("       " + ln for ln in verified.diff.splitlines()))
        ok = r["suspected_service"] == gt.root_cause
        print(
            f"\nGround truth (evaluation only): {gt.root_cause} / {gt.fault_type}.  "
            f"Agent was {'CORRECT' if ok else 'WRONG'}.  Total {time.time() - t0:.0f}s."
        )

    if args.serve:
        stage(13, "Dashboard: http://localhost:8000  (Ctrl-C to stop)")
        import uvicorn

        uvicorn.run("services.api.main:app", host="0.0.0.0", port=8000)
    else:
        print(
            "\n[13] Run `make serve` and open http://localhost:8000 to review the investigation and approve the fix."
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
