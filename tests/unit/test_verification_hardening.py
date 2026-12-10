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
