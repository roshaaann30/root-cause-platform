"""Environment-based configuration for every platform component."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

REPO_ROOT = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="RCP_", env_file=".env", extra="ignore")

    # --- storage -------------------------------------------------------------------------------
    database_url: str = Field(
        # no password in the default: set RCP_DATABASE_URL (or use local peer/trust auth in development)
        default="postgresql+psycopg://rcp@localhost:5432/rcp",
        description="SQLAlchemy URL. SQLite URLs are supported for tests.",
    )
    data_dir: Path = REPO_ROOT / "data"

    # --- live environment ----------------------------------------------------------------------
    target_repo: Path = REPO_ROOT / "data" / "target_repo"
    telemetry_dir: Path = REPO_ROOT / "data" / "telemetry"
    fault_config_path: Path = REPO_ROOT / "data" / "runtime" / "faults.json"
    service_base_port: int = 8101

    # --- detection / localization ----------------------------------------------------------------
    window_seconds: int = 5
    model_dir: Path = REPO_ROOT / "ml" / "experiments" / "artifacts"
    results_dir: Path = REPO_ROOT / "ml" / "experiments" / "results"
    # Primary learned ranker. MLP is the default: in a controlled 5-seed comparison GraphSAGE/GAT gave no
    # significant accuracy gain at 4-5x the inference cost (docs/ML_MODEL_COMPARISON.md). The GNNs live in
    # ml/experiments/gnn.py; they can still be selected here for experiments, never by default.
    localization_model: Literal["mlp", "graphsage", "gat"] = "mlp"

    # --- LLM -----------------------------------------------------------------------------------
    llm_provider: Literal["offline", "anthropic", "openai"] = "offline"
    llm_model: str = "claude-sonnet-5-5"
    anthropic_api_key: SecretStr | None = None
    openai_api_key: SecretStr | None = None
    openai_base_url: str = "https://api.openai.com/v1"
    agent_max_tool_calls: int = 24
    agent_max_patch_iterations: int = 3

    # --- sandbox -------------------------------------------------------------------------------
    sandbox_backend: Literal["auto", "docker", "namespace"] = "auto"
    sandbox_docker_image: str = "rcp-sandbox:latest"
    sandbox_timeout_seconds: int = 180
    sandbox_memory_mb: int = 1536
    sandbox_cpu_seconds: int = 240
    sandbox_allow_weak_isolation: bool = False
    sandbox_root: Path = Path("/var/tmp/rcp-sandbox")
    # Additional host directories masked with tmpfs inside the sandbox (containers add the data volume
    # and the platform source, e.g. ["/var/lib/rcp", "/telemetry", "/app"]).
    sandbox_extra_hidden_dirs: list[str] = []  # disposable workspaces; must be owned by the worker user
    # Interpreter used to run the target repository's tests. Default: the platform's own interpreter.
    # It is invoked by absolute path (never resolved through PATH) and validated before every run.
    sandbox_python: Path | None = None
    sandbox_required_modules: list[str] = [
        "pytest",
        "fastapi",
        "httpx",
        "anyio",
        "psutil",
        "prometheus_client",
        "opentelemetry.sdk",
    ]

    # --- job queue / workers --------------------------------------------------------------------
    worker_lease_seconds: float = 120.0  # heartbeats every lease/3; an expired lease means the worker died
    job_max_attempts: int = 3
    embedded_worker: bool = False  # dev only: run a worker thread inside the API process

    # --- telemetry retention (PostgreSQL daily partitions of logs / spans) -----------------------
    telemetry_retention_days: int = 30
    partition_days_ahead: int = 3
    partition_maintenance_interval_s: float = 3600.0

    # --- API -----------------------------------------------------------------------------------
    api_cors_origins: list[str] = ["http://localhost:5173", "http://localhost:8080"]
    auth_token_ttl_minutes: int = 480
    auth_cookie_name: str = "rcp_session"
    # Secure cookies are sent only over HTTPS (browsers also accept them on http://localhost).
    auth_cookie_secure: bool = True
    log_level: str = "INFO"


@lru_cache
def get_settings() -> Settings:
    return Settings()
