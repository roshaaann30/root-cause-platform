"""Untrusted outputs of the sandbox (JUnit reports, exit codes) and the shared sandbox root."""

import os

import pytest

from rcp.config import get_settings
from services.verification.sandbox import SandboxEnvironmentError, WeakSubprocessSandbox
from services.verification.static_checks import analyze
from services.verification.verifier import UntrustedReportError, _parse_junit

OK_XML = (
    b'<testsuites><testsuite><testcase classname="t" name="a"/>'
    b'<testcase classname="t" name="b"><failure>x</failure></testcase></testsuite></testsuites>'
)


def test_junit_report_is_parsed(tmp_path):
    p = tmp_path / "r.xml"
    p.write_bytes(OK_XML)
    r = _parse_junit(p, "unit")
    assert (r.passed, r.failed, r.failing_tests) == (1, 1, ["t::b"])


@pytest.mark.parametrize(
    "payload",
    [
        b'<?xml version="1.0"?><!DOCTYPE lolz [<!ENTITY lol "lol">]><testsuites/>',
        b"<testsuites>" + b" " * (6 * 1024 * 1024) + b"</testsuites>",
    ],
)
def test_hostile_junit_reports_are_rejected(tmp_path, payload):
    p = tmp_path / "r.xml"
    p.write_bytes(payload)
    with pytest.raises(UntrustedReportError):
        _parse_junit(p, "unit")


def test_symlinked_report_is_ignored(tmp_path):
    target = tmp_path / "elsewhere.xml"
    target.write_bytes(OK_XML)
    (tmp_path / "r.xml").symlink_to(target)
    assert _parse_junit(tmp_path / "r.xml", "unit").total == 0


@pytest.mark.parametrize(
    "snippet,rule",
    [
        ("import atexit\natexit.register(lambda: None)\n", "result-tampering"),
        ("import os\nos._exit(0)\n", "result-tampering"),
        ("open('.reports/unit.xml', 'w')\n", "test-runner-detection"),
    ],
)
def test_report_tampering_is_blocked(tmp_path, snippet, rule):
    (tmp_path / "app.py").write_text(snippet)
    diff = f"--- a/app.py\n+++ b/app.py\n@@ -0,0 +1,{snippet.count(chr(10))} @@\n" + "".join(
        "+" + ln + "\n" for ln in snippet.splitlines()
    )
    assert rule in {f.rule for f in analyze(tmp_path, diff) if f.severity == "block"}


def test_sandbox_root_owned_by_someone_else_is_refused(tmp_path):
    if os.geteuid() != 0:
        pytest.skip("needs root to create a directory owned by another uid")
    root = tmp_path / "shared-root"
    root.mkdir()
    os.chown(root, 12345, 12345)
    s = get_settings().model_copy(update={"sandbox_root": root})
    with pytest.raises(SandboxEnvironmentError, match="owned by uid 12345"):
        WeakSubprocessSandbox(s).workspace()


def test_symlinked_sandbox_root_is_refused(tmp_path):
    (tmp_path / "real").mkdir()
    (tmp_path / "link").symlink_to(tmp_path / "real")
    s = get_settings().model_copy(update={"sandbox_root": tmp_path / "link"})
    with pytest.raises(SandboxEnvironmentError, match="not a real directory"):
        WeakSubprocessSandbox(s).workspace()


def test_group_writable_root_is_tightened(tmp_path):
    root = tmp_path / "r"
    root.mkdir()
    root.chmod(0o777)
    s = get_settings().model_copy(update={"sandbox_root": root})
    WeakSubprocessSandbox(s).workspace()
    assert root.stat().st_mode & 0o777 == 0o711


# --- trusted oracle: result validation, trusted file reads, socket handling -------------------------

from services.verification import oracle  # noqa: E402
from services.verification.verifier import policy_violations  # noqa: E402

EXPECTED = {"a", "b"}


@pytest.mark.parametrize(
    "results,failed",
    [
        ({"a": {"status": "passed"}, "b": {"status": "passed"}}, []),
        ({}, ["a", "b"]),  # empty result set used to count as "nothing failed"
        ([], ["a", "b"]),  # wrong shape used to crash verify()
        ({"a": {"status": "passed"}}, ["b"]),  # missing check
        (
            {"a": {"status": "passed"}, "b": {"status": "passed"}, "c": {"status": "passed"}},
            ["<unexpected:c>"],
        ),
        ({"a": {"status": "passed"}, "b": "passed"}, ["b"]),  # malformed entry
        ({"a": {"status": "PASSED"}, "b": {"status": "passed"}}, ["a"]),
    ],
)
def test_result_set_must_match_exactly(results, failed):
    assert oracle.validate_results(EXPECTED, results) == failed


def test_no_expected_checks_never_passes():
    assert oracle.validate_results(set(), {}) == ["<no checks>"]


def test_trusted_file_read_refuses_symlinks(tmp_path):
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "services.json").symlink_to("/etc/hostname")
    with pytest.raises(oracle.OracleError):
        oracle.read_trusted_file(tmp_path, "config/services.json")
    (tmp_path / "config" / "services.json").unlink()
    (tmp_path / "config").rmdir()
    (tmp_path / "config").symlink_to("/etc")  # symlinked *directory* component
    with pytest.raises(oracle.OracleError):
        oracle.read_trusted_file(tmp_path, "config/hostname")


def test_trusted_file_read_is_size_capped(tmp_path):
    (tmp_path / "big.json").write_bytes(b" " * (oracle.MAX_TRUSTED_FILE_BYTES + 1))
    with pytest.raises(oracle.OracleError):
        oracle.read_trusted_file(tmp_path, "big.json")


def test_planted_socket_symlink_is_refused(tmp_path):
    """The sandbox could replace its socket with a symlink to a host socket (docker, postgres)."""
    (tmp_path / ".ipc").mkdir()
    (tmp_path / ".ipc" / "oracle.sock").symlink_to("/var/run/docker.sock")
    with pytest.raises(oracle.OracleError):
        oracle._socket_fd(tmp_path)


def test_planted_regular_file_is_refused(tmp_path):
    (tmp_path / ".ipc").mkdir()
    (tmp_path / ".ipc" / "oracle.sock").write_text("x")
    with pytest.raises(oracle.OracleError):
        oracle._socket_fd(tmp_path)


def test_patch_may_not_create_symlinks():
    diff = (
        "diff --git a/config/x.json b/config/x.json\nnew file mode 120000\n--- /dev/null\n"
        "+++ b/config/x.json\n@@ -0,0 +1 @@\n+/etc/passwd\n\\ No newline at end of file\n"
    )
    assert "patch may not create symlinks" in policy_violations(diff)


def test_oracle_spec_matches_the_reviewed_pricing_source():
    """SPEC is pinned on purpose (the oracle must not ask the code under test). This guards against the
    copy drifting from the reviewed, known-good source of the target application."""
    import importlib.util
    import sys

    from rcp.config import REPO_ROOT
    from services.verification.oracle.shopapp import SPEC

    path = REPO_ROOT / "microservices/shopapp/payments/pricing.py"
    spec = importlib.util.spec_from_file_location("_reviewed_pricing", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod  # dataclasses resolve annotations through sys.modules
    try:
        spec.loader.exec_module(mod)
    finally:
        del sys.modules[spec.name]
    assert SPEC.FX_RATES == mod.FX_RATES
    for amount, bps in [(10_000, 290), (1, 5_000), (12_345, 999), (7, 0)]:
        assert SPEC.fee(amount, bps) == mod.processing_fee(amount, bps)


def test_docker_backend_mounts_the_tree_read_only_and_keeps_its_env(tmp_path):
    """Regression: a misplaced '# nosec' comment once swallowed the HOME / SHOPAPP_TELEMETRY arguments."""
    from services.verification.sandbox import DockerSandbox

    argv = DockerSandbox(get_settings()).docker_argv(tmp_path, ["python3", "-V"])
    assert "HOME=/work/.tmp" in argv and "SHOPAPP_TELEMETRY=0" in argv
    assert f"{tmp_path}:/work:ro" in argv
    assert f"{tmp_path / '.reports'}:/work/.reports:rw" in argv
    assert argv[-2:] == ["python3", "-V"]
