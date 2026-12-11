"""Keyset pagination for list endpoints.

Why keyset and not OFFSET: ``OFFSET n`` makes the database walk and discard ``n`` rows, so page k costs
O(k * page size), and rows inserted while a client pages shift everything (duplicates or gaps). A keyset
cursor ("rows strictly after this sort key") is answered from the index in O(page size) and is stable
under inserts. The sort key always ends with the primary key, so ties (e.g. equal ``started_at``) are
broken deterministically.

Wire format: the body stays a JSON list (existing clients keep working and simply get the first page);
the opaque cursor for the next page is in the ``X-Next-Cursor`` response header, absent on the last page.
"""

from __future__ import annotations

import base64
import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from fastapi import HTTPException, Query, Response
from sqlalchemy import Select, and_, or_
from sqlalchemy.orm import InstrumentedAttribute

DEFAULT_LIMIT = 50
MAX_LIMIT = 200


@dataclass(frozen=True)
class PageParams:
    limit: int
    after: list[Any] | None


def page_params(
    limit: int = Query(DEFAULT_LIMIT, ge=1, le=MAX_LIMIT),
    cursor: str | None = Query(None, max_length=512),
) -> PageParams:
    return PageParams(limit, decode(cursor) if cursor else None)


def encode(values: Sequence[Any]) -> str:
    raw = json.dumps([{"t": v.isoformat()} if isinstance(v, datetime) else v for v in values])
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def decode(cursor: str) -> list[Any]:
    try:
        raw = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
        if not isinstance(raw, list):
            raise ValueError
        return [datetime.fromisoformat(v["t"]) if isinstance(v, dict) else v for v in raw]
    except (ValueError, TypeError, KeyError) as exc:
        raise HTTPException(400, "invalid cursor") from exc


def _after(keys: Sequence[tuple[InstrumentedAttribute[Any], bool]], values: list[Any]):  # type: ignore[no-untyped-def]
    """WHERE clause for "strictly after ``values``" in the order given by ``keys`` (column, descending).
    Expanded lexicographic form, so mixed directions work and every comparison can use an index."""
    clauses = []
    for i, (col, desc) in enumerate(keys):
        eq = [k == v for (k, _), v in zip(keys[:i], values[:i], strict=True)]
        clauses.append(and_(*eq, col < values[i] if desc else col > values[i]))
    return or_(*clauses)


def paginate[T](
    stmt: Select[Any],
    keys: Sequence[tuple[InstrumentedAttribute[Any], bool]],
    page: PageParams,
    run: Callable[[Select[Any]], Sequence[T]],
    key_of: Callable[[T], Sequence[Any]],
    response: Response,
) -> list[T]:
    if page.after is not None:
        if len(page.after) != len(keys):
            raise HTTPException(400, "invalid cursor")
        stmt = stmt.where(_after(keys, page.after))
    stmt = stmt.order_by(*[c.desc() if d else c.asc() for c, d in keys]).limit(page.limit + 1)
    rows = list(run(stmt))
    if len(rows) > page.limit:
        rows = rows[: page.limit]
        response.headers["X-Next-Cursor"] = encode(key_of(rows[-1]))
    return rows
