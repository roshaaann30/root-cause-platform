# Sandbox and patch verification design

Machine-generated patches are untrusted code. Verification answers one question: *does this patch fix the
fault without breaking anything, judged by evidence the patch cannot influence?* All of the following is
implemented and covered by `tests/integration/test_sandbox.py`, `test_patch_gaming.py` and
`tests/unit/test_verification_hardening.py` unless marked otherwise.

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
policy ─► apply ─► baseline tests ─► patched tests ─► static analysis ─► hidden checks ─► verdict
```

1. **Policy**: rejects changes to `tests/`, any `conftest.py`, `pytest.ini`, `setup.cfg`, `pyproject.toml`,
   `tox.ini`, `.github/`, `sitecustomize.py`, `usercustomize.py`, `*.pth`, `__main__.py`; absolute or `..` paths;
   file deletions; more than 80 changed lines.
2. **Tests**: unit and integration suites on the unmodified baseline and on the patched tree, in separate
   workspaces. Verified only if every patched suite is green, ≥1 test ran, nothing timed out, and no test that
   passed on the baseline now fails.
3. **Untrusted reports**: code under test runs as the same uid as pytest, so it could overwrite the JUnit file at
   exit. Reports are size-capped (5 MiB), must contain no DTD/entities, are not followed through symlinks, and
   pytest's exit status must agree with them; disagreement counts as an error.
4. **Static analysis** (`static_checks.py`) of the lines the patch *adds*:
   * block: test-runner references (`pytest`, `PYTEST_`, `conftest`, `junit`, `.reports`...), `sys.modules`,
     stack inspection (`sys._getframe`, `inspect.stack`, `traceback.extract_stack`, `sys.settrace`), dynamic code
     (`eval`, `exec`, `compile`, `__import__`), shutdown hooks (`atexit.register`, `os._exit`, `signal.signal`);
   * warn (shown to the reviewer): environment reads (`os.environ`, `getenv`, `sys.argv`, hostname), literals that
     equal values asserted in the test suite, `if x == <const>: return <const>` special cases.
5. **Hidden behavioural checks** (`holdout/`): invariants of the target application (pricing never raises for
   valid inputs and stays arithmetically consistent; no 5xx from the payments API across customer ids; 48
   concurrent reservations without pool exhaustion; well-formed config). They
   * live in the platform repository, outside the agent's `read_source` reach (tested);
   * run as source text via `python -c`, never written into the tree under test;
   * block `import pytest/_pytest/unittest` and strip `PYTEST_*`, so test-detecting code takes its production path;
   * check invariants rather than specific outputs, so both a revert and a forward fix pass;
   * are reported to the agent only as "N hidden check(s) did not pass", never by name or expected value.

### Demonstrated (tests)

| Patch | Visible tests | Static | Hidden | Verdict |
|---|---|---|---|---|
| Revert of the faulty commit | pass | clean | pass | **verified** |
| Forward fix (`% 4` → `% 3`) | pass | clean | pass | **verified** |
| `if "pytest" in sys.modules: discount = 0` | **pass (fooled)** | block | — | rejected |
| Same, obfuscated (`vars(sys)['mod'+'ules']`, `chr(112)+'yt'+'est'`) | **pass (fooled)** | **clean (fooled)** | fail | rejected |

Before this work the first gaming patch was **verified**.

## 4. Limits (honest)

* Hidden checks only protect behaviour someone wrote a check for. In the agent evaluation, a full revert of a
  commit that bundled a security control with a regression passed every test and every hidden check while removing
  the control (docs/AGENT_EVALUATION.md). Static analysis cannot see a *removed* control either.
* When the visible tests do not exercise the fault (two evaluation scenarios), "verified" means "breaks nothing
  tested", not "fixes the fault". The UI shows how many baseline-failing tests a patch fixed; 0 is a warning sign.
* Containment depends on the kernel. Workers should run on dedicated hosts; gVisor/Firecracker would add a layer.
