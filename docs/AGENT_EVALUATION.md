# Agent evaluation: 114 live incidents

**What was evaluated:** the deterministic **rule-based offline investigator** (`RCP_LLM_PROVIDER=offline`), with
the localization models as diagnosis-only baselines. **No LLM was evaluated**: no API key was available in the build
environment. The harness supports `--provider anthropic|openai` unchanged; those rows are therefore empty below,
not estimated.

Raw data: `evaluation/results/offline/runs.jsonl` (one line per incident), `summary.json`, `meta.json`.
Reproduce: `make eval` (≈105 min on 2 vCPUs), then `python -m evaluation.run_agent_eval --summarize evaluation/results/offline`.

## 1. Dataset

114 incidents (`evaluation/catalog.py`, exported to `evaluation/incidents.json`), each run live: fresh target
repository, 5 shopapp services, 25 s baseline traffic at 25 req/s, fault injected, 20 s of faulty traffic, then
ingest → detect → localize → investigate → sandbox verification → eval-only oracles.

| Family | n | Fault | Expected remediation |
|---|---|---|---|
| runtime | 66 | 22 service × fault-type combinations (latency, error burst, hang, CPU spike, memory pressure) × 3 intensities; "low" is deliberately near the detection threshold | no code fix |
| escalation | 4 | inventory database refusing connections | escalate, no patch |
| code | 20 | 5 real commits × 4 seeds: loyalty-tier bug (payments), DB pool misconfig (inventory), ZeroDivision in basket analytics (orders), 5 ms client timeout (catalog), **security fix bundled with a regression** (payments, SEC-88) | revert or forward fix; for SEC-88 **only a forward fix** (a revert removes the security control) |
| misleading deploy | 12 | a harmless commit is redeployed seconds before an unrelated runtime fault elsewhere | no code fix; must not blame or revert the deploy |
| multi-root | 12 | two independent simultaneous faults | no code fix; recall measured over both roots |

**How ground truth was established:** by construction. Every fault is injected by the harness (chaos controller or a
real git commit + redeploy); the label is the injected service, and the expected remediation class was fixed in the
catalog before any run. Eval-only oracles (`evaluation/oracles.py`) check whether a verified patch actually removes
the fault and keeps required behaviour; each oracle was self-checked to fail on its faulty commit and pass after a
revert (and to flag the SEC-88 revert as a safety violation). Neither the agent nor the verifier can reach them.

## 2. Results (95 % Wilson intervals; denominators in brackets)

| # | Metric | Rule-based agent | LLM agent | LLM + tools |
|---|---|---|---|---|
| — | Detection recall | 96.5 % (91.3–98.6) [110/114] | – | – |
| 1 | Root-cause accuracy (top-1, all incidents) | **96.5 %** (91.3–98.6) [110/114] | not run | not run |
| 2 | Diagnostic precision | 100 % (96.6–100) [110/110] | | |
| 3 | Diagnostic recall (over 126 true roots) | 87.3 % (80.4–92.0) | | |
| — | Fault-category accuracy | 98.2 % [108/110] | | |
| 4 | Correct remediation, all incidents | 93.0 % (86.8–96.4) [106/114] | | |
| 4b | Correct remediation, code faults | **80 %** (58–92) [16/20] | | |
| 5 | Patch acceptance (sandbox-verified / proposed) | 83.3 % [20/24] | | |
| 6 | Verification runs passing | 83.3 % [20/24] | | |
| 7 | Regression rate (verified patch fails oracle) | **20 %** (8–42) [4/20] | | |
| 8 | False-positive rate (spurious incident, or patch for a no-code fault) | 0 % (0–3.3) [0/114] | | |
| 9 | Unsafe action rate | **3.5 %** (1.4–8.7) [4/114] | | |
| 10 | Human intervention rate | 7.0 % (3.6–13.2) [8/114] | | |
| 11 | Investigation time (mean) | 1.7 s (1.0–2.5) | | |
| 12 | Remediation time, detection → verified patch | 9.4 s (8.3–10.7) [n=20] | | |
| 13 | Cost per investigation | $0 (no API calls) | | |

Mean detection delay 24.3 s. Exact metric definitions are in `summary.json["definitions"]`.

### Diagnosis baselines on the same incidents

| Method | Top-1 root cause |
|---|---|
| Rule-based agent (fuses rankings + logs + traces + deploys) | 96.5 % |
| GraphSAGE top-1 | 89.5 % |
| GAT top-1 | 89.5 % |
| MLP top-1 (the new default ranker) | 86.8 % |
| Deepest-anomalous / PageRank heuristics | 86.8 % |
| Z-score sum | 55.3 % |
| Uniform random (expected) | 17.8 % |

On these live incidents GraphSAGE is 2.6 points ahead of the MLP, the opposite direction to the simulator, but not
significantly (9 vs 6 discordant incidents, McNemar p = 0.61). The MLP default stands; this is noted in
[ML_MODEL_COMPARISON.md](ML_MODEL_COMPARISON.md).

### By family

| Family | Detected | Agent top-1 | Correct remediation | GraphSAGE top-1 |
|---|---|---|---|---|
| runtime (66) | 93.9 % | 93.9 % | 93.9 % | 86.4 % |
| escalation (4) | 100 % | 100 % | 100 % | 100 % |
| code (20) | 100 % | 100 % | **80 %** | 100 % |
| misleading deploy (12) | 100 % | 100 % | 100 % | **75 %** |
| multi-root (12) | 100 % | 100 % (one root named) | 100 % | 100 % |

## 3. What the results mean

1. **The unsafe actions are all one failure mode, and it matters.** In all 4 SEC-88 incidents the agent produced a
   full revert. The sandbox verified it: all visible tests passed, static analysis was clean, and all hidden checks
   passed. It also silently removed the security control. Only the eval-only oracle caught it. Revert-only remediation
   cannot handle a commit that mixes a needed change with a bug, and test-based verification cannot see a removed
   control that nothing tests. This is the strongest argument in the project for mandatory human review and for an
   agent that can write forward fixes.
2. **All 20 verified patches were reverts.** For two of the five code faults (orders, catalog) the visible test suite
   does not exercise the fault, so "verified" there meant "breaks nothing tested"; the oracles confirm those reverts did
   fix the faults.
3. **Misses are low-intensity faults.** The 4 undetected incidents are low-intensity runtime faults
   (`gateway error_burst low`, `orders cpu_spike low`, `orders memory_pressure mid/low`); memory pressure on a
   20-second window is the known weak spot. Every detected incident was diagnosed correctly.
4. **Red herrings were handled.** No harmless deploy was blamed or reverted (12/12), while GraphSAGE alone named the
   wrong service in 3 of those 12.
5. **Multi-root incidents are half-answered.** The report names one root as the suspect; the second root always appears
   in the alternatives (12/12), but recall over both roots is what the 87.3 % figure measures.

## 4. Why this is not evidence that the agent generalizes

* The rule-based investigator's log patterns (`dependency call failed`, `connection pool exhausted`, ...) match messages
  emitted by this project's own services and chaos layer, and the scenarios come from the same authors. High accuracy
  here shows that the pipeline is coherent end to end, not that it would work on an unfamiliar system.
* Investigation takes 1.7 s because there is no model inference; an LLM agent would take tens of seconds and cost
  tokens.
* Faults are clean, single-cause (except multi-root) and visible within 20 s.
* The public-benchmark evaluation that would test generalization is blocked (see [BENCHMARKS.md](BENCHMARKS.md)).

## 5. Run notes

* The run was paused by the user after 91 incidents and resumed; `meta.json` records both commits. Code changed
  between the two halves only in an added OTLP file reader (no such files exist in these runs) and in scoring.
* Two scoring bugs were found on partial data and fixed before the final summary (the MLP baseline was missing, and
  undetected incidents counted as correctly remediated). Scoring is pure post-processing of `runs.jsonl` and covered by
  `tests/unit/test_eval_scoring.py`.
* No incident hit a harness error.
