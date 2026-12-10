"""Shared FastAPI application factory: tracing, metrics, chaos hooks, error handling."""

from __future__ import annotations

import logging
import os
import time
from collections.abc import Callable
from typing import Any

import httpx
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse
from opentelemetry import trace
from opentelemetry.propagate import extract, inject
from opentelemetry.trace import SpanKind, Status, StatusCode
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from .chaos import FaultController
from .telemetry import LATENCY, REQUESTS, setup_telemetry

log = logging.getLogger("shopapp")


class UpstreamError(Exception):
    def __init__(self, service: str, status: int, detail: str) -> None:
        super().__init__(f"{service} returned {status}: {detail}")
        self.service = service
        self.status = status


def create_app(service: str, *, telemetry: bool | None = None) -> FastAPI:
    if telemetry is None:
        telemetry = os.environ.get("SHOPAPP_TELEMETRY", "1") != "0"
    tracer = setup_telemetry(service) if telemetry else trace.get_tracer(f"shopapp.{service}")
    app = FastAPI(title=f"shopapp-{service}")
    app.state.service = service
    app.state.tracer = tracer
    app.state.chaos = FaultController(service)

    @app.middleware("http")
    async def observe(request: Request, call_next: Callable[[Request], Any]) -> Response:
        if request.url.path in ("/metrics", "/healthz"):
            return await call_next(request)
        route = request.url.path
        ctx = extract(dict(request.headers))
        started = time.perf_counter()
        with tracer.start_as_current_span(
            f"{request.method} {route}", context=ctx, kind=SpanKind.SERVER
        ) as span:
            span.set_attribute("http.method", request.method)
            span.set_attribute("http.route", route)
            span.set_attribute("service.name", service)
            try:
                await app.state.chaos.before_request()
                response: Response = await call_next(request)
            except UpstreamError as exc:
                log.error(
                    "dependency call failed: %s",
                    exc,
                    extra={"ctx": {"route": route, "dependency": exc.service}},
                )
                span.record_exception(exc)
                response = JSONResponse({"error": str(exc)}, status_code=502 if exc.status != 504 else 504)
            except Exception as exc:  # noqa: BLE001 - this is the service's last-resort handler
                log.exception(
                    "unhandled error processing %s %s", request.method, route, extra={"ctx": {"route": route}}
                )
                span.record_exception(exc)
                response = JSONResponse({"error": type(exc).__name__, "detail": str(exc)}, status_code=500)
            status = response.status_code
            span.set_attribute("http.status_code", status)
            if status >= 500:
                span.set_status(Status(StatusCode.ERROR, f"HTTP {status}"))
            elapsed = time.perf_counter() - started
            REQUESTS.labels(service, route, str(status)).inc()
            LATENCY.labels(service, route).observe(elapsed)
            return response

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok", "service": service}

    @app.get("/metrics")
    async def metrics() -> Response:
        return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)

    return app


class ServiceClient:
    """httpx wrapper that emits CLIENT spans and propagates W3C trace context."""

    def __init__(
        self,
        caller: str,
        target: str,
        base_url: str,
        timeout_s: float,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.caller = caller
        self.target = target
        self._client = httpx.AsyncClient(base_url=base_url, timeout=timeout_s, transport=transport)
        self._tracer = trace.get_tracer(f"shopapp.{caller}")

    async def request(self, method: str, path: str, **kwargs: Any) -> Any:
        with self._tracer.start_as_current_span(
            f"{method} {self.target}{path}", kind=SpanKind.CLIENT
        ) as span:
            span.set_attribute("peer.service", self.target)
            span.set_attribute("http.method", method)
            headers: dict[str, str] = {}
            inject(headers)
            try:
                resp = await self._client.request(method, path, headers=headers, **kwargs)
            except httpx.TimeoutException as exc:
                span.set_status(Status(StatusCode.ERROR, "timeout"))
                span.set_attribute("error.type", "timeout")
                raise UpstreamError(self.target, 504, f"timeout calling {self.target}{path}") from exc
            except httpx.TransportError as exc:
                span.set_status(Status(StatusCode.ERROR, "transport error"))
                raise UpstreamError(self.target, 503, f"{type(exc).__name__}: {exc}") from exc
            span.set_attribute("http.status_code", resp.status_code)
            if resp.status_code >= 500:
                span.set_status(Status(StatusCode.ERROR, f"HTTP {resp.status_code}"))
                raise UpstreamError(self.target, resp.status_code, resp.text[:200])
            if resp.status_code >= 400:
                return {"_status": resp.status_code, **(resp.json() if resp.content else {})}
            return resp.json()

    async def aclose(self) -> None:
        await self._client.aclose()
