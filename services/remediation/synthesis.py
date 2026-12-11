"""Regression-test synthesis: turn the failing evidence of an incident into a test that fails on the
faulty commit.

Telemetry does not record request bodies (deliberately), so the test cannot replay the exact request.
It replays the *route*: from the server span that answered 500 and the traceback in the error log it
takes the service, method, route and the frame that raised; it then generates requests from the
route's own request schema (``app.openapi()``, read inside the sandbox) with a one-factor-at-a-time sweep
over small integers and boundary values, sequentially and as a concurrent burst. The assertion is the
one the incident violated: the route never answers 500 (an unhandled exception).

A synthesized test is kept only if, run in the sandbox, it **fails on the faulty commit and passes on
its parent** (the last known-good state). Otherwise it is discarded and the reason is recorded: a test
that does not reproduce the fault, or that fails on good code, is worse than no test.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from rcp.models import Incident, LogRecord, Span
from services.verification.sandbox import SandboxBackend

TEST_DIR = "tests/regression"
_FRAME = re.compile(r'File "(?:.*/)?(shopapp/[^"]+)", line (\d+), in (\w+)')


@dataclass(frozen=True)
class FailureSignature:
    incident_id: int
    service: str
    method: str
    route: str
    exception: str  # e.g. "KeyError: 3"
    frame: str | None  # innermost application frame, e.g. "shopapp/payments/pricing.py:43 in compute_charge"


@dataclass
class SynthesizedTest:
    path: str
    source: str
    signature: FailureSignature
    fails_on_faulty: bool | None = None
    passes_on_parent: bool | None = None

    @property
    def valid(self) -> bool:
        return bool(self.fails_on_faulty and self.passes_on_parent)


def signature(session: Session, incident: Incident, service: str) -> FailureSignature | None:
    """The first unhandled server error of ``service`` in the incident window, or None."""
    lo, hi = incident.started_at - timedelta(seconds=30), incident.started_at + timedelta(minutes=3)
    span = session.scalars(
        select(Span)
        .where(
            Span.service == service,
            Span.kind == "SERVER",
            Span.http_status == 500,
            Span.start_time.between(lo, hi),
        )
        .order_by(Span.start_time)
        .limit(1)
    ).first()
    if span is None:
        return None
    route = str(span.attributes.get("http.route") or span.name.split(" ", 1)[-1])
    method = str(span.attributes.get("http.method") or span.name.split(" ", 1)[0])
    log = session.scalars(
        select(LogRecord)
        .where(
            LogRecord.service == service,
            LogRecord.level == "ERROR",
            LogRecord.exception.is_not(None),
            LogRecord.ts.between(lo, hi),
        )
        .order_by(LogRecord.ts)
        .limit(1)
    ).first()
    frame, exc = None, str(span.attributes.get("exception.type", "error"))
    if log is not None and log.exception:
        frames = _FRAME.findall(log.exception)
        if frames:
            f, line, fn = frames[-1]
            frame = f"{f}:{line} in {fn}"
        last = log.exception.strip().splitlines()[-1]
        exc = last[:200]
    return FailureSignature(incident.id, service, method.upper(), route, exc, frame)


_TEMPLATE = '''"""Synthesized by the platform from incident {incident_id}.

Evidence: {method} {route} on `{service}` answered 500 ({exception}){frame_note}.
Request bodies are not recorded, so this replays the route with requests generated from its own schema.
Kept because it fails on the faulty commit and passes on its parent.
"""

import asyncio
import copy
import itertools

import httpx

from shopapp.{service}.app import build_app

METHOD, ROUTE = {method!r}, {route!r}
SMALL_INTS = list(range(1, 65)) + [999, 1999, 10**6]


def _deref(schema, root):
    while isinstance(schema, dict) and "$ref" in schema:
        node = root
        for part in schema["$ref"].lstrip("#/").split("/"):
            node = node[part]
        schema = node
    if isinstance(schema, dict) and "anyOf" in schema:
        schema = next((s for s in schema["anyOf"] if s.get("type") != "null"), schema["anyOf"][0])
    return schema


def _base(schema, root):
    schema = _deref(schema, root)
    if "default" in schema:
        return schema["default"]
    t = schema.get("type")
    if t == "object":
        return {{k: _base(v, root) for k, v in schema.get("properties", {{}}).items()}}
    if t == "array":
        return [_base(schema.get("items", {{}}), root)]
    if t == "integer":
        lo = schema.get("minimum", schema.get("exclusiveMinimum", 0) + 1 if "exclusiveMinimum" in schema else 1)
        return int(lo)
    if t == "number":
        return float(schema.get("minimum", 1))
    if t == "boolean":
        return False
    return "regression"


def _int_fields(schema, root, prefix=()):
    schema = _deref(schema, root)
    for k, v in schema.get("properties", {{}}).items():
        v = _deref(v, root)
        if v.get("type") == "integer":
            yield (*prefix, k), v
        elif v.get("type") == "object":
            yield from _int_fields(v, root, (*prefix, k))


def _set(body, path, value):
    for k in path[:-1]:
        body = body[k]
    body[path[-1]] = value


def _requests(app):
    spec = app.openapi()
    op = spec["paths"][ROUTE][METHOD.lower()]
    content = op.get("requestBody", {{}}).get("content", {{}}).get("application/json")
    if content is None:
        return [None]
    schema = content["schema"]
    base = _base(schema, spec)
    out = [base]
    for path, field in _int_fields(schema, spec):
        lo = field.get("minimum", field.get("exclusiveMinimum", 0) + 1)
        for v in SMALL_INTS:
            if v >= lo:
                body = copy.deepcopy(base)
                _set(body, path, v)
                out.append(body)
    return out


async def _send(client, body):
    if body is None:
        return await client.request(METHOD, ROUTE)
    return await client.request(METHOD, ROUTE, json=body)


def test_incident_{incident_id}_{slug}_never_answers_500():
    app = build_app(telemetry=False)
    bodies = _requests(app)

    async def go():
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://regression") as c:
            sequential = [await _send(c, b) for b in bodies]
            burst = await asyncio.gather(*(_send(c, b) for b in itertools.islice(itertools.cycle(bodies), 32)))
            return [r.status_code for r in sequential + list(burst)]

    codes = asyncio.run(go())
    assert 500 not in codes, f"{{codes.count(500)}} of {{len(codes)}} requests answered 500"
'''


def synthesize(sig: FailureSignature) -> SynthesizedTest:
    slug = re.sub(r"\W+", "_", f"{sig.method}_{sig.route}").strip("_").lower()
    src = _TEMPLATE.format(
        incident_id=sig.incident_id,
        method=sig.method,
        route=sig.route,
        service=sig.service,
        exception=sig.exception,
        frame_note=f", raised at {sig.frame}" if sig.frame else "",
        slug=slug,
    )
    return SynthesizedTest(f"{TEST_DIR}/test_incident_{sig.incident_id}.py", src, sig)


def run_in_tree(backend: SandboxBackend, repo: Path, commit: str, test: SynthesizedTest) -> tuple[bool, str]:
    """Run only the synthesized test on ``commit`` in the sandbox. Returns (passed, output tail)."""
    from services.verification.verifier import Trees

    trees = Trees(backend, repo, commit, None, extra_files={test.path: test.source})
    try:
        tree = trees.fresh()
        r = backend.run(
            tree, backend.python_cmd("-m", "pytest", "-q", "-p", "no:cacheprovider", test.path), timeout=120
        )
        return r.returncode == 0 and not r.timed_out, r.output[-1500:]
    finally:
        trees.release()


def validate(backend: SandboxBackend, repo: Path, faulty: str, test: SynthesizedTest) -> dict[str, Any]:
    """Keep the test only if it fails on the faulty commit and passes on its parent."""
    ok_faulty, out_faulty = run_in_tree(backend, repo, faulty, test)
    ok_parent, out_parent = run_in_tree(backend, repo, f"{faulty}^", test)
    test.fails_on_faulty, test.passes_on_parent = not ok_faulty, ok_parent
    return {
        "fails_on_faulty": test.fails_on_faulty,
        "passes_on_parent": test.passes_on_parent,
        "valid": test.valid,
        "faulty_output": out_faulty[-600:],
        "parent_output": out_parent[-600:],
    }
