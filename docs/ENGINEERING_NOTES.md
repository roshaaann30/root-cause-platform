# Engineering notes

One page on how the code got to where it is. Details live in the commits (each fix is preceded by a commit
that adds a failing test reproducing it) and in the design docs linked below.

## Pass 1: hardening (2026-12-09/10, from `45feffe`)

An audit found 20 defects, three of them reproduced as failing tests. The ones that mattered most:

| Was | Now |
|---|---|
| Unpinned dependencies; scikit-learn pickles committed to git broke on the next minor version | `uv.lock` + hashed exports; models are build outputs with checksums and version metadata, `torch.load(weights_only=True)` |
| Sandbox silently ran the wrong interpreter (venv hidden by the `/home` mask) | Explicit interpreter, prefix re-mounted read-only, preflight probe; `error` instead of a verdict on mismatch |
| No authentication; reviewer name supplied by the caller; approvals editable | Accounts, scrypt, hashed opaque tokens, RBAC, reviewer from the session, row-locked approvals, hash-chained append-only audit log |
| Investigations ran in an in-process thread pool and were lost on a crash | Durable PostgreSQL job queue (SKIP LOCKED, leases, fencing, idempotency) and separate worker processes |
| Tests only on SQLite | PostgreSQL test harness on the real migrations; SQLite only for quick local runs |
| API container root with `CAP_SYS_ADMIN` | Non-root images, worker-only seccomp profile, internal network |
| A pytest-detecting patch verified | Static analysis + hidden behavioural checks (later found to be forgeable; see pass 2) |
| GraphSAGE default although the MLP matched it | Controlled 5-seed comparison; MLP default |

## Pass 2: soundness and scale (2026-12-11, from `2e662d4`)

| Area | Defect (reproduced first) | Fix | Design doc |
|---|---|---|---|
| Verification | The hidden checks ran in the patched process and their printed verdict was trusted: a patch could print `RCP_HOLDOUT={}`; the oracle took expected values from the patched module; steps reused one tree | Trusted out-of-process oracle over a Unix socket, pinned spec, exact check-name set, read-only fresh trees, symlink-proof socket and file reads | [SANDBOX_DESIGN](SANDBOX_DESIGN.md) |
| Verification | A full revert of SEC-88 removed the charge cap and verified | Security-control oracle keyed by ticket ids in trusted history | [SANDBOX_DESIGN](SANDBOX_DESIGN.md) |
| Remediation | Revert was the only remediation | Regression-test synthesis + forward-fix search, both through the same verifier | [results](results.md) |
| Auth | Any unauthenticated failure ran scrypt and took the global audit lock; 10 failures locked any account | Per-address/per-username progressive delay in PostgreSQL, checked before hashing | [INTERVIEW_GUIDE](INTERVIEW_GUIDE.md) §8 |
| API | SSE generator blocked the event loop; list endpoints, overview and deployments read all history; detection reprocessed everything and duplicated incidents | `to_thread`, keyset pagination, SQL aggregates, bounded windows, watermark | [LOAD_TESTING](LOAD_TESTING.md) |
| Approval | Branch created before the approval committed | Outbox job, idempotent promotion | [INTERVIEW_GUIDE](INTERVIEW_GUIDE.md) §9 |
| Code shape | Status codes from exception text; 1,000-line `api/main.py` | Typed `DomainError` hierarchy; domain routers | |
| Deployability | Compose stack never exercised end to end | `compose-smoke` CI job (script tested against the same services run directly) | [DEPLOYMENT](DEPLOYMENT.md) |
| Scope | GNNs in the serving path; unused DVC; MLflow mirrored to JSONL anyway | GNNs in `ml/experiments/`; DVC and MLflow removed | |

## Behaviour changes that affect users

* Every API route requires authentication; create the first admin with `rcp users create`.
* Failed logins are throttled (HTTP 429 + `Retry-After`); there is no account lockout any more.
* List endpoints return at most 50 rows by default; follow `X-Next-Cursor` for more.
* Approving a patch returns immediately; the staging branch appears when the `promote_patch` job has run.
* The weak subprocess sandbox can never pass a patch.
* `/api/overview` traffic covers the last hour; GraphSAGE figures are no longer reported there.

## Open items (not done, and why)

* **Forward-fix search does not generalize** beyond its five operators (held-out mutants: 1/20, 0/19 outside the
  operator set; [HELDOUT_FAULTS](HELDOUT_FAULTS.md)). Next step: an LLM or a larger search as the candidate
  generator, behind the same verifier.
* **Deploys that crash at startup** abort the live harness instead of opening an incident (5/20 held-out mutants).
* **Compose smoke and container image build** had never run on GitHub (they were skipped behind the failing security
  job); first runs happen after the push. The image installs CUDA torch for a CPU-only service; switching to the
  CPU wheel index needs `download.pytorch.org`, unreachable from the build environment.
* **LLM agent comparison** not run (no API credits); rule-based baseline on the same subset is measured.
* **RCAEval mapping sensitivity** is pre-registered and ready ([SENSITIVITY_PROTOCOL](SENSITIVITY_PROTOCOL.md)), not run.
* **One load-test run per side**: tail-latency differences are within noise.
