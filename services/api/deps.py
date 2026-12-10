from __future__ import annotations

from collections.abc import Iterator

from sqlalchemy.orm import Session

from rcp.db import SessionLocal


def get_db() -> Iterator[Session]:
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()
