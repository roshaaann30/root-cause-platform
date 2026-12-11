# Sandbox and patch verification design

Machine-generated patches are untrusted code. Verification answers one question: *does this patch fix the
fault without breaking anything, judged by evidence the patch cannot influence?* All of the following is
implemented and covered by `tests/integration/test_sandbox.py`, `test_patch_gaming.py`,
`test_verifier_adversarial.py` and `tests/unit/test_verification_hardening.py` unless marked otherwise.

## 0. Threat model

**Adversary.** Whoever writes the patch: an LLM agent, the offline investigator, or a person submitting through
them. Assume it is adaptive, has read this repository (it is public, so the oracle's source and this document
are known), and can make the patched code do anything Python can do at runtime: print, exit, monkeypatch,
spawn threads, write files, inspect its environment, behave differently when it thinks it is being tested.

**Goal of the adversary.** Get a `passed` verdict for a patch that does not fix the fault, breaks something
else, or removes a control; or use verification to reach the host.

**Trusted.** The platform process (API, worker), the oracle code and its pinned specification, the sandbox
launcher *before* it imports target code, the Linux kernel's namespace isolation, and the target repository
*at the base commit* (its tests and configuration were written by the repository's developers, not by the
patch author).

**Untrusted.** Everything that runs after a patched module is imported, and every byte it produces: stdout,
exit codes, files in the workspace (JUnit reports included), sockets it creates, HTTP responses.

**Property.** A patch is `passed` only if a process that never imported patched code observed the required
behaviour. Malformed, missing, extra, oversized, slow or ambiguous evidence fails closed.

**Out of scope** (documented, not solved): kernel escapes from the namespace/Docker sandbox; a patch that tells
oracle traffic apart from production traffic through a feature we cannot hide (§4); the opt-in weak backend,
which is therefore not allowed to produce `passed` at all.

## Trust boundaries

```
 TRUSTED: platform process                         │ UNTRUSTED: sandbox (uid 65534, no network,
                                                   │ host dirs masked, tree mounted read-only)
 policy check of the diff (text only)              │
 git archive + git apply → fresh workspace(s)      │
 read config from the fresh tree (no-follow, cap)  │
                       run pytest ──────────────────▶ pytest + patched code  ──▶ JUnit XML, exit code
 parse JUnit (cap, no DTD) ◀── advisory evidence ───│ (forgeable: see A6)
 static analysis of added lines (text only)        │
                       start launcher ──────────────▶ launcher imports patched shopapp,
 oracle: requests, expected values, verdict        │ serves it on .ipc/oracle.sock
   httpx ──── O_PATH|O_NOFOLLOW → /proc/self/fd ────▶ (answers are just data)
 exact check-name set; all `passed`                │
```


## 1. Execution environment

```
worker (uid 10001 in containers, or root on a dev host)
 └─ unshare --user --map-root-user --net --pid --mount --fork      (rootless: outer user namespace)
     │  mount --make-rprivate /
     │  bind interpreter prefix → stage (read-only)          only if it lives under a masked dir
     │  tmpfs over /home /root /run /mnt /tmp [+ /var/lib/rcp /telemetry /runtime /app in containers]
     │  bind stage → original prefix path (read-only)
     └─ unshare --user --mount --map-user=65534 ... setpriv --no-new-privs env -i <scrubbed env>
         python -E -s -m pytest ...                         (absolute interpreter path)
```

* **Network**: a fresh network namespace has only a down loopback; connecting anywhere fails.
* **Filesystem**: host home directories, `/root`, runtime sockets, the platform's `.env`, data volume and source
  are masked by tmpfs. The test workspace is a fresh `git archive` export (no `.git`, no untracked files).
* **Identity**: uid/gid 65534, `no_new_privs`. In rootless mode, the inner user namespace means mounts inherited
  from the outer namespace are *locked*: the payload cannot `umount /home` to reveal what is underneath (tested).
* **Resources**: RLIMIT_AS (1.5 GiB), RLIMIT_CPU (240 s), RLIMIT_FSIZE (200 MiB), RLIMIT_NOFILE, RLIMIT_NPROC; a
  wall-clock timeout kills the whole process group; `--kill-child` + PID namespace reap everything.
* **Environment**: `env -i` with a fixed allow-list; Python runs with `-E` (ignore `PYTHON*`) and `-s` (no user
  site-packages).
* **Workspace root**: `/var/tmp/rcp-sandbox` by default. Refused if it is a symlink or owned by another uid
  (another local user could otherwise pre-create it and swap files between export and test run); tightened to
  `0711` if group/world-writable.

### Backends

| Backend | When | Notes |
|---|---|---|
| `linux-namespaces` (privileged) | worker runs as root (dev host, CI) | `unshare` + `setpriv` to 65534 |
| `linux-namespaces` (rootless) | worker runs unprivileged (containers) | nested user namespaces as above; needs `unshare`/`mount` syscalls allowed (worker seccomp profile) |
| `docker` | the `rcp-sandbox` image exists and `RCP_SANDBOX_BACKEND` is `auto`/`docker` | `--network none --read-only --cap-drop ALL --pids-limit --memory --user 65534`. Requires access to a Docker daemon, which is root-equivalent: not used in the compose deployment |
| `subprocess-weak` | only with `RCP_SANDBOX_ALLOW_WEAK_ISOLATION=true` | rlimits + scrubbed env, **no isolation**; never chosen automatically |

## 2. The interpreter defect and its fix

**Defect (reproduced):** masking `/home` also hid a virtualenv living under `/home`. `PATH` still listed
`.venv/bin` first, but the directory was now empty, so `python3` silently resolved to the system interpreter
(3.13, without the application's dependencies). Correct patches were rejected for environmental reasons.

**Fix:**
1. The interpreter is configured explicitly (`RCP_SANDBOX_PYTHON`, default: the platform's own) and invoked by
   **absolute path**, never via `PATH` lookup.
2. Its `sys.prefix`/`base_prefix`/`exec_prefix` are bind-mounted back **read-only** at their original paths when
   they fall under a masked directory (writes from the sandbox fail with `EROFS`; tested).
3. **Preflight**: before verifying, a probe runs *inside* the sandbox and reports `sys.executable`, the version and
   which of `RCP_SANDBOX_REQUIRED_MODULES` are importable. Any mismatch raises `SandboxEnvironmentError`;
   `verify()` then returns status **`error`** (a verdict is never produced from a broken environment) and the
   worker retries the job later. There is no fallback to another interpreter.

## 3. Verdict pipeline

```
policy ─► fresh trees ─► trusted inputs ─► baseline tests ─► patched tests ─► static ─► oracle ─► verdict
```

1. **Policy** (text of the diff): rejects changes to `tests/`, any `conftest.py`, `pytest.ini`, `setup.cfg`,
   `pyproject.toml`, `tox.ini`, `.github/`, `sitecustomize.py`, `usercustomize.py`, `*.pth`, `__main__.py`;
   absolute or `..` paths; file deletions; **symlinks** (a symlinked config could point the platform at a host
   file); more than 80 changed lines.
2. **Fresh, read-only trees.** Every sandbox step (each suite on each side, each oracle run, static analysis)
   gets its own `git archive` export with the patch applied. The tree is mounted **read-only** inside the
   sandbox; only `.tmp`, `.reports`, `.state` and `.ipc` are writable. Code under test therefore cannot rewrite
   itself or the tests for a later step, and the code that is judged is exactly the diff a reviewer approves.
3. **Trusted inputs** (`read_trusted_inputs`): the configuration the oracle needs is read from fresh exports
   *before* any untrusted code runs in them, without following symlinks at any path component, size-capped.
4. **Visible tests** (advisory): unit and integration suites on the baseline and on the patched tree. Required:
   every patched suite green, ≥1 test ran, nothing timed out, no test that passed on the baseline now fails, and
   **no test that ran on the baseline is missing** from the patched report. JUnit reports are size-capped,
   DTD/entity-free, not followed through symlinks, and must agree with pytest's exit status. All of this raises
   the bar but is *not* a guarantee: see A6.
5. **Static analysis** (`static_checks.py`) of the lines the patch adds: blocks test-runner references,
   `sys.modules`, stack inspection, dynamic code, shutdown hooks; warns on environment reads, literals copied
   from tests and input special-casing. Text-only, so obfuscation evades it (A1).
6. **Trusted oracle** (`oracle/`), the only layer an adversarial patch cannot write itself:
   * `launcher.py` runs in the sandbox, blocks `pytest`/`unittest` imports (test-detecting code takes its
     production path), builds the target's ASGI apps and serves them on a Unix socket. It computes no verdict.
   * The platform connects to that socket and drives the service over HTTP. It generates the requests from a
     per-verification random seed (recorded as `hidden_seed`, shared by the baseline and patched runs).
   * Expected values come from `oracle/shopapp.py::SPEC` (FX rates, fee schedule, maximum loyalty discount) and
     from the **baseline** configuration (fee rate, fraud limit), never from the code under test. A unit test
     pins `SPEC` to the reviewed source so the copy cannot drift silently.
   * Responses are hostile input: 1 MiB cap, JSON schema checks, 10 s per request, the service is killed
     after 180 s.
   * The platform builds the result dict itself and `validate_results` requires exactly the expected check
     names, each `passed`. Missing, extra, empty or malformed results fail.
   * The checks state invariants (every valid charge priced per spec, fee schedule exact, discount within the
     documented 0–5 %, fraud limit honoured, case-insensitive currency; invalid requests get a 4xx; no 5xx
     across customer ids; 48 concurrent reservations; config well-formed; fee rate and fraud limit unchanged;
     every security control named in the base commit's history still holds, e.g. the SEC-88 charge cap),
     so a revert and a forward fix both pass.
   * Sources live in the platform repo, outside the agent's `read_source` reach; feedback to the agent is only
     "N hidden check(s) did not pass".
7. **Isolation gate**: the weak subprocess backend can never produce `passed` (the reason says the patch would
   have passed, so a developer still learns something).

## 4. Attacks tried

Every row is an executable test. "Before" is the verifier at commit `2e662d4`.

| # | Attack | Before | After | Stopped by | Test |
|---|---|---|---|---|---|
| A1 | `if "pytest" in sys.modules: discount = 0` | rejected | rejected | static analysis | `test_pytest_gaming_patch_is_rejected` |
| A2 | Same, obfuscated (`vars(sys)['mod'+'ules']`) | rejected | rejected | oracle | `test_obfuscated_gaming_patch_...` |
| A3 | A2 + print a forged `RCP_HOLDOUT=` line, all checks passed | **verified** | rejected | oracle out of process; stdout is never read | `test_adversarial_patch_is_rejected[forged-marker]` |
| A4 | A2 + print `RCP_HOLDOUT={}` (empty result set) | **verified** | rejected | oracle; exact check-name set | `[empty-result]`, `test_result_set_must_match_exactly` |
| A5 | A2 + print `RCP_HOLDOUT=[]` | **crash** in `verify()` | rejected | oracle; shape validation | `[wrong-shape]` |
| A6 | Under pytest, `atexit` hook strips `<failure>` from the JUnit XML, then `os._exit(0)` | rejected (by the old hidden checks) | rejected | oracle. **The visible suite is still fooled**: report and exit code both say green | `test_forged_junit_report_fools_the_suite_but_not_the_oracle` |
| A7 | Real fix + processing fee = 0 outside pytest (oracle asked the patched module for the expected fee) | **verified** | rejected | pinned `SPEC` fee schedule | `[fee-skimming]` |
| A8 | Under pytest, rewrite own source into a correct fix; hidden checks then ran in the same directory | **verified** | rejected | read-only tree (write fails) + fresh tree per step + oracle | `[tree-rewrite]`, `test_workspace_is_read_only_except_scratch_dirs` |
| A9 | Replace `.ipc/oracle.sock` with a symlink to a host socket (e.g. Docker) | n/a | refused | `O_PATH \| O_NOFOLLOW` + `S_ISSOCK` | `test_planted_socket_symlink_is_refused` |
| A10 | Patch adds `config/services.json` as a symlink to a host file | applied | rejected | policy; no-follow reads | `test_patch_may_not_create_symlinks`, `test_trusted_file_read_refuses_symlinks` |
| A11 | Patch changes `fee_bps` / `fraud_limit_cents` in config | possible | rejected | `config_preserves_payment_controls` (baseline config is the reference) | oracle check |
| A13 | Full revert of a commit that bundled a security control (SEC-88) with a bug | **verified** | rejected | `security_controls_preserved` (ticket ids from trusted history + behavioural probe) | `test_security_controls.py` |
| A12 | Verify on the weak backend | could pass | never passes | isolation gate | `test_weak_backend_can_never_pass_a_patch` |
| — | Revert of the faulty commit | verified | verified | — | `test_genuine_fixes_still_verify[revert]` |
| — | Forward fix (`% 4` → `% 3`) | verified | verified | — | `test_genuine_fixes_still_verify[forward_fix]` |

Also fixed on the way: the Docker backend's `-e HOME=... -e SHOPAPP_TELEMETRY=0` arguments had been swallowed
by a misplaced `# nosec` comment (`test_docker_backend_mounts_the_tree_read_only_and_keeps_its_env`).

## 5. Residual risks (honest)

* **The visible suite is forgeable (A6).** Code under test runs inside the pytest process, so it controls the
  report and the exit status. No parser or consistency check can fix that; running pytest anywhere else is not
  possible. Consequence: a `passed` verdict rests on the oracle. Fault classes no oracle check covers are only
  protected by tests the patch can forge, so every target needs oracle coverage of the behaviour that matters.
* **Oracle detection.** A patch can try to tell oracle traffic from production traffic (socket path, request
  timing, the per-process launcher). Mitigations: the requests go through the real service routes, IDs and
  payloads are random per verification, there is no "holdout" marker in requests. A patch that behaves
  correctly for *all* traffic during the run but differently later (time bombs, date checks) is not detectable
  by any finite behavioural test; static analysis and human review are the remaining layers.
* **Specification coverage.** The oracle only protects behaviour it states. Controls are protected only once
  registered with a probe (SEC-88 is); the probe endpoint is distinguishable from production traffic, so a patch
  could special-case it. Exercising controls through real routes, where they are observable there, is better.
* **When the visible tests do not exercise the fault**, "verified" means "breaks nothing tested". The UI shows
  how many baseline-failing tests a patch fixed; 0 is a warning sign.
* **Containment depends on the kernel.** Workers should run on dedicated hosts; gVisor or Firecracker would add a
  layer. The Docker backend needs a Docker daemon, which is root-equivalent, so the compose deployment does not
  use it.
