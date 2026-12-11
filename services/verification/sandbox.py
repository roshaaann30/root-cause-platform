"""Isolated execution backends for untrusted (machine-generated) patches.

``NamespaceSandbox`` (Linux):
  * new network namespace with no interfaces except loopback-down -> no network at all
  * new PID + mount namespaces; tmpfs is mounted over /home, /root, /run, /mnt, /tmp so host
    credentials, sockets (docker, postgres) and the platform's .env are invisible
  * the configured test interpreter's prefix (e.g. a venv under /home) is bind-mounted back
    **read-only** at its original path, so the sandbox runs exactly that interpreter
  * runs as uid/gid 65534 (nobody) with no_new_privs
  * rlimits: address space, CPU seconds, file size, open files, processes; wall-clock timeout
  * scrubbed environment (no API keys / RCP_* settings); Python started with ``-E -s``
  * disposable working directory under /var/tmp/rcp-sandbox, deleted afterwards
  Two modes, chosen automatically:
  * ``privileged`` (running as root): ``unshare`` + ``setpriv`` to nobody.
  * ``rootless`` (running as an unprivileged user, e.g. the worker container): an outer user
    namespace maps the caller to root *inside the namespace only* so the mounts can be made, then
    an inner user + mount namespace maps the process to an unprivileged uid. Mounts inherited across
    that boundary are locked by the kernel, so the payload cannot unmount the tmpfs masks.

``DockerSandbox``: ``--network none``, ``--read-only`` rootfs, ``--cap-drop ALL``, cpu / memory /
pids limits, non-root user. Used when Docker and the sandbox image are available.

Before any test run, ``preflight()`` executes a probe *inside* the sandbox and checks that the
interpreter, its version and the required modules are exactly the expected ones. A mismatch
raises ``SandboxEnvironmentError``; there is no silent fallback to another Python.

There is deliberately no unisolated fallback unless ``RCP_SANDBOX_ALLOW_WEAK_ISOLATION=true``.
"""

from __future__ import annotations

import json
import os
import resource
import shutil
import signal
import subprocess
import sys
import time
import uuid
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path

from rcp.config import Settings, get_settings
from rcp.logging import get_logger

log = get_logger(__name__)
NOBODY = 65534
HIDDEN_DIRS = ("/home", "/root", "/run", "/mnt", "/tmp")
SAFE_ENV = {
    "PATH": "/usr/local/bin:/usr/bin:/bin",
    "LANG": "C.UTF-8",
    "PYTHONDONTWRITEBYTECODE": "1",
    "PYTHONNOUSERSITE": "1",
    "PYTHONHASHSEED": "0",
    "SHOPAPP_TELEMETRY": "0",
}
# -E: ignore PYTHON* variables, -s: no user site-packages. Both close environment-injection routes.
PY_FLAGS = ("-E", "-s")

_PROBE = (
    "import importlib.util, json, sys\n"
    "mods = json.loads(sys.argv[1])\n"
    "print('RCP_PROBE=' + json.dumps({'executable': sys.executable, 'version': sys.version.split()[0],"
    " 'prefix': sys.prefix, 'missing': [m for m in mods if importlib.util.find_spec(m) is None]}))\n"
)


class SandboxUnavailable(RuntimeError):
    pass


class SandboxEnvironmentError(RuntimeError):
    """The interpreter inside the sandbox is not the expected one, or lacks required modules."""


@dataclass
class ExecResult:
    returncode: int
    output: str
    duration_s: float
    timed_out: bool


# The only directories of a workspace that code under test may write to. Everything else in the tree is
# mounted read-only, so the code being judged cannot rewrite itself, the tests, or anything a later step
# reads (the diff a reviewer approves is exactly the code that ran).
WRITABLE_DIRS = (".tmp", ".reports", ".state", ".ipc")


@dataclass
class Prepared:
    """A fully built sandbox invocation: argv for Popen plus a cleanup callback."""

    argv: list[str]
    preexec: Callable[[], None] | None
    env: dict[str, str]
    cwd: Path | None = None
    cleanup: Callable[[], None] = lambda: None


@dataclass(frozen=True)
class Interpreter:
    path: str  # absolute, *unresolved* (a venv's bin/python must keep its venv path)
    version: str
    prefixes: tuple[str, ...]  # directories that must be visible for the interpreter to work


def describe_interpreter(path: str | Path) -> Interpreter:
    """Inspect an interpreter on the host. Raises SandboxEnvironmentError if it cannot run."""
    p = Path(path)
    if not p.is_absolute():
        raise SandboxEnvironmentError(f"sandbox interpreter must be an absolute path, got {path}")
    if not os.access(p, os.X_OK):
        raise SandboxEnvironmentError(f"sandbox interpreter {p} does not exist or is not executable")
    code = "import json,sys;print(json.dumps([sys.version.split()[0],sys.prefix,sys.base_prefix,sys.exec_prefix]))"
    try:
        r = subprocess.run(
            [str(p), *PY_FLAGS, "-c", code], capture_output=True, text=True, timeout=30, env=SAFE_ENV
        )
        version, *prefixes = json.loads(r.stdout)
    except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError, ValueError) as exc:
        raise SandboxEnvironmentError(f"cannot run sandbox interpreter {p}: {exc}") from exc
    return Interpreter(str(p), version, tuple(dict.fromkeys(os.path.realpath(x) for x in prefixes)))


class SandboxBackend(ABC):
    name: str = "abstract"
    isolation: str = "strong"

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._preflight_ok = False

    @property
    @abstractmethod
    def python(self) -> str:
        """Absolute path of the interpreter, as seen from inside the sandbox."""

    @property
    def expected_version(self) -> str | None:
        return None

    def python_cmd(self, *args: str) -> list[str]:
        return [self.python, *PY_FLAGS, *args]

    @property
    def root(self) -> Path:
        return Path(self.settings.sandbox_root)

    def _check_root(self) -> None:
        """The sandbox root sits in a shared location (/var/tmp): refuse to use it unless we own it and
        nobody else can write to it, otherwise another local user could pre-create it and swap
        workspace contents between snapshot and test run."""
        self.root.mkdir(mode=0o711, parents=True, exist_ok=True)
        st = os.lstat(self.root)
        import stat as _stat

        if _stat.S_ISLNK(st.st_mode) or not _stat.S_ISDIR(st.st_mode):
            raise SandboxEnvironmentError(f"sandbox root {self.root} is not a real directory")
        if st.st_uid != os.geteuid():
            raise SandboxEnvironmentError(
                f"sandbox root {self.root} is owned by uid {st.st_uid}, not {os.geteuid()}"
            )
        if st.st_mode & 0o022:
            os.chmod(self.root, 0o711)  # nosec B103 - traverse-only: tightens a group/world-writable root

    def workspace(self) -> Path:
        self._check_root()
        path = self.root / uuid.uuid4().hex[:12]
        path.mkdir()
        return path

    def release(self, path: Path) -> None:
        shutil.rmtree(path, ignore_errors=True)

    def sandbox_path(self, workdir: Path, rel: str) -> str:
        """Path of ``workdir/rel`` as seen by the process inside the sandbox."""
        return str(workdir / rel)

    def _writable(self, workdir: Path) -> list[Path]:
        dirs = [workdir / d for d in WRITABLE_DIRS]
        for d in dirs:
            if d.is_symlink():
                raise SandboxEnvironmentError(f"{d} is a symlink")
            d.mkdir(exist_ok=True)
        return dirs

    @abstractmethod
    def _prepare(self, workdir: Path, cmd: list[str]) -> Prepared: ...

    def run(self, workdir: Path, cmd: list[str], timeout: int | None = None) -> ExecResult:
        prep = self._prepare(workdir, cmd)
        try:
            return _run(prep, timeout or self.settings.sandbox_timeout_seconds)
        finally:
            prep.cleanup()

    @contextmanager
    def serve(self, workdir: Path, cmd: list[str], timeout: int | None = None) -> Iterator[subprocess.Popen]:
        """Start ``cmd`` in the sandbox and keep it running for the duration of the ``with`` block.

        Used for out-of-process validation: the patched service runs here while the trusted side talks
        to it. The whole process group is killed on exit and after ``timeout`` seconds at the latest."""
        prep = self._prepare(workdir, cmd)
        proc = subprocess.Popen(  # nosec B603 - argv built by the backend, never by a shell string from input
            prep.argv,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            preexec_fn=prep.preexec,
            cwd=prep.cwd,
            env=prep.env,
        )
        import threading

        killer = threading.Timer(timeout or self.settings.sandbox_timeout_seconds, _killpg, (proc,))
        killer.daemon = True
        killer.start()
        try:
            yield proc
        finally:
            killer.cancel()
            _killpg(proc)
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:  # pragma: no cover - SIGKILL to the group cannot be ignored
                log.error("sandbox process %s did not exit after SIGKILL", proc.pid)
            prep.cleanup()

    def preflight(self) -> dict[str, object]:
        """Verify, from inside the sandbox, that the expected interpreter and modules are present."""
        ws = self.workspace()
        try:
            mods = json.dumps(self.settings.sandbox_required_modules)
            r = self.run(ws, self.python_cmd("-c", _PROBE, mods), timeout=60)
        finally:
            self.release(ws)
        line = next((ln for ln in r.output.splitlines() if ln.startswith("RCP_PROBE=")), None)
        if line is None:
            raise SandboxEnvironmentError(
                f"{self.name}: interpreter {self.python} did not run inside the sandbox "
                f"(exit {r.returncode}): {r.output[-500:]}"
            )
        probe = json.loads(line.removeprefix("RCP_PROBE="))
        problems = []
        if probe["executable"] != self.python:
            problems.append(f"sandbox ran {probe['executable']}, expected {self.python}")
        if self.expected_version and probe["version"] != self.expected_version:
            problems.append(f"Python {probe['version']} inside the sandbox, expected {self.expected_version}")
        if probe["missing"]:
            problems.append(f"missing modules: {', '.join(probe['missing'])}")
        if problems:
            raise SandboxEnvironmentError(f"{self.name}: " + "; ".join(problems))
        self._preflight_ok = True
        return probe

    def ensure_ready(self) -> None:
        if not self._preflight_ok:
            self.preflight()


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


def _killpg(proc: subprocess.Popen) -> None:
    with suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, signal.SIGKILL)


def _run(prep: Prepared, timeout: int) -> ExecResult:
    started = time.monotonic()
    proc = subprocess.Popen(  # nosec B603 - argv built by the backend
        prep.argv,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL,
        preexec_fn=prep.preexec,
        cwd=prep.cwd,
        env=prep.env,
    )
    try:
        out, _ = proc.communicate(timeout=timeout)
        timed_out = False
    except subprocess.TimeoutExpired:
        _killpg(proc)
        out, _ = proc.communicate()
        timed_out = True
    return ExecResult(
        proc.returncode if not timed_out else -9,
        out.decode(errors="replace")[-200_000:],
        round(time.monotonic() - started, 2),
        timed_out,
    )


def _configured_interpreter(settings: Settings) -> Interpreter:
    return describe_interpreter(settings.sandbox_python or sys.executable)


def _q(s: str) -> str:
    return "'" + s.replace("'", "'\\''") + "'"


def _hidden_dirs(settings: Settings) -> tuple[str, ...]:
    return tuple(dict.fromkeys([*HIDDEN_DIRS, *settings.sandbox_extra_hidden_dirs]))


def _under(path: str, dirs: tuple[str, ...]) -> bool:
    return any(path == d or path.startswith(d.rstrip("/") + "/") for d in dirs)


class NamespaceSandbox(SandboxBackend):
    name = "linux-namespaces"

    def __init__(self, settings: Settings) -> None:
        super().__init__(settings)
        self.interp = _configured_interpreter(settings)
        self.rootless = os.geteuid() != 0

    @property
    def python(self) -> str:
        return self.interp.path

    @property
    def expected_version(self) -> str | None:
        return self.interp.version

    @staticmethod
    def available() -> bool:
        if not shutil.which("unshare") or not shutil.which("setpriv"):
            return False
        cmd = ["unshare", "--net", "--mount", "--pid", "--fork", "true"]
        if os.geteuid() != 0:
            cmd = ["unshare", "--user", "--map-root-user", *cmd[1:]]
        try:
            return subprocess.run(cmd, capture_output=True, timeout=10).returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            return False

    def workspace(self) -> Path:
        path = super().workspace()
        if not self.rootless:
            os.chown(path, NOBODY, NOBODY)
        return path

    def _mount_script(self, stage: Path, workdir: Path, writable: list[Path]) -> tuple[str, list[str]]:
        """Shell fragment that hides host dirs, re-exposes the interpreter prefixes read-only and makes
        the workspace read-only except for its scratch directories."""
        hidden = _hidden_dirs(self.settings)
        if _under(str(self.root), hidden):
            raise SandboxEnvironmentError(f"sandbox root {self.root} must not be inside a masked directory")
        expose = [p for p in self.interp.prefixes if _under(p, hidden)]
        steps = ["mount --make-rprivate /"]
        for i, src in enumerate(expose):  # stash a read-only bind of each prefix before masking
            dst = stage / str(i)
            steps += [f"mount --bind {_q(src)} {_q(str(dst))}", f"mount -o remount,bind,ro {_q(str(dst))}"]
        steps += [f"mount -t tmpfs -o size=16m,mode=755 tmpfs {_q(d)}" for d in hidden if Path(d).is_dir()]
        for i, target in enumerate(expose):  # put each prefix back at its original path
            src = str(stage / str(i))
            steps += [
                f"mkdir -p {_q(target)}",
                f"mount --bind {_q(src)} {_q(target)}",
                f"mount -o remount,bind,ro {_q(target)}",
                f"umount {_q(src)}",
            ]
        # scratch dirs become their own (writable) mounts first; the recursive bind of the workspace
        # carries them along, and only the workspace's top mount is then remounted read-only
        steps += [f"mount --bind {_q(str(d))} {_q(str(d))}" for d in writable]
        w = _q(str(workdir))
        steps += [f"mount --rbind {w} {w}", f"mount -o remount,bind,ro {w}"]
        return " && ".join(steps), expose

    def _prepare(self, workdir: Path, cmd: list[str]) -> Prepared:
        writable = self._writable(workdir)
        if not self.rootless:
            for root, dirs, files in os.walk(workdir):
                for name in dirs + files:
                    os.lchown(os.path.join(root, name), NOBODY, NOBODY)
        stage = self.root / f".stage-{uuid.uuid4().hex[:12]}"
        stage.mkdir(mode=0o700)
        try:
            mounts, expose = self._mount_script(stage, workdir, writable)
            for i in range(len(expose)):
                (stage / str(i)).mkdir()
        except BaseException:
            shutil.rmtree(stage, ignore_errors=True)
            raise
        env_vars = {
            **SAFE_ENV,
            "PATH": f"{Path(self.python).parent}:{SAFE_ENV['PATH']}",
            "HOME": str(workdir / ".tmp"),
            "TMPDIR": str(workdir / ".tmp"),
            "SHOPAPP_STATE_DIR": str(workdir / ".state"),
        }
        env = " ".join(f"{k}={_q(v)}" for k, v in env_vars.items())
        inner = " ".join(_q(c) for c in cmd)
        if self.rootless:
            # inner user namespace: unprivileged uid, mounts from the outer namespace are locked
            drop = (
                f"exec unshare --user --mount --map-user={NOBODY} --map-group={NOBODY} "
                f"setpriv --no-new-privs env -i {env} {inner}"
            )
            outer = [
                "unshare",
                "--user",
                "--map-root-user",
                "--net",
                "--pid",
                "--mount",
                "--fork",
                "--mount-proc",
                "--kill-child",
            ]
        else:
            drop = (
                f"exec setpriv --reuid={NOBODY} --regid={NOBODY} --clear-groups --no-new-privs "
                f"env -i {env} {inner}"
            )
            outer = ["unshare", "--net", "--pid", "--mount", "--fork", "--mount-proc", "--kill-child"]
        script = f"{mounts} && cd {_q(str(workdir))} && {drop}"
        return Prepared(
            [*outer, "sh", "-c", script],
            _limits(self.settings),
            dict(SAFE_ENV),
            cleanup=lambda: shutil.rmtree(stage, ignore_errors=True),
        )


class DockerSandbox(SandboxBackend):
    name = "docker"
    IMAGE_PYTHON = "/usr/local/bin/python3"

    @property
    def python(self) -> str:
        return self.IMAGE_PYTHON

    @staticmethod
    def available(image: str) -> bool:
        if not shutil.which("docker"):
            return False
        r = subprocess.run(["docker", "image", "inspect", image], capture_output=True)
        return r.returncode == 0

    def sandbox_path(self, workdir: Path, rel: str) -> str:
        return f"/work/{rel}"

    def docker_argv(self, workdir: Path, cmd: list[str]) -> list[str]:
        writable = self._writable(workdir)
        if os.geteuid() == 0:
            for root, dirs, files in os.walk(workdir):
                for name in [*dirs, *files, ""]:
                    os.lchown(os.path.join(root, name), NOBODY, NOBODY)
        else:  # cannot chown: the random, unlisted workspace name inside the 0711 root is the protection
            for d in writable:
                os.chmod(d, 0o777)  # nosec B103 - per-run scratch directory, parent is traverse-only
        mounts = ["-v", f"{workdir}:/work:ro"]
        for d in writable:
            mounts += ["-v", f"{d}:/work/{d.name}:rw"]
        return [
            "docker",
            "run",
            "--rm",
            "--network",
            "none",
            "--read-only",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--pids-limit",
            "256",
            "--cpus",
            "1",
            "--memory",
            f"{self.settings.sandbox_memory_mb}m",
            "--user",
            f"{NOBODY}:{NOBODY}",
            "--tmpfs",
            "/tmp:rw,size=256m",  # nosec B108 - private tmpfs inside the container
            "-e",
            "HOME=/work/.tmp",
            "-e",
            "SHOPAPP_TELEMETRY=0",
            "-e",
            "SHOPAPP_STATE_DIR=/work/.state",
            *mounts,
            "-w",
            "/work",
            self.settings.sandbox_docker_image,
            *cmd,
        ]

    def _prepare(self, workdir: Path, cmd: list[str]) -> Prepared:
        return Prepared(self.docker_argv(workdir, cmd), os.setsid, dict(SAFE_ENV))


class WeakSubprocessSandbox(SandboxBackend):
    """Resource limits + scrubbed env only. Opt-in for development machines without namespaces."""

    name = "subprocess-weak"
    isolation = "weak"

    def __init__(self, settings: Settings) -> None:
        super().__init__(settings)
        self.interp = _configured_interpreter(settings)

    @property
    def python(self) -> str:
        return self.interp.path

    @property
    def expected_version(self) -> str | None:
        return self.interp.version

    def _prepare(self, workdir: Path, cmd: list[str]) -> Prepared:
        self._writable(workdir)
        env = {
            **SAFE_ENV,
            "PATH": f"{Path(self.python).parent}:{SAFE_ENV['PATH']}",
            "SHOPAPP_STATE_DIR": str(workdir / ".state"),
        }
        return Prepared(cmd, _limits(self.settings), env, cwd=workdir)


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
