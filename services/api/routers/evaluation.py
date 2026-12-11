"""Offline evaluation results and the service catalogue."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from rcp.models import (
    Service,
)
from services.api.auth import current_user
from services.api.deps import get_db
from services.api.pagination import PageParams, page_params, paginate
from services.api.routers.overview import load_results

router = APIRouter(dependencies=[Depends(current_user)])


# ----------------------------------------------------------------------- evaluation --
@router.get("/api/evaluation")
def evaluation() -> dict[str, Any]:
    results = load_results()
    if not results:
        raise HTTPException(404, "no experiment results yet: run `make experiments`")
    return results


@router.get("/api/services")
def list_services(response: Response, page: PageParams = Depends(page_params), db: Session = Depends(get_db)):
    rows = paginate(
        select(Service),
        [(Service.name, False)],
        page,
        lambda st: db.scalars(st).all(),
        lambda s: [s.name],
        response,
    )
    return [{"name": s.name, "kind": s.kind, "source_path": s.source_path} for s in rows]
