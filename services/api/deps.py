from __future__ import annotations

from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor

from sqlalchemy.orm import Session

from rcp.db import SessionLocal

# investigations / verifications run off the request path
executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="rcp-worker")


def get_db() -> Iterator[Session]:
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()
