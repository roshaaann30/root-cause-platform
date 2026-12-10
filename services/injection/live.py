"""Runs the shopapp microservices as real processes and drives traffic through them."""

from __future__ import annotations

import asyncio
import json
import os
import random
import signal
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import httpx

from rcp.logging import get_logger

log = get_logger(__name__)

SKUS = [f"SKU-{i}" for i in range(1001, 1007)]


@dataclass
class LiveEnvironment:
    target_repo: Path
    telemetry_dir: Path
    fault_config: Path
    services: dict[str, int] = field(default_factory=dict)  # name -> port
    _procs: dict[str, subprocess.Popen] = field(default_factory=dict)

    def __post_init__(self) -> None:
        cfg = json.loads((self.target_repo / "config" / "services.json").read_text())
        self.services = {name: int(spec["port"]) for name, spec in cfg["services"].items()}
        self.telemetry_dir.mkdir(parents=True, exist_ok=True)
        self.fault_config.parent.mkdir(parents=True, exist_ok=True)

    @property
    def gateway_url(self) -> str:
        return f"http://127.0.0.1:{self.services['gateway']}"

    def _env(self) -> dict[str, str]:
        env = {k: v for k, v in os.environ.items() if not k.startswith("RCP_")}
        env.update(
            {
                "PYTHONPATH": str(self.target_repo),
                "SHOPAPP_TELEMETRY_DIR": str(self.telemetry_dir),
                "SHOPAPP_FAULT_CONFIG": str(self.fault_config),
                "SHOPAPP_STATE_DIR": str(self.telemetry_dir / "state"),
            }
        )
        return env

    def _spawn(self, name: str) -> None:
        port = self.services[name]
        logf = (self.telemetry_dir / f"{name}.stdout.log").open("ab")
        self._procs[name] = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "uvicorn",
                f"shopapp.{name}.app:app",
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
                "--log-level",
                "warning",
                "--no-access-log",
            ],
            cwd=self.target_repo,
            env=self._env(),
            stdout=logf,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )

    def _wait_healthy(self, names: list[str], timeout: float = 30.0) -> None:
        deadline = time.monotonic() + timeout
        pending = set(names)
        while pending and time.monotonic() < deadline:
            for name in list(pending):
                proc = self._procs[name]
                if proc.poll() is not None:
                    raise RuntimeError(f"service {name} exited with code {proc.returncode}")
                try:
                    if (
                        httpx.get(f"http://127.0.0.1:{self.services[name]}/healthz", timeout=0.5).status_code
                        == 200
                    ):
                        pending.discard(name)
                except httpx.HTTPError:
                    pass
            time.sleep(0.2)
        if pending:
            raise RuntimeError(f"services not healthy after {timeout}s: {sorted(pending)}")

    def start(self) -> None:
        head = self._head()
        for name in self.services:
            self._spawn(name)
        self._wait_healthy(list(self.services))
        for name in self.services:
            self._record_deploy(name, head, initial=True)
        log.info("live environment started", extra={"services": self.services})

    def redeploy(self, name: str) -> None:
        self._kill(name)
        self._spawn(name)
        self._wait_healthy([name])
        self._record_deploy(name, self._head())

    def _head(self) -> str:
        return subprocess.run(
            ["git", "-C", str(self.target_repo), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()

    def _record_deploy(self, name: str, commit: str, initial: bool = False) -> None:
        with (self.telemetry_dir / "deployments.jsonl").open("a") as fh:
            fh.write(
                json.dumps(
                    {
                        "ts": datetime.now(UTC).isoformat(),
                        "service": name,
                        "commit": commit,
                        "initial": initial,
                    }
                )
                + "\n"
            )

    def _kill(self, name: str) -> None:
        proc = self._procs.pop(name, None)
        if proc and proc.poll() is None:
            os.killpg(proc.pid, signal.SIGTERM)
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGKILL)

    def stop(self) -> None:
        for name in list(self._procs):
            self._kill(name)
        time.sleep(0.3)


@dataclass
class LoadStats:
    sent: int = 0
    ok: int = 0
    failed: int = 0
    latencies_ms: list[float] = field(default_factory=list)

    def summary(self) -> dict:
        lat = sorted(self.latencies_ms) or [0.0]
        return {
            "sent": self.sent,
            "ok": self.ok,
            "failed": self.failed,
            "error_rate": round(self.failed / max(1, self.sent), 4),
            "p50_ms": round(lat[len(lat) // 2], 1),
            "p95_ms": round(lat[int(len(lat) * 0.95) - 1], 1),
        }


async def generate_load(base_url: str, seconds: float, rps: float, seed: int | None = None) -> LoadStats:
    """Open-loop load: requests are issued at a fixed rate regardless of response time."""
    rng = random.Random(seed)
    stats = LoadStats()
    async with httpx.AsyncClient(base_url=base_url, timeout=10.0) as client:

        async def one() -> None:
            started = time.perf_counter()
            try:
                if rng.random() < 0.55:
                    resp = await client.get("/api/products")
                else:
                    items = [
                        {"sku": rng.choice(SKUS), "qty": rng.randint(1, 3)} for _ in range(rng.randint(1, 2))
                    ]
                    resp = await client.post(
                        "/api/checkout",
                        json={
                            "customer_id": rng.randint(1, 5000),
                            "currency": rng.choice(["USD", "EUR", "INR"]),
                            "items": items,
                        },
                    )
                ok = resp.status_code < 500
            except httpx.HTTPError:
                ok = False
            stats.sent += 1
            stats.ok += ok
            stats.failed += not ok
            stats.latencies_ms.append((time.perf_counter() - started) * 1000)

        tasks: list[asyncio.Task] = []
        interval = 1.0 / rps
        start = time.perf_counter()
        n = 0
        while (elapsed := time.perf_counter() - start) < seconds:
            target = n * interval
            if target > elapsed:
                await asyncio.sleep(target - elapsed)
            tasks.append(asyncio.create_task(one()))
            n += 1
        await asyncio.gather(*tasks)
    return stats
