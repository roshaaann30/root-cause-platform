"""Isolated execution backends for untrusted (machine-generated) patches.

``NamespaceSandbox`` (Linux, needs root or user namespaces):
  * new network namespace with no interfaces except loopback-down -> no network at all
  * new PID + mount namespaces; tmpfs is mounted over /home, /root, /run, /mnt, /tmp so host
    credentials, sockets (docker, postgres) and the platform's .env are invisible
  * runs as uid/gid 65534 (nobody) with no_new_privs
  * rlimits: address space, CPU seconds, file size, open files, processes; wall-clock timeout
  * scrubbed environment (no API keys / RCP_* settings)
  * disposable working directory under /var/tmp/rcp-sandbox, deleted afterwards

``DockerSandbox``: ``--network none``, ``--read-only`` rootfs, ``--cap-drop ALL``, cpu / memory /
pids limits, non-root user. Used when Docker and the sandbox image are available.

There is deliberately no unisolated fallback unless ``RCP_SANDBOX_ALLOW_WEAK_ISOLATION=true``.
"""

from __future__ import annotations

import os
import resource
import shutil
import signal
import subprocess
import sys
import time
import uuid
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path

from rcp.config import Settings, get_settings
from rcp.logging import get_logger

log = get_logger(__name__)
SANDBOX_ROOT = Path("/var/tmp/rcp-sandbox")
NOBODY = 65534
SAFE_ENV = {
    "PATH": "/usr/local/bin:/usr/bin:/bin",
    "LANG": "C.UTF-8",
    "PYTHONDONTWRITEBYTECODE": "1",
    "PYTHONNOUSERSITE": "1",
    "PYTHONHASHSEED": "0",
    "SHOPAPP_TELEMETRY": "0",
}


def _host_env() -> dict[str, str]:
    """SAFE_ENV with the platform's own interpreter first on PATH, so ``python3`` in a host-side sandbox
    resolves to an interpreter that has pytest and the target app's dependencies (not the bare system one)."""
    return {**SAFE_ENV, "PATH": f"{Path(sys.executable).parent}:{SAFE_ENV['PATH']}"}


class SandboxUnavailable(RuntimeError):
    pass


@dataclass
class ExecResult:
    returncode: int
    output: str
    duration_s: float
    timed_out: bool


class SandboxBackend(ABC):
    name: str = "abstract"
    isolation: str = "strong"

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def workspace(self) -> Path:
        SANDBOX_ROOT.mkdir(parents=True, exist_ok=True)
        os.chmod(SANDBOX_ROOT, 0o711)
        path = SANDBOX_ROOT / uuid.uuid4().hex[:12]
        path.mkdir()
        return path

    def release(self, path: Path) -> None:
        shutil.rmtree(path, ignore_errors=True)

    @abstractmethod
    def run(self, workdir: Path, cmd: list[str], timeout: int | None = None) -> ExecResult: ...


def _limits(settings: Settings):
    mem = settings.sandbox_memory_mb * 1024 * 1024
    cpu = settings.sandbox_cpu_seconds

    def apply() -> None:
        os.setsid()
        resource.setrlimit(resource.RLIMIT_AS, (mem, mem))
        resource.setrlimit(resource.RLIMIT_CPU, (cpu, cpu))
        resource.setrlimit(resource.RLIMIT_FSIZE, (200 * 1024 * 1024, 200 * 1024 * 1024))
        resource.setrlimit(resource.RLIMIT_NOFILE, (1024, 1024))
        resource.setrlimit(resource.RLIMIT_NPROC, (512, 512))

    return apply


def _run(cmd: list[str], timeout: int, preexec, cwd: Path | None = None,
         env: dict[str, str] | None = None) -> ExecResult:
    started = time.monotonic()
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, preexec_fn=preexec,
                            cwd=cwd, env=env or SAFE_ENV)
    try:
        out, _ = proc.communicate(timeout=timeout)
        timed_out = False
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        out, _ = proc.communicate()
        timed_out = True
    return ExecResult(proc.returncode if not timed_out else -9, out.decode(errors="replace")[-200_000:],
                      round(time.monotonic() - started, 2), timed_out)


class NamespaceSandbox(SandboxBackend):
    name = "linux-namespaces"

    @staticmethod
    def available() -> bool:
        if not shutil.which("unshare") or not shutil.which("setpriv"):
            return False
        try:
            r = subprocess.run(["unshare", "--net", "--mount", "--pid", "--fork", "true"], capture_output=True,
                               timeout=10)
            return r.returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            return False

    def workspace(self) -> Path:
        path = super().workspace()
        os.chown(path, NOBODY, NOBODY)
        return path

    def run(self, workdir: Path, cmd: list[str], timeout: int | None = None) -> ExecResult:
        for root, dirs, files in os.walk(workdir):
            for name in dirs + files:
                os.lchown(os.path.join(root, name), NOBODY, NOBODY)
        env = " ".join(f"{k}={_q(v)}" for k, v in {**_host_env(), "HOME": str(workdir), "TMPDIR": str(workdir / ".tmp"),
                                                "SHOPAPP_STATE_DIR": str(workdir / ".state")}.items())
        (workdir / ".tmp").mkdir(exist_ok=True)
        os.chown(workdir / ".tmp", NOBODY, NOBODY)
        hide = " && ".join(f"mount -t tmpfs -o size=16m,mode=755 tmpfs {d}"
                           for d in ("/home", "/root", "/run", "/mnt", "/tmp") if Path(d).is_dir())
        inner = " ".join(_q(c) for c in cmd)
        script = (f"mount --make-rprivate / && {hide} && cd {_q(str(workdir))} && "
                  f"exec setpriv --reuid={NOBODY} --regid={NOBODY} --clear-groups --no-new-privs "
                  f"env -i {env} {inner}")
        full = ["unshare", "--net", "--pid", "--mount", "--fork", "--mount-proc", "--kill-child", "sh", "-c", script]
        return _run(full, timeout or self.settings.sandbox_timeout_seconds, _limits(self.settings))


class DockerSandbox(SandboxBackend):
    name = "docker"

    @staticmethod
    def available(image: str) -> bool:
        if not shutil.which("docker"):
            return False
        r = subprocess.run(["docker", "image", "inspect", image], capture_output=True)
        return r.returncode == 0

    def run(self, workdir: Path, cmd: list[str], timeout: int | None = None) -> ExecResult:
        os.chmod(workdir, 0o777)
        full = ["docker", "run", "--rm", "--network", "none", "--read-only", "--cap-drop", "ALL",
                "--security-opt", "no-new-privileges", "--pids-limit", "256", "--cpus", "1",
                "--memory", f"{self.settings.sandbox_memory_mb}m", "--user", f"{NOBODY}:{NOBODY}",
                "--tmpfs", "/tmp:rw,size=256m", "-e", "HOME=/work", "-e", "SHOPAPP_TELEMETRY=0",
                "-e", "SHOPAPP_STATE_DIR=/work/.state", "-v", f"{workdir}:/work:rw", "-w", "/work",
                self.settings.sandbox_docker_image, *cmd]
        return _run(full, timeout or self.settings.sandbox_timeout_seconds, os.setsid)


class WeakSubprocessSandbox(SandboxBackend):
    """Resource limits + scrubbed env only. Opt-in for development machines without namespaces."""

    name = "subprocess-weak"
    isolation = "weak"

    def run(self, workdir: Path, cmd: list[str], timeout: int | None = None) -> ExecResult:
        return _run(cmd, timeout or self.settings.sandbox_timeout_seconds, _limits(self.settings), cwd=workdir,
                    env=_host_env())


def _q(s: str) -> str:
    return "'" + s.replace("'", "'\\''") + "'"


def select_backend(settings: Settings | None = None) -> SandboxBackend:
    settings = settings or get_settings()
    choice = settings.sandbox_backend
    if choice in ("auto", "docker") and DockerSandbox.available(settings.sandbox_docker_image):
        return DockerSandbox(settings)
    if choice == "docker":
        raise SandboxUnavailable(f"docker image {settings.sandbox_docker_image} not available")
    if NamespaceSandbox.available():
        return NamespaceSandbox(settings)
    if settings.sandbox_allow_weak_isolation:
        log.warning("using WEAK sandbox isolation (no network/filesystem isolation)")
        return WeakSubprocessSandbox(settings)
    raise SandboxUnavailable("no isolated sandbox backend available (need Docker image or Linux namespaces)")
