import subprocess

import pytest

from services.verification.sandbox import NamespaceSandbox, SandboxUnavailable, select_backend
from services.verification.verifier import verify

pytestmark = pytest.mark.skipif(not NamespaceSandbox.available(), reason="needs Linux namespaces (root or userns)")


@pytest.fixture
def backend():
    try:
        return select_backend()
    except SandboxUnavailable as exc:  # pragma: no cover
        pytest.skip(str(exc))


def test_no_network_and_no_host_secrets(backend):
    ws = backend.workspace()
    try:
        code = ("import socket,os\n"
                "s=socket.socket(); s.settimeout(2)\n"
                "try:\n    s.connect(('1.1.1.1',80)); print('NET:open')\nexcept OSError: print('NET:blocked')\n"
                "print('HOME:', os.listdir('/home')); print('UID:', os.getuid())\n"
                "print('ENV:', sorted(k for k in os.environ if 'KEY' in k or k.startswith('RCP_')))\n")
        r = backend.run(ws, ["python3", "-c", code], timeout=30)
    finally:
        backend.release(ws)
    assert "NET:blocked" in r.output
    assert "HOME: []" in r.output  # host home directories (and the platform .env) are hidden
    assert "UID: 65534" in r.output
    assert "ENV: []" in r.output


def test_timeout_kills_runaway_process(backend):
    ws = backend.workspace()
    try:
        r = backend.run(ws, ["python3", "-c", "while True: pass"], timeout=3)
    finally:
        backend.release(ws)
    assert r.timed_out


def test_revert_patch_is_verified_and_bad_patch_rejected(tmp_repo, backend):
    repo, bad = tmp_repo
    revert = subprocess.run(["git", "-C", str(repo), "diff", bad, f"{bad}^", "--", "shopapp/payments/pricing.py"],
                            capture_output=True, text=True).stdout
    ok = verify(repo, bad, revert, backend)
    assert ok.status == "passed", ok.reason
    assert ok.baseline["unit"]["failed"] > 0 and ok.patched["unit"]["failed"] == 0
    assert ok.fixed_tests

    noop = revert.replace("+    subtotal = convert(amount_usd_cents, currency)",
                          "+    subtotal = convert(amount_usd_cents, currency) * 2")
    bad_v = verify(repo, bad, noop, backend)
    assert bad_v.status == "failed"
