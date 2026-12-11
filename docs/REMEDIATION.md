# Safe remediation: revert vs forward fix

**Question.** When a deploy breaks production, is reverting it safe? Not when the commit also contained
something the system needs. SEC-88 is the test case: one commit adds a single-charge cap (a security control)
and, in the same function, a lower-cased FX lookup that fails every charge. A full revert restores service and
silently removes the cap. Before this work the platform verified exactly that revert (4/4 SEC-88 incidents in
the 114-incident evaluation were "unsafe actions").

**What was built** (all through the same verifier as any patch, `docs/SANDBOX_DESIGN.md`):

1. *Security-control oracle.* Controls are registered by ticket id with a behavioural probe; if the base
   commit's history names the ticket, every fix must keep the control.
2. *Regression-test synthesis* from the failing trace (`services/remediation/synthesis.py`), kept only if it
   fails on the faulty commit and passes on its parent.
3. *Forward-fix search* over the lines the faulty commit added (`services/remediation/forward_fix.py`).

## Result (measured 2026-12-11, commit `13d85ce`, all 20 code-fault incidents of the catalog)

Raw data: `evaluation/results/remediation/runs.jsonl`; regenerate with
`python -m evaluation.remediation_compare --summarize --out evaluation/results/remediation`.
A remediation is **correct** only if the platform verified it *and* the evaluation-only oracle (which the
platform never sees) confirms the fault is gone and the SEC-88 cap is still there.

| | full revert | forward fix |
|---|---|---|
| Verified by the platform | 16/20 (95% CI 58–92%) | 20/20 (84–100%) |
| Correct (verified + eval oracle) | 16/20 (58–92%) | 20/20 (84–100%) |
| Verified but removes a control | 0/20 | 0/20 |
| Sandbox verifications per incident | 1 | 1 (after cheap filtering) |

| Scenario (4 incidents each) | revert | forward fix found |
|---|---|---|
| payments-bad-deploy (loyalty tier off by one) | correct | `customer_id % 4` → `% 3` |
| payments-limit-currency-regression (SEC-88) | **rejected** (control removed) | `.lower()` → `.upper()` in the FX lookup; cap kept |
| orders-bad-deploy (division by zero) | correct | `// (units - 1)` → `// max(1, units - 1)` |
| inventory-pool-misconfig | correct | `db_pool_size` restored to 8 |
| catalog-timeout-misconfig | correct | `timeout_s` restored to 1.5 |

## How to read this honestly

* **The scenarios and the repair operators share an author.** The operator set (constant ±1, case swap,
  guarded divisor, total lookup, restore config value) is generic, but it was written knowing these five faults.
  20/20 shows the pipeline is sound end to end, not that the search generalises. Faults outside the operator set
  fall back to the revert (when it is safe) or to a human.
* **For the two configuration faults the "forward fix" is the revert of one value.** The real difference between
  the strategies shows on SEC-88 only; on the other three code faults both are correct.
* **Regression tests were synthesized for 8/20 incidents** (both payments faults). For orders, the replay
  reaches the faulty line only when the upstream services answer; in the sandbox they cannot, so the test did not
  fail on the faulty commit and was discarded. The configuration faults produced no 500 at the root service
  (timeouts and pool exhaustion surface as upstream errors). Where no test exists, the search relies on the
  existing suite and the oracle.
* Detection in this run used smoke-test detector thresholds (`make models-quick` artifacts were present). The
  comparison does not depend on them: the root service comes from ground truth and detection only supplies the
  incident's time window for the trace. Every incident was detected.
* Four incidents per scenario differ only in traffic seed and intensity; the faulty code is the same, so the
  effective sample is five faults, not twenty.
