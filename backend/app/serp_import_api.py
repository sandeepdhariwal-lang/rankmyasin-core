"""Authenticated endpoint for manual organic SERP imports."""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, field_validator

from app.serp_import import parse_manual_serp_import
from app.serp_normalizer import SerpContractError
from app.serp_persistence import (
    SerpImportBusy,
    SerpImportConflict,
    SerpImportScopeError,
    SerpImportUnavailable,
    persist_manual_serp_import,
)

router = APIRouter(tags=["Internal Rank Tracker"])


class ManualSerpImportRequest(BaseModel):
    email: str = Field(
        min_length=3,
        max_length=254,
        pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$",
    )
    import_payload: dict[str, Any] = Field(alias="import")

    @field_validator("email")
    @classmethod
    def clean_email(cls, value: str) -> str:
        return value.strip().lower()


@router.post("/track/import")
async def import_rank_observations(body: ManualSerpImportRequest, request: Request):
    """Validate and persist one complete, manual organic SERP import for tracked ASINs.

    The application-level bearer token is required by the router registration in
    main.py. Every target ASIN and keyword must belong to the email supplied here.
    """
    try:
        imported = parse_manual_serp_import(body.import_payload)
    except SerpContractError as exc:
        raise HTTPException(422, str(exc)) from exc

    engine = getattr(request.app.state, "engine", None)
    redis = getattr(request.app.state, "redis", None)
    if engine is None:
        raise HTTPException(503, "database is not ready")
    if redis is None:
        raise HTTPException(503, "Redis is not ready")

    try:
        result = await persist_manual_serp_import(
            engine=engine,
            redis=redis,
            email=body.email,
            imported=imported,
        )
    except SerpImportBusy as exc:
        raise HTTPException(409, str(exc)) from exc
    except SerpImportConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    except SerpImportScopeError as exc:
        raise HTTPException(404, str(exc)) from exc
    except SerpImportUnavailable as exc:
        raise HTTPException(503, str(exc)) from exc

    return JSONResponse(status_code=200 if result["duplicate"] else 201, content=result)
