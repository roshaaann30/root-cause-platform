# Interview guide: the ten hardest design decisions

Each entry: the decision, the alternatives that were considered, why this one, what it costs, and where
to look (code + the test that pins it). It deliberately contains no answers to the review questions; it is
the map, not the exam.

---

## 1. The behavioural verdict is computed outside the process that runs the patch

**Decision.** The patched service runs in the sandbox and is driven over a Unix socket from the platform
process, which never imports patched code (`services/verification/oracle/`).

**Alternatives.** (a) Keep the checks in the sandbox but make the result line harder to forge: a random nonce,
an HMAC, printing last instead of first. (b) A second sandboxed process that imports the patched code and runs
the checks. (c) A stronger sandbox (gVisor, Firecracker).

**Why.** Any process that has imported patched code is controlled by it: it can read a nonce from memory,
monkeypatch the printer, or exit after forging. (a) and (b) only move the forgery. (c) improves containment, not
integrity of the verdict. Only a process the patch never runs in can be trusted to compute the verdict.

**Cost.** The checks must speak HTTP (or a probe endpoint), a server has to start for every verification
(seconds), and anything the oracle cannot observe from outside is unprotected.

**Look at.** `oracle/__init__.py` (`run_oracle`, `validate_results`), `launcher.py`;
`tests/integration/test_verifier_adversarial.py`.

## 2. Expected values come from a pinned specification, not from the code under test

**Decision.** `oracle/shopapp.py::SPEC` holds FX rates, the fee schedule, the discount range and the
control registry; fee rate and fraud limit come from the *baseline* config, read before untrusted code runs.

**Alternatives.** (a) Ask the patched module (the old way). (b) Differential testing against the parent commit
run as a second service. (c) Property-only checks with no expected values at all.

**Why.** (a) lets a patch move the goalposts (fee-skimming attack). (b) avoids duplicating business rules but
assumes the parent is correct, which is false whenever the fault predates the last commit. (c) cannot catch a
wrong number that is still internally consistent.

**Cost.** Business rules are duplicated and can drift; a unit test compares SPEC with the reviewed source so
drift is loud. Changing a rule is now a platform change too.

**Look at.** `test_oracle_spec_matches_the_reviewed_pricing_source`, `[fee-skimming]`.

## 3. The visible test suite is treated as forgeable evidence

**Decision.** Keep running the repository's tests (they catch honest mistakes and give feedback), harden the
report parsing, but never let them be *sufficient* for a pass. Documented as a residual risk.

**Alternatives.** (a) Trust JUnit + exit code (the old position). (b) Run each test in its own process with a
trusted reporter. (c) Drop the visible suite.

**Why.** Code under test runs inside pytest; it can rewrite the report and exit 0 (A6 succeeds). (b) does not
help: the test process still imports patched code. (c) throws away the cheapest, most specific signal.

**Cost.** Every fault class needs oracle coverage, or a forged suite is all that stands between a patch and
`passed`.

**Look at.** `test_forged_junit_report_fools_the_suite_but_not_the_oracle`, `docs/SANDBOX_DESIGN.md` §5.

## 4. Read-only workspaces and a fresh export for every step

**Decision.** Each sandbox step gets its own `git archive` export, mounted read-only except four scratch
directories.

**Alternatives.** One working directory reused across steps (cheaper); copy-on-write overlays.

**Why.** Reuse let a patch rewrite itself during the visible run so later steps judged different code than the
reviewer approves (tree-rewrite attack). Read-only + fresh makes "the code judged is the diff approved" true by
construction. Overlays would work but add a kernel feature to depend on.

**Cost.** More exports per verification (cheap: `git archive`), and the target app must not write into its own
tree (it writes to `SHOPAPP_STATE_DIR`).

**Look at.** `sandbox.py::_mount_script`, `test_workspace_is_read_only_except_scratch_dirs`.

## 5. Security controls are named by ticket, from trusted history

**Decision.** If the base commit's history mentions `SEC-88`, the oracle requires that control
(`security_controls_preserved`); each control has a behavioural probe.

**Alternatives.** (a) Static detection of guard code (`if ...: raise`). (b) Never revert, always forward-fix.
(c) Ask the LLM whether a revert is safe.

**Why.** A *removed* control leaves nothing to analyse statically. History is written by the repository's
developers, not by the patch author, so it is a trusted input. (b) and (c) push safety onto the least reliable
component.

**Cost.** Controls must be registered with a probe; an unregistered control is unprotected. The probe endpoint is
distinguishable from production traffic (documented).

**Look at.** `test_security_controls.py`.

## 6. Forward fixes come from a small, explainable repair search

**Decision.** One-line mutations of lines the faulty commit added (constant ±1, case swap, guarded divisor,
total lookup, config value restore), filtered by the synthesized test, then fully verified.

**Alternatives.** (a) LLM-generated patches. (b) Partial reverts (hunk by hunk). (c) Large search (GenProg-style).

**Why.** The candidates are small enough for a reviewer to read and the search is deterministic, so results are
reproducible without an API key. (b) fails on SEC-88, where the bug and the control share a line. (c) costs
minutes of sandbox time per candidate and produces patches nobody wants to review. (a) remains the natural
generator for harder faults and plugs into the same verifier.

**Cost.** It only finds fixes inside its operator set; anything else falls back to the revert (when safe) or
to a human.

**Look at.** `services/remediation/forward_fix.py`, `test_forward_fix.py`.

## 7. Regression tests are synthesized from the route, not from the request

**Decision.** Replay the failing route with schema-derived inputs; keep the test only if it fails on the faulty
commit and passes on its parent.

**Alternatives.** Record request bodies in telemetry and replay exactly.

**Why.** Recording bodies puts customer data (card amounts, ids) into the observability store; the schema
sweep reproduced the payments faults without it. The keep-only-if rule stops a non-reproducing or flaky test
from becoming a false signal.

**Cost.** Faults that need specific upstream responses (orders) or concurrency patterns the sweep does not hit
are not reproduced; the report says so per incident.

**Look at.** `services/remediation/synthesis.py`, `test_regression_synthesis.py`.

## 8. Login throttling instead of account lockout

**Decision.** Progressive delay per address (cap 15 min) and per username (cap 60 s), state in PostgreSQL,
checked before hashing; unknown-user failures are not audited under the global lock.

**Alternatives.** (a) Hard lockout (the old way). (b) In-memory limiter. (c) Redis. (d) CAPTCHA.

**Why.** (a) turns any username into a lockout DoS. (b) breaks across API workers and restarts. (c) adds a
service for one table. The low per-username cap is the trade between "slow an attacker" and "never lock a real user
out"; the per-address counter carries the brute-force defence.

**Cost.** A distributed attacker with many addresses is slowed only by the per-username delay; concurrent
attempts can pass the check together (bounded by concurrency). Anonymous failures leave a log line, not an audit
event.

**Look at.** `rcp/throttle.py`, `test_login_throttle.py`.

## 9. Approval uses an outbox, not a two-step side effect

**Decision.** The decision, audit event and a `promote_patch` job commit in one transaction; the job creates the
git branch idempotently (deterministic name + `Patch-Id` trailer).

**Alternatives.** (a) Branch then commit (the old way). (b) Commit then branch inline. (c) Compensating delete
on failure.

**Why.** Git and PostgreSQL cannot share a transaction. (a) leaves orphan branches; (b) leaves approvals with no
branch after a crash; (c) has its own crash window. The outbox reduces the problem to "a job runs at least
once", which the queue already guarantees, plus idempotency.

**Cost.** The branch appears asynchronously (the UI says so); the job must recognise its own earlier work.

**Look at.** `approval.py::promote`, `test_approval_outbox.py`.

## 10. Bounded work per request: keyset pagination, SQL aggregates, watermarks

**Decision.** Keyset cursors (body stays a list, cursor in `X-Next-Cursor`), aggregates in SQL for the
overview, a lower bound on deployments, incremental detection from a watermark.

**Alternatives.** OFFSET pagination; an envelope `{items, next}`; caching the overview; full recomputation of
detection on a schedule.

**Why.** OFFSET costs O(offset) and shifts under inserts. The header keeps existing clients working. Caching
hides cost instead of removing it. Recomputing detection made every run O(history) and duplicated incidents.

**Cost.** Cursors cannot jump to page N. Detection misses a window that arrives after a newer one was processed
(ingestion writes in order, documented). The overview's traffic chart now covers one hour.

**Look at.** `services/api/pagination.py`, `test_bounded_queries.py`, `docs/LOAD_TESTING.md` (and why the
benchmark cannot show these gains).
