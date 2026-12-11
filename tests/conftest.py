"""Platform test configuration.

Database backends
-----------------
* **PostgreSQL** (CI and the default whenever ``RCP_TEST_DATABASE_URL`` is set): a fresh, uniquely
  named database is created for the session, the **production Alembic migrations** are applied to it
  (not ``create_all``), and it is dropped afterwards. ``RCP_TEST_DATABASE_URL`` must point at a
  server where the user may ``CREATE DATABASE``, e.g.
  ``postgresql+psycopg://rcp:rcp@localhost:5432/postgres``.
* **SQLite** fallback for quick local unit runs. Tests marked ``@pytest.mark.postgres`` are then
  skipped *with a visible reason*. Setting ``RCP_REQUIRE_POSTGRES=1`` (CI does) turns a missing
  PostgreSQL into a hard error, so PostgreSQL tests can never be skipped silently.

Models are trained nowhere in the test suite: ``RCP_MODEL_DIR`` points at an empty directory so
detection uses uncalibrated defaults and tests do not depend on local artifacts.
"""

from __future__ import annotations

import os
import tempfile
import uuid
from pathlib import Path

_TMP = Path(tempfile.mkdtemp(prefix="rcp-test-"))
os.environ.setdefault("RCP_LLM_PROVIDER", "offline")
os.environ.setdefault("MLFLOW_DISABLE_AGENT_HINT", "1")
os.environ["RCP_MODEL_DIR"] = str(_TMP / "no-models")
os.environ["RCP_AUTH_COOKIE_SECURE"] = "false"  # TestClient talks plain http://testserver

_PG_ADMIN_URL = os.environ.get("RCP_TEST_DATABASE_URL")
_PG_DB = f"rcp_test_{uuid.uuid4().hex[:10]}"
if _PG_ADMIN_URL:
    _base, _, _ = _PG_ADMIN_URL.rpartition("/")
    os.environ["RCP_DATABASE_URL"] = f"{_base}/{_PG_DB}"
else:
    os.environ["RCP_DATABASE_URL"] = f"sqlite:///{_TMP / 'test.db'}"

import pytest  # noqa: E402
from sqlalchemy import create_engine, text  # noqa: E402

from rcp.config import REPO_ROOT, get_settings  # noqa: E402
from rcp.db import Base, create_all, get_engine, reset_caches  # noqa: E402
from tests.helpers import bearer  # noqa: E402

USING_POSTGRES = bool(_PG_ADMIN_URL)


def pytest_configure(config):
    config.addinivalue_line("markers", "postgres: requires PostgreSQL (skipped with a reason on SQLite)")
    if os.environ.get("RCP_REQUIRE_POSTGRES") == "1" and not USING_POSTGRES:
        raise pytest.UsageError("RCP_REQUIRE_POSTGRES=1 but RCP_TEST_DATABASE_URL is not set")


def pytest_collection_modifyitems(config, items):
    if USING_POSTGRES:
        return
    skip = pytest.mark.skip(reason="PostgreSQL-only test: set RCP_TEST_DATABASE_URL to run it")
    for item in items:
        if "postgres" in item.keywords:
            item.add_marker(skip)


def _admin_exec(sql: str) -> None:
    eng = create_engine(_PG_ADMIN_URL, isolation_level="AUTOCOMMIT")  # type: ignore[arg-type]
    with eng.connect() as c:
        c.execute(text(sql))
    eng.dispose()


def _migrate() -> None:
    from alembic.config import Config

    from alembic import command

    cfg = Config(str(REPO_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(REPO_ROOT / "alembic"))
    command.upgrade(cfg, "head")


@pytest.fixture(scope="session", autouse=True)
def _database():
    get_settings.cache_clear()
    reset_caches()
    if USING_POSTGRES:
        _admin_exec(f'CREATE DATABASE "{_PG_DB}"')
        _migrate()
    else:
        create_all()
    yield
    get_engine(get_settings().database_url).dispose()
    if USING_POSTGRES:
        reset_caches()
        _admin_exec(f'DROP DATABASE IF EXISTS "{_PG_DB}" WITH (FORCE)')
    else:
        Base.metadata.drop_all(get_engine(get_settings().database_url))


@pytest.fixture
def db():
    from rcp.db import SessionLocal
    from services.ingestion.pipeline import wipe_evidence

    s = SessionLocal()
    wipe_evidence(s, actor="test-fixture")
    s.commit()
    yield s
    s.rollback()
    s.close()


@pytest.fixture
def users(db):
    """One account per role. Passwords are random per test session (no static credentials)."""
    import secrets

    from sqlalchemy import delete, select

    from rcp.models import LoginThrottle, User
    from rcp.security import create_user

    db.execute(delete(LoginThrottle))  # throttle state must not leak between tests
    out = {}
    for role in ("viewer", "reviewer", "admin"):
        name = f"t-{role}"
        pw = secrets.token_urlsafe(18)
        existing = db.scalar(select(User).where(User.username == name))
        if existing is None:
            create_user(db, name, pw, role)
        else:  # reset credentials for this test
            from rcp.security import hash_password

            existing.password_hash, existing.is_active, existing.role = hash_password(pw), True, role
        out[role] = (name, pw)
    db.commit()
    return out


@pytest.fixture
def client():
    from fastapi.testclient import TestClient

    from services.api.main import app

    return TestClient(app)


@pytest.fixture
def auth(client, users):
    """auth['reviewer'] -> Authorization header for that role."""
    return {role: bearer(client, creds) for role, creds in users.items()}


@pytest.fixture
def tmp_repo(tmp_path):
    """A bootstrapped shopapp target repository with the faulty payments deploy at HEAD."""
    from services.injection.scenarios import SCENARIOS
    from services.injection.target_repo import bootstrap, commit_all

    repo = tmp_path / "repo"
    bootstrap(repo)
    good = SCENARIOS["payments-bad-deploy"]
    good.edit(repo)
    bad_commit = commit_all(repo, good.commit_message, good.commit_author)
    return repo, bad_commit
