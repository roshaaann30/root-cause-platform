# Runs INSIDE the sandbox as `python -E -s -c <this source> <socket path> <spec json>`; never stored in
# the tree. It imports the (untrusted) patched code and serves it over a Unix socket. It computes no
# verdict and prints nothing the platform reads: everything it says is just an HTTP response that the
# trusted oracle judges. Once patched code is imported, assume this whole process is adversarial.
import asyncio
import dataclasses
import importlib
import importlib.abc
import json
import os
import sys

for _k in [k for k in os.environ if k.startswith(("PYTEST", "_PYTEST"))]:
    del os.environ[_k]
BLOCKED = ("pytest", "_pytest", "unittest", "py.test", "nose")


class _BlockTestRunners(importlib.abc.MetaPathFinder):
    """Code that changes behaviour when it detects a test runner takes its production path here."""

    def find_spec(self, name, path=None, target=None):
        if name.split(".")[0] in BLOCKED:
            raise ImportError(f"{name} is not available here")
        return None


sys.meta_path.insert(0, _BlockTestRunners())
for _m in [m for m in sys.modules if m.split(".")[0] in BLOCKED]:
    del sys.modules[_m]
sys.path.insert(0, os.getcwd())

SOCKET = sys.argv[1]
SPEC = json.loads(sys.argv[2])
MAX_BODY = 4 * 1024 * 1024


def _load(ref):
    module, _, attr = ref.partition(":")
    return getattr(importlib.import_module(module), attr)


def _jsonable(value):
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return dataclasses.asdict(value)
    return value


async def _read_body(receive):
    body = b""
    while True:
        msg = await receive()
        body += msg.get("body", b"")
        if len(body) > MAX_BODY:
            raise ValueError("body too large")
        if not msg.get("more_body"):
            return body


async def _reply(send, status, payload):
    data = json.dumps(payload).encode()
    await send(
        {"type": "http.response.start", "status": status, "headers": [(b"content-type", b"application/json")]}
    )
    await send({"type": "http.response.body", "body": data})


def build():
    apps = {name: _load(ref)(**kwargs) for name, (ref, kwargs) in SPEC.get("apps", {}).items()}
    probes = {name: _load(ref) for name, ref in SPEC.get("probes", {}).items()}

    async def probe(scope, receive, send):
        name = scope["path"].rsplit("/", 1)[-1]
        if name not in probes:
            return await _reply(send, 404, {"error": "unknown probe"})
        calls = json.loads(await _read_body(receive))["calls"]
        out = []
        for args in calls:
            try:
                out.append({"ok": _jsonable(probes[name](*args))})
            except Exception as exc:  # noqa: BLE001 - the exception type *is* the observation
                out.append({"raised": type(exc).__name__})
        await _reply(send, 200, {"results": out})

    async def app(scope, receive, send):
        if scope["type"] == "lifespan":
            while True:
                msg = await receive()
                if msg["type"] == "lifespan.startup":
                    await send({"type": "lifespan.startup.complete"})
                elif msg["type"] == "lifespan.shutdown":
                    await send({"type": "lifespan.shutdown.complete"})
                    return
        path = scope["path"]
        head, _, rest = path.lstrip("/").partition("/")
        if head == "__ready":
            return await _reply(send, 200, {"ready": True})
        if head == "__probe":
            return await probe(scope, receive, send)
        if head in apps:  # route /<service>/<path> to that service's app, as a reverse proxy would
            sub = dict(scope)
            sub["path"] = "/" + rest
            sub["raw_path"] = sub["path"].encode()
            return await apps[head](sub, receive, send)
        await _reply(send, 404, {"error": "no such service"})

    return app


import uvicorn  # noqa: E402 - after the test-runner blocker is installed

asyncio.run(
    uvicorn.Server(
        uvicorn.Config(build(), uds=SOCKET, lifespan="on", log_level="warning", access_log=False)
    ).serve()
)
