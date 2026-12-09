"""Service configuration loaded from ``config/services.json`` (version-controlled)."""

from __future__ import annotations

import json
import os
from functools import lru_cache
from pathlib import Path
from typing import Any

CONFIG_PATH = Path(__file__).resolve().parents[2] / "config" / "services.json"


@lru_cache
def load_config(path: str | None = None) -> dict[str, Any]:
    cfg_path = Path(path or os.environ.get("SHOPAPP_CONFIG", CONFIG_PATH))
    return json.loads(cfg_path.read_text())


def service_config(name: str) -> dict[str, Any]:
    return dict(load_config()["services"][name])


def service_url(name: str) -> str:
    env = os.environ.get(f"SHOPAPP_URL_{name.upper().replace('-', '_')}")
    if env:
        return env.rstrip("/")
    return f"http://127.0.0.1:{service_config(name)['port']}"
