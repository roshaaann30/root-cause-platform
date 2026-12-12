# Security

Status legend: **Implemented + tested** (automated test in this repo), **Implemented** (code exists, not
exercised by an automated test here), **Configured, not executed** (CI/infra definition that could not be
run in the build environment), **Not done**.

## 1. Threat model

| Asset | Threat | Primary controls |
|---|---|---|
| Production code (target repo) | Unreviewed or spoofed approval pushes a machine-written change | Authenticated reviewer identity, RBAC, row-locked decisions, staging branch only, audit chain |
| Worker host | Machine-generated patch code escapes the test sandbox | Namespaces, no network, masked host dirs, nobody uid, rlimits, rootless mode, no capabilities |
| Verification verdict | Patch games the tests (detects pytest, forges reports) | Static analysis, hidden behavioural checks, untrusted-report handling |
| Telemetry (may contain PII) | Unauthenticated read | Every API route authenticated; viewer role minimum |
| Credentials | Theft from DB / images / logs | Hashed passwords and tokens, no secrets in images, per-service env, secret scanning |
| Supply chain | Vulnerable or tampered dependency/image | Lockfile with hashes, vulnerability scans, SBOM, signed images |

## 2. Authentication — Implemented + tested

* **Accounts**: `users` table; passwords hashed with scrypt (N=2^15, r=8, p=1, 16-byte salt), compared in
  constant time. Unknown usernames cost the same as wrong passwords. Minimum length 12.
* **No default credentials.** The first admin is created on the command line:
  `printf '%s\n' "$PASSWORD" | rcp users create alice --role admin --password-stdin`.
* **Lockout**: 10 consecutive failures lock an account for 15 minutes (counter persisted, failures audited).
* **Tokens**: 256-bit random opaque tokens (`rcp_...`). Only SHA-256 digests are stored, so a database leak yields
  no usable session. Default lifetime 8 h (`RCP_AUTH_TOKEN_TTL_MINUTES`). Revoked on logout, on any role or
  status change of the user (`PATCH /api/users/{id}`), or with `rcp users revoke-tokens <user>`.
* **Transports**: `Authorization: Bearer` for API clients; for the dashboard an `HttpOnly; Secure;
  SameSite=Strict` cookie so JavaScript never sees the token. Cookie-authenticated `POST/PATCH` requests must
  carry `X-RCP-CSRF: 1`; browsers only send custom headers same-origin or to CORS-approved origins.
* Why opaque tokens rather than JWTs: they are revocable immediately, need no signing-key management, and the
  database lookup is a single indexed query.

## 3. Authorization — Implemented + tested

| Role | Can |
|---|---|
| viewer | read incidents, evidence, investigations, patches, jobs, evaluation |
| reviewer | viewer + start investigations, request re-verification, approve/decline patches |
| admin | reviewer + manage users, read and verify the audit log |

Denied state-changing attempts are written to the audit log (`authz.denied`). Admins cannot demote or deactivate
themselves (prevents lock-out).

## 4. Reviewer identity and approvals — Implemented + tested

* `POST /api/patches/{id}/approve|decline` accept only `{"comment": ...}`; a `reviewer` field is **rejected with
  422**, not ignored, so old clients that relied on the spoofable field fail loudly.
* The reviewer is the authenticated user; `approvals.reviewer_user_id` links the account, `approvals.reviewer`
  keeps the username at decision time.
* The patch row is locked (`SELECT ... FOR UPDATE`): of two concurrent approvals exactly one succeeds (tested
  with two threads on PostgreSQL).
* The staging commit message records `Approved-by: <user> (authenticated)`.

## 5. Audit log — Implemented + tested

* `audit_events` rows: timestamp, actor id + username, action, target, JSON details, `prev_hash`, `hash`, where
  `hash = sha256(prev_hash || canonical_json(event))`. Appends are serialized with a transaction-scoped advisory
  lock and commit atomically with the action they record.
* PostgreSQL triggers reject `UPDATE`, `DELETE` and `TRUNCATE` on `audit_events`. `approvals` rejects updates, and
  deletes except inside an explicit, audited demo purge (`wipe_evidence`, which sets `rcp.allow_purge` for its own
  transaction and logs `evidence.purged`).
* Tamper evidence: `rcp audit verify` / `GET /api/audit/verify` recompute the chain. The test suite disables the
  trigger as a superuser, edits and deletes rows, and checks that verification pinpoints the first bad event.
* Limitation: a database superuser can rewrite the whole chain consistently. Anchoring the head hash externally
  (e.g. periodically to a write-once store) would close that; **Not done**.

Recorded actions: `auth.login`, `auth.login_failed`, `auth.logout`, `user.created`, `user.updated`,
`user.tokens_revoked`, `authz.denied`, `investigation.requested`, `patch.reverify_requested`, `patch.approved`,
`patch.declined` (with the diff's SHA-256), `evidence.purged`.

## 6. Patch sandbox and verification

See [SANDBOX_DESIGN.md](SANDBOX_DESIGN.md). Summary: namespaces with no network, masked host directories,
uid 65534, rlimits, rootless mode for non-root workers, interpreter validated inside the sandbox — all
**Implemented + tested**. Anti-gaming layers (static analysis, hidden behavioural checks, untrusted JUnit
handling) — **Implemented + tested**, including a patch that detects pytest and an obfuscated variant that
evades static analysis.

## 7. Model artifacts — Implemented + tested

Pickles are code. Every artifact has a sidecar with its SHA-256; nothing is unpickled before the checksum and
the scikit-learn minor version match. Torch models load with `weights_only=True`. See
[DEPLOYMENT.md](DEPLOYMENT.md#model-artifacts).

## 8. Containers

| Control | Status |
|---|---|
| API runs as uid 10001, `cap_drop: ALL`, `no-new-privileges`, read-only rootfs, default seccomp and AppArmor | Implemented (compose); runtime assertions **Configured, not executed** (CI `container` job) |
| Worker: uid 10001, no capabilities, read-only rootfs, seccomp = Docker default + `unshare`/`mount`/new mount API syscalls only (`infrastructure/docker/seccomp-worker.json`, generated by `scripts/make_worker_seccomp.py`); AppArmor unconfined because `docker-default` denies `mount(2)`; Docker's `/proc` masking lifted (`systempaths=unconfined`) because the kernel refuses a new procfs mount in a user namespace while parts of `/proc` are over-mounted | Implemented; the rootless sandbox is **tested** on the host as an unprivileged uid. In-container: first CI runs failed (`uid_map` write blocked by the runner's AppArmor userns restriction, then `mount /proc` EPERM); both fixed, pending a green CI run |
| Internal `backend` network (no egress) for API/worker/DB | Implemented (compose) |
| Explicit per-service environment (no `env_file`); LLM keys only in the worker | Implemented, checked with `docker compose config` |
| No default passwords (compose fails to start without `POSTGRES_PASSWORD`, `GRAFANA_ADMIN_PASSWORD`); Grafana anonymous access off; Prometheus/Grafana bound to localhost | Implemented |
| Base images pinned by digest | **Not done**: the build environment could not reach a registry to resolve digests |

Previously the API container ran as root with `CAP_SYS_ADMIN`, `seccomp:unconfined` and `apparmor:unconfined`.

## 9. Supply chain

| Check | Local result (2026-12-10) | CI |
|---|---|---|
| Lockfile | `uv.lock` (153+ packages, hashes); `requirements/*.txt` exported with `--require-hashes`; `npm ci` from `package-lock.json` | `uv lock --check`, export drift check |
| Python vulnerabilities | `pip-audit`: **0 known vulnerabilities** in 150 platform + 42 shopapp packages (`reports/security/pip-audit-*.json`) | fails on any |
| npm vulnerabilities | `npm audit`: **0** | fails on high+ |
| SAST | Bandit: **0 high**, 4 medium (all reviewed false positives: parameterized SQL with generated placeholders, fixed table identifiers, demo bind address, `/tmp` literal in the mask list), 75 low (`reports/security/bandit.json`); CodeQL in CI | Bandit fails on high; CodeQL |
| Secrets | detect-secrets: no live secrets; findings are hashes, test fixtures and the CI-only Postgres password. One real finding fixed: a default DB URL with a password in `rcp/config.py` | gitleaks over full history |
| Licenses | No GPL/AGPL in the runtime set; LGPL-3.0 (psycopg, used as an imported library), MPL-2.0 (certifi, pathspec, tqdm; unmodified). `cuda-toolkit` (NVIDIA license) arrives only because PyPI's default torch wheel is the CUDA build — see DEPLOYMENT.md | fails on GPL/AGPL |
| Dockerfile lint | not run locally (downloading the hadolint binary was not permitted in the build environment) | hadolint |
| Image scan, SBOM | not run locally (no registry access to pull base images) | Trivy (fails on fixable HIGH/CRITICAL), SPDX SBOM via syft |
| Signing + provenance | — | tags only: GHCR push with BuildKit provenance (`mode=max`) and SBOM attestations, keyless cosign signature by digest, then `cosign verify` against the workflow identity. **Configured, not executed** |

Every third-party GitHub Action is pinned to a commit SHA; the workflow passes `actionlint`.

## 10. Known residual risks

1. A patch can still run arbitrary code during tests *inside* the sandbox; containment, not prevention, is the
   control. A kernel exploit from inside a user namespace would defeat it; running workers on a dedicated host or
   under gVisor would add a layer (**Not done**).
2. Static analysis is evadable (demonstrated by a test); the hidden checks are the independent layer, but they
   only cover behaviour someone wrote checks for. A full revert that passes every check can still remove a needed
   control — the evaluation found exactly this (docs/AGENT_EVALUATION.md, SEC-88 incidents). Human review stays
   mandatory.
3. The audit chain is tamper-evident, not tamper-proof against a database superuser (no external anchoring).
4. No rate limiting on the API beyond login lockout; put the API behind a reverse proxy with rate limits.
5. TLS termination is expected from a reverse proxy; the compose file serves plain HTTP on localhost.

## Reporting a vulnerability

Open a private security advisory on the GitHub repository.
