"""Runtime fault hooks (chaos engineering).

The platform's failure-injection engine writes a JSON document to ``SHOPAPP_FAULT_CONFIG``;
every service polls it (mtime-based) and activates matching faults. Faults produce
*symptoms* (latency, exceptions, resource pressure) - they deliberately never log a
"fault injected" marker, so investigation must work from symptoms like a real incident.

Code-level failures (faulty deployments, bad configuration) are NOT implemented here: they
are real git commits applied to the service source by the injection engine.
"""

from __future__ import annotations

import asyncio
import json
import os
import random
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass
class Fault:
    id: str
    type: str
    service: str
    params: dict[str, Any] = field(default_factory=dict)

    def fires(self) -> bool:
        return random.random() < float(self.params.get("probability", 1.0))


class FaultController:
    def __init__(self, service: str, path: str | None = None) -> None:
        self.service = service
        self.path = Path(path or os.environ.get("SHOPAPP_FAULT_CONFIG", "/nonexistent/faults.json"))
        self._mtime = -1.0
        self._faults: list[Fault] = []
        self._lock = threading.Lock()
        self._last_check = 0.0
        self._ballast: list[bytearray] = []

    def _refresh(self) -> None:
        now = time.monotonic()
        if now - self._last_check < 0.5:
            return
        self._last_check = now
        try:
            mtime = self.path.stat().st_mtime
        except FileNotFoundError:
            if self._faults:
                self._faults = []
                self._ballast.clear()
            return
        if mtime == self._mtime:
            return
        with self._lock:
            self._mtime = mtime
            try:
                doc = json.loads(self.path.read_text() or "{}")
            except json.JSONDecodeError:
                return
            self._faults = [
                Fault(id=f["id"], type=f["type"], service=f["service"], params=f.get("params", {}))
                for f in doc.get("faults", [])
                if f.get("enabled", True) and f.get("service") == self.service
            ]
            if not any(f.type == "memory_pressure" for f in self._faults):
                self._ballast.clear()

    def active(self, fault_type: str) -> Fault | None:
        self._refresh()
        for fault in self._faults:
            if fault.type == fault_type:
                return fault
        return None

    # -- request-path hooks ------------------------------------------------------------------
    async def before_request(self) -> None:
        if (f := self.active("latency")) and f.fires():
            delay = float(f.params.get("delay_ms", 500)) * random.uniform(0.8, 1.2)
            await asyncio.sleep(delay / 1000)
        if (f := self.active("hang")) and f.fires():
            await asyncio.sleep(float(f.params.get("delay_ms", 4000)) / 1000)
        if (f := self.active("cpu_spike")) and f.fires():
            _burn_cpu(float(f.params.get("burn_ms", 60)))
        if (f := self.active("memory_pressure")) and f.fires():
            chunk_mb = int(f.params.get("chunk_mb", 4))
            if len(self._ballast) * chunk_mb < int(f.params.get("max_mb", 600)):
                self._ballast.append(bytearray(chunk_mb * 1024 * 1024))
                # touch pages so RSS really grows
                for i in range(0, len(self._ballast[-1]), 4096):
                    self._ballast[-1][i] = 1
            # allocator / GC pressure grows with ballast size
            _burn_cpu(min(200.0, len(self._ballast) * 0.6))
        if (f := self.active("error_burst")) and f.fires():
            raise ConnectionResetError(f.params.get("message", "[Errno 104] Connection reset by peer"))


def _burn_cpu(ms: float) -> None:
    end = time.perf_counter() + ms / 1000
    x = 0
    while time.perf_counter() < end:
        x += 1
