"""The sandbox runs the exact configured interpreter, with no network, no host secrets and no way to
swap the interpreter, and verification fails loudly when its environment is wrong."""

import subprocess
import sys
from pathlib import Path

import pytest

from rcp.config import REPO_ROOT, get_settings
from services.verification.sandbox import (
    NamespaceSandbox,
    SandboxEnvironmentError,
    SandboxUnavailable,
    describe_interpreter,
    select_backend,
)
from services.verification.verifier import verify

pytestmark = pytest.mark.skipif(
    not NamespaceSandbox.available(), reason="needs Linux namespaces (root or userns)"
)


@pytest.fixture
def backend():
    try:
        return select_backend()
    except SandboxUnavailable as exc:  # pragma: no cover
        pytest.skip(str(exc))


def _run_py(backend, code: str, timeout: int = 30):
    ws = backend.workspace()
    try:
        return backend.run(ws, backend.python_cmd("-c", code), timeout=timeout)
    finally:
        backend.release(ws)


def test_no_network_and_no_host_secrets(backend, tmp_path):
    secret = REPO_ROOT / ".env.sandbox-probe"
    secret.write_text("RCP_ANTHROPIC_API_KEY=should-not-leak\n")
    try:
        code = (
            "import socket, os, pathlib\n"
            "s = socket.socket(); s.settimeout(2)\n"
            "try:\n    s.connect(('1.1.1.1', 80)); print('NET:open')\nexcept OSError: print('NET:blocked')\n"
            f"print('SECRET:', pathlib.Path({str(secret)!r}).exists())\n"
            f"print('REPO:', pathlib.Path({str(REPO_ROOT / 'rcp')!r}).exists())\n"
            "print('UID:', os.getuid())\n"
            "print('ENV:', sorted(k for k in os.environ if 'KEY' in k or k.startswith('RCP_')))\n"
            "print('ROOT_HOME:', os.listdir('/root'))\n"
        )
        r = _run_py(backend, code)
    finally:
        secret.unlink()
    assert "NET:blocked" in r.output, r.output
    assert "SECRET: False" in r.output  # the platform repo and its .env are not visible
    assert "REPO: False" in r.output or not str(REPO_ROOT).startswith(
        ("/home", "/root", "/tmp", "/mnt", "/run")
    )
    assert "UID: 65534" in r.output
    assert "ENV: []" in r.output
    assert "ROOT_HOME: []" in r.output


def test_interpreter_is_exactly_the_configured_one(backend):
    expected = describe_interpreter(get_settings().sandbox_python or sys.executable)
    probe = backend.preflight()
    assert probe["executable"] == expected.path
    assert probe["version"] == expected.version
    assert probe["missing"] == []
    r = _run_py(backend, "import pytest, fastapi; print('IMPORTS_OK')")
    assert "IMPORTS_OK" in r.output, r.output


def test_interpreter_prefix_is_read_only(backend):
    prefix = describe_interpreter(get_settings().sandbox_python or sys.executable).prefixes[0]
    r = _run_py(
        backend,
        f"import pathlib\ntry:\n    pathlib.Path({prefix!r}, 'pwn').write_text('x'); print('WRITE:ok')\n"
        "except OSError as e: print('WRITE:denied', e.errno)\n",
    )
    assert "WRITE:denied" in r.output, r.output


def test_environment_injection_is_ignored(backend):
    """PYTHONPATH / PYTHONSTARTUP from the caller cannot reach the sandboxed interpreter."""
    r = _run_py(
        backend,
        "import os, sys; print('PP:', os.environ.get('PYTHONPATH')); "
        "print('FLAGS:', sys.flags.ignore_environment, sys.flags.no_user_site)",
    )
    assert "PP: None" in r.output
    assert "FLAGS: 1 1" in r.output


def test_missing_dependency_fails_loudly(monkeypatch):
    s = get_settings().model_copy(
        update={"sandbox_required_modules": ["pytest", "definitely_not_installed_rcp"]}
    )
    backend = NamespaceSandbox(s)
    with pytest.raises(SandboxEnvironmentError, match="definitely_not_installed_rcp"):
        backend.preflight()


def test_missing_interpreter_fails_loudly():
    s = get_settings().model_copy(update={"sandbox_python": Path("/nonexistent/bin/python3")})
    with pytest.raises(SandboxEnvironmentError, match="does not exist"):
        NamespaceSandbox(s)


def test_verify_reports_error_instead_of_verdict_when_environment_is_wrong(tmp_repo):
    repo, bad = tmp_repo
    s = get_settings().model_copy(update={"sandbox_required_modules": ["definitely_not_installed_rcp"]})
    v = verify(
        repo,
        bad,
        "diff --git a/shopapp/x.py b/shopapp/x.py\n--- a/shopapp/x.py\n+++ b/shopapp/x.py\n"
        "@@ -1 +1 @@\n-a\n+b\n",
        NamespaceSandbox(s),
    )
    assert v.status == "error" and "sandbox environment invalid" in v.reason


def test_timeout_kills_runaway_process(backend):
    r = _run_py(backend, "while True: pass", timeout=3)
    assert r.timed_out


def test_revert_patch_is_verified_and_bad_patch_rejected(tmp_repo, backend):
    repo, bad = tmp_repo
    revert = subprocess.run(
        ["git", "-C", str(repo), "diff", bad, f"{bad}^", "--", "shopapp/payments/pricing.py"],
        capture_output=True,
        text=True,
    ).stdout
    ok = verify(repo, bad, revert, backend)
    assert ok.status == "passed", ok.reason
    assert ok.baseline["unit"]["failed"] > 0 and ok.patched["unit"]["failed"] == 0
    assert ok.fixed_tests

    noop = revert.replace(
        "+    subtotal = convert(amount_usd_cents, currency)",
        "+    subtotal = convert(amount_usd_cents, currency) * 2",
    )
    bad_v = verify(repo, bad, noop, backend)
    assert bad_v.status == "failed"


@pytest.mark.skipif(
    not hasattr(__import__("os"), "geteuid") or __import__("os").geteuid() != 0,
    reason="drops to an unprivileged uid; needs to start as root",
)
def test_rootless_mode_as_unprivileged_user(tmp_path):
    """The worker container runs as a non-root user: the sandbox must keep every guarantee there."""
    import json
    import os
    import pwd

    uid = pwd.getpwnam("nobody").pw_uid if "nobody" in {p.pw_name for p in pwd.getpwall()} else 65534
    if not os.access(sys.executable, os.X_OK) or any(
        not (os.stat(p).st_mode & 0o005) for p in [*Path(sys.prefix).parents][:-1] if p.exists()
    ):
        pytest.skip("interpreter prefix not world-readable; cannot run it as another uid")
    import shutil
    import tempfile

    root = Path(tempfile.mkdtemp(prefix="rcp-rootless-", dir="/var/tmp"))
    os.chown(root, uid, uid)
    env = {
        "PATH": "/usr/bin:/bin",
        "RCP_SANDBOX_ROOT": str(root),
        "RCP_SANDBOX_BACKEND": "namespace",
        "RCP_SANDBOX_PYTHON": sys.executable,
    }
    r = subprocess.run(
        [
            "setpriv",
            f"--reuid={uid}",
            f"--regid={uid}",
            "--clear-groups",
            sys.executable,
            str(Path(__file__).with_name("rootless_probe.py")),
            str(REPO_ROOT),
        ],
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
    )
    shutil.rmtree(root, ignore_errors=True)
    if "user namespaces" in r.stderr or "Operation not permitted" in r.stderr and "unshare" in r.stderr:
        pytest.skip(f"unprivileged user namespaces disabled on this kernel: {r.stderr[-200:]}")
    assert r.returncode == 0, r.stderr[-2000:]
    out = json.loads(r.stdout.strip().splitlines()[-1])
    assert out["euid"] == uid and out["rootless"] is True
    assert out["probe"]["missing"] == []
    assert "SECRET False" in out["output"] or not str(REPO_ROOT).startswith(("/home", "/root", "/tmp"))
    assert "NET blocked" in out["output"]
    assert "UMOUNT 0" not in out["output"]  # masks are locked: the payload cannot reveal /home
    assert "UID 65534" in out["output"]


def test_workspace_is_read_only_except_scratch_dirs(backend):
    """Code under test cannot rewrite itself or the tests for a later step to see."""
    ws = backend.workspace()
    try:
        (ws / "app.py").write_text("x = 1\n")
        code = (
            "import os\n"
            "for p in ('app.py', 'new.py', '.reports/r.xml', '.tmp/t', '.state/s', '.ipc/i'):\n"
            "    try:\n        open(p, 'a').close(); print('W', p)\n"
            "    except OSError: print('RO', p)\n"
        )
        r = backend.run(ws, backend.python_cmd("-c", code), timeout=30)
    finally:
        backend.release(ws)
    assert "RO app.py" in r.output and "RO new.py" in r.output, r.output
    for p in (".reports/r.xml", ".tmp/t", ".state/s", ".ipc/i"):
        assert f"W {p}" in r.output, r.output


def test_weak_backend_can_never_pass_a_patch(tmp_repo):
    from services.verification.sandbox import WeakSubprocessSandbox

    repo, bad = tmp_repo
    revert = subprocess.run(
        ["git", "-C", str(repo), "diff", bad, f"{bad}^", "--", "shopapp/payments/pricing.py"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    v = verify(repo, bad, revert, WeakSubprocessSandbox(get_settings()))
    assert v.status == "failed" and "gives no isolation" in v.reason, v.reason
