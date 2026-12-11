"""Out-of-process behavioural oracle: the trusted half of patch verification.

Trust boundary
--------------
The patched application runs in the sandbox, started by ``launcher.py`` and listening on a Unix socket
in the workspace's ``.ipc`` directory. Everything on that side is untrusted: once a patched module is
imported, the process can print, exit, monkeypatch or lie however it likes.

This module never imports patched code. It runs in the platform process and:

* decides which requests to send (randomised, seeded per run, so the traffic is not a fixed script);
* computes every expected value from its own pinned specification (``shopapp.SPEC``) and from trusted
  inputs read *before* any untrusted code ran (the baseline configuration), never by asking the target;
* treats every response as hostile input: size-capped, schema-checked, time-limited;
* builds the result set itself and requires exactly the expected check names, each ``passed``.

The socket is opened with ``O_PATH | O_NOFOLLOW`` and connected through ``/proc/self/fd``, so a sandboxed
process that replaces the socket with a symlink cannot redirect the platform to a host socket.

Isolation from the patch author is unchanged: the check sources live in the platform repository (the
agent's ``read_source`` tool cannot reach them) and verification feedback names no check.
"""

from __future__ import annotations

import asyncio
import json
import os
import stat
import time
from collections.abc import Awaitable, Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from services.verification.sandbox import SandboxBackend

HERE = Path(__file__).resolve().parent
SOCKET_REL = ".ipc/oracle.sock"
MAX_RESPONSE_BYTES = 1024 * 1024
MAX_TRUSTED_FILE_BYTES = 256 * 1024
READY_TIMEOUT_S = 30.0
REQUEST_TIMEOUT_S = 10.0


class OracleError(RuntimeError):
    """The target did not behave like a well-formed service (did not start, malformed reply, ...)."""


class CheckFailed(AssertionError):
    pass


@dataclass(frozen=True)
class TrustedInputs:
    """Facts read by the platform from the trees before any untrusted code ran."""

    baseline_files: dict[str, bytes]
    patched_files: dict[str, bytes]
    # commit messages reachable from the base commit (newest first): the trusted record of which security
    # controls (by ticket id) the code under review is supposed to contain
    history: str = ""


@dataclass
class Reply:
    status: int
    body: Any  # parsed JSON, or None if the body was not JSON


class Target:
    """Client for the patched service. Every response is untrusted input."""

    def __init__(self, client: httpx.AsyncClient) -> None:
        self._client = client

    async def request(self, method: str, path: str, payload: Any = None) -> Reply:
        try:
            async with self._client.stream(method, path, json=payload) as r:
                data = bytearray()
                async for chunk in r.aiter_bytes():
                    data += chunk
                    if len(data) > MAX_RESPONSE_BYTES:
                        raise OracleError(f"{path}: response larger than {MAX_RESPONSE_BYTES} bytes")
                status = r.status_code
        except (httpx.TransportError, httpx.TimeoutException) as exc:
            raise OracleError(f"{path}: {type(exc).__name__}") from exc
        try:
            body = json.loads(bytes(data))
        except ValueError:
            body = None
        return Reply(status, body)

    async def probe(self, name: str, calls: list[list[Any]]) -> list[dict[str, Any]]:
        r = await self.request("POST", f"/__probe/{name}", {"calls": calls})
        results = r.body.get("results") if r.status == 200 and isinstance(r.body, dict) else None
        if not isinstance(results, list) or len(results) != len(calls):
            raise OracleError(f"probe {name}: malformed reply (status {r.status})")
        for item in results:
            if not isinstance(item, dict) or len(item) != 1 or not ({"ok", "raised"} & item.keys()):
                raise OracleError(f"probe {name}: malformed result")
        return results


Check = Callable[[Target, TrustedInputs, int], Awaitable[None]]


@dataclass
class Suite:
    """A target application's behavioural checks plus how to launch it inside the sandbox."""

    name: str
    launch_spec: Callable[[SandboxBackend, Path], dict[str, Any]]
    checks: dict[str, Check]
    trusted_files: tuple[str, ...] = ()


def new_seed() -> int:
    """Per-verification seed: request data is not a fixed script a patch could memorise. Recorded with
    the result so any run can be replayed, and shared by the baseline and patched runs."""
    return int.from_bytes(os.urandom(4), "big")


def suite_for(tree: Path) -> Suite | None:
    """Return the check suite that applies to a target tree, or None."""
    if (tree / "shopapp").is_dir() and (tree / "config" / "services.json").exists():
        from services.verification.oracle.shopapp import SUITE

        return SUITE
    return None


def launcher_source() -> str:
    return (HERE / "launcher.py").read_text()


def read_trusted_file(tree: Path, rel: str) -> bytes:
    """Read ``tree/rel`` without following symlinks at any component, size-capped.

    Called before untrusted code runs in ``tree``; the no-follow walk also defends against a patch that
    adds a symlink (``git apply`` can create them) pointing the platform at a host file."""
    fd = os.open(tree, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        parts = Path(rel).parts
        for part in parts[:-1]:
            nxt = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = nxt
        ffd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW, dir_fd=fd)
        try:
            if not stat.S_ISREG(os.fstat(ffd).st_mode):
                raise OracleError(f"{rel} is not a regular file")
            data = os.read(ffd, MAX_TRUSTED_FILE_BYTES + 1)
        finally:
            os.close(ffd)
    except OSError as exc:
        raise OracleError(f"cannot read {rel}: {exc.strerror}") from exc
    finally:
        os.close(fd)
    if len(data) > MAX_TRUSTED_FILE_BYTES:
        raise OracleError(f"{rel} is larger than {MAX_TRUSTED_FILE_BYTES} bytes")
    return data


def _socket_fd(workdir: Path) -> int | None:
    """Open the service socket without following symlinks; None until a real socket exists."""
    ipc = workdir / ".ipc"
    st = os.lstat(ipc)
    if not stat.S_ISDIR(st.st_mode):
        raise OracleError(".ipc is not a directory")
    try:
        fd = os.open(ipc / "oracle.sock", os.O_PATH | os.O_NOFOLLOW)
    except FileNotFoundError:
        return None
    if not stat.S_ISSOCK(os.fstat(fd).st_mode):
        os.close(fd)
        raise OracleError("service socket is not a socket (symlink or file planted?)")
    return fd


@contextmanager
def _launched(backend: SandboxBackend, workdir: Path, suite: Suite, timeout: int) -> Iterator[int]:
    spec = suite.launch_spec(backend, workdir)
    cmd = backend.python_cmd(
        "-c", launcher_source(), backend.sandbox_path(workdir, SOCKET_REL), json.dumps(spec)
    )
    with backend.serve(workdir, cmd, timeout=timeout) as proc:
        deadline = time.monotonic() + READY_TIMEOUT_S
        fd = None
        while fd is None:
            if proc.poll() is not None:
                raise OracleError(f"service exited during start-up (exit {proc.returncode})")
            if time.monotonic() > deadline:
                raise OracleError("service did not open its socket in time")
            time.sleep(0.05)
            fd = _socket_fd(workdir)
        try:
            yield fd
        finally:
            os.close(fd)


async def _run_checks(fd: int, suite: Suite, inputs: TrustedInputs, seed: int) -> dict[str, dict[str, Any]]:
    transport = httpx.AsyncHTTPTransport(
        uds=f"/proc/self/fd/{fd}", limits=httpx.Limits(max_connections=64, max_keepalive_connections=64)
    )
    timeout = httpx.Timeout(REQUEST_TIMEOUT_S)
    async with httpx.AsyncClient(transport=transport, base_url="http://shop.internal", timeout=timeout) as c:
        target = Target(c)
        deadline = time.monotonic() + READY_TIMEOUT_S
        while True:
            try:
                if (await target.request("GET", "/__ready")).status == 200:
                    break
            except OracleError:
                pass
            if time.monotonic() > deadline:
                raise OracleError("service did not become ready")
            await asyncio.sleep(0.05)
        results: dict[str, dict[str, Any]] = {}
        for name, check in suite.checks.items():
            t0 = time.monotonic()
            try:
                await check(target, inputs, seed)
                results[name] = {"status": "passed"}
            except CheckFailed as exc:
                results[name] = {"status": "failed", "detail": str(exc)[:500]}
            except OracleError as exc:
                results[name] = {"status": "error", "detail": str(exc)[:500]}
            results[name]["seconds"] = round(time.monotonic() - t0, 3)
        return results


def _run_async(coro_factory: Callable[[], Awaitable[Any]]) -> Any:
    """Run a coroutine from sync code, even when the caller is itself inside an event loop."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro_factory())  # type: ignore[arg-type]
    with ThreadPoolExecutor(1) as pool:
        return pool.submit(lambda: asyncio.run(coro_factory())).result()  # type: ignore[arg-type]


def all_failed(suite: Suite, status: str, detail: str) -> dict[str, dict[str, Any]]:
    return {name: {"status": status, "detail": detail[:500]} for name in suite.checks}


def validate_results(expected: set[str], results: Any) -> list[str]:
    """Names of checks that did not pass. Missing, extra, empty or malformed results all count."""
    if not isinstance(results, dict) or not expected:
        return sorted(expected) or ["<no checks>"]
    failed = {
        n for n in expected if not isinstance(results.get(n), dict) or results[n].get("status") != "passed"
    }
    failed |= {f"<unexpected:{n}>" for n in results.keys() - expected}
    return sorted(failed)


def run_oracle(
    backend: SandboxBackend,
    workdir: Path,
    suite: Suite,
    inputs: TrustedInputs,
    seed: int,
    timeout: int = 180,
) -> dict[str, dict[str, Any]]:
    """Launch the tree in ``workdir`` inside the sandbox and judge it from outside. Never raises for
    target misbehaviour: a target that does not start or answer fails every check."""
    try:
        with _launched(backend, workdir, suite, timeout) as fd:
            return _run_async(lambda: _run_checks(fd, suite, inputs, seed))  # type: ignore[no-any-return]
    except OracleError as exc:
        return all_failed(suite, "error", str(exc))
