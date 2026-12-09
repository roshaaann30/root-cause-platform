"""Platform test configuration: isolated SQLite database per session, no live services."""

import os
import tempfile
from pathlib import Path

_TMP = Path(tempfile.mkdtemp(prefix="rcp-test-"))
os.environ["RCP_DATABASE_URL"] = f"sqlite:///{_TMP / 'test.db'}"
os.environ.setdefault("RCP_LLM_PROVIDER", "offline")
os.environ.setdefault("MLFLOW_DISABLE_AGENT_HINT", "1")

import pytest  # noqa: E402

from rcp.config import get_settings  # noqa: E402
from rcp.db import Base, create_all, get_engine, reset_caches  # noqa: E402


@pytest.fixture(scope="session", autouse=True)
def _database():
    get_settings.cache_clear()
    reset_caches()
    create_all()
    yield
    Base.metadata.drop_all(get_engine(get_settings().database_url))


@pytest.fixture
def db():
    from rcp.db import SessionLocal
    from services.ingestion.pipeline import wipe_evidence

    s = SessionLocal()
    wipe_evidence(s)
    s.commit()
    yield s
    s.close()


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
