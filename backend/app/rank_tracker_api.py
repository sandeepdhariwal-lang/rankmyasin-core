"""Internal-only API for the Phase 1 rank tracker."""
from __future__ import annotations

import os
from datetime import timedelta
from typing import Literal

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import text

from app.rank_tracker import classify_keyword, keyword_slug

router = APIRouter(tags=["Internal Rank Tracker"])
Market = Literal["US", "UK", "DE", "AU"]


class TrackStartBody(BaseModel):
    email: str = Field(min_length=3, max_length=254, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
    asin: str = Field(pattern=r"^[A-Za-z0-9]{10}$")
    marketplace: Market = "US"
    label: str | None = Field(default=None, max_length=120)
    keywords: list[str] = Field(default_factory=list, max_length=10)

    @field_validator("email")
    @classmethod
    def normalize_email(cls, value: str) -> str:
        return value.strip().lower()

    @field_validator("keywords")
    @classmethod
    def clean_keywords(cls, values: list[str]) -> list[str]:
        cleaned = [v.strip() for v in values if v and v.strip()]
        if len(cleaned) != len({v.casefold() for v in cleaned}):
            raise ValueError("keywords must be unique (case-insensitive)")
        if any(len(v) > 250 for v in cleaned):
            raise ValueError("keyword exceeds 250 characters")
        return cleaned


class AddKeywordsBody(BaseModel):
    email: str = Field(min_length=3, max_length=254, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
    marketplace: Market = "US"
    keywords: list[str] = Field(min_length=1, max_length=10)

    @field_validator("email")
    @classmethod
    def normalize_email(cls, value: str) -> str:
        return value.strip().lower()

    @field_validator("keywords")
    @classmethod
    def clean_keywords(cls, values: list[str]) -> list[str]:
        cleaned = [v.strip() for v in values if v and v.strip()]
        if len(cleaned) != len({v.casefold() for v in cleaned}):
            raise ValueError("keywords must be unique (case-insensitive)")
        if any(len(v) > 250 for v in cleaned):
            raise ValueError("keyword exceeds 250 characters")
        return cleaned


class DeleteUserBody(BaseModel):
    email: str = Field(min_length=3, max_length=254, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

    @field_validator("email")
    @classmethod
    def normalize_email(cls, value: str) -> str:
        return value.strip().lower()


def _engine(request: Request):
    engine = getattr(request.app.state, "engine", None)
    if engine is None:
        raise HTTPException(503, "database is not ready")
    return engine


def _max_asins() -> int:
    try:
        value = int(os.getenv("INTERNAL_BETA_MAX_ASINS", "5"))
    except ValueError as exc:
        raise HTTPException(500, "INTERNAL_BETA_MAX_ASINS must be an integer") from exc
    if not 1 <= value <= 5:
        raise HTTPException(500, "INTERNAL_BETA_MAX_ASINS must be between 1 and 5")
    return value


async def _user_asin(conn, email: str, asin: str, marketplace: str):
    row = (await conn.execute(text("""
        SELECT u.id AS user_id, a.id AS tracked_asin_id, a.asin, a.marketplace, a.label
        FROM public.tracker_users u
        JOIN public.tracked_asins a ON a.user_id=u.id
        WHERE u.email=:email AND a.asin=:asin AND a.marketplace=:marketplace
    """), {"email": email.lower(), "asin": asin.upper(), "marketplace": marketplace})).mappings().first()
    if not row:
        raise HTTPException(404, "tracked ASIN not found")
    return dict(row)


@router.post("/track/start", status_code=201)
async def start_tracking(body: TrackStartBody, request: Request):
    keywords_added = 0
    async with _engine(request).begin() as conn:
        user = (await conn.execute(text("""
            INSERT INTO public.tracker_users(email) VALUES (:email)
            ON CONFLICT (email) DO UPDATE SET email=EXCLUDED.email RETURNING id
        """), {"email": body.email})).mappings().one()
        await conn.execute(text("SELECT id FROM public.tracker_users WHERE id=:u FOR UPDATE"), {"u": user["id"]})
        existing = (await conn.execute(text("""
            SELECT id FROM public.tracked_asins
            WHERE user_id=:u AND asin=:asin AND marketplace=:market
        """), {"u": user["id"], "asin": body.asin.upper(), "market": body.marketplace})).mappings().first()
        if existing:
            asin_id = existing["id"]
            if body.label is not None:
                await conn.execute(text("UPDATE public.tracked_asins SET label=:label WHERE id=:id"),
                                   {"label": body.label, "id": asin_id})
        else:
            count = (await conn.execute(text("SELECT count(*) FROM public.tracked_asins WHERE user_id=:u"),
                                        {"u": user["id"]})).scalar_one()
            if count >= _max_asins():
                raise HTTPException(409, f"internal beta limit is {_max_asins()} ASINs per user")
            asin_id = (await conn.execute(text("""
                INSERT INTO public.tracked_asins(user_id, asin, marketplace, label)
                VALUES (:u, :asin, :market, :label) RETURNING id
            """), {"u": user["id"], "asin": body.asin.upper(),
                  "market": body.marketplace, "label": body.label})).scalar_one()
        if body.keywords:
            known = (await conn.execute(text("""
                SELECT lower(keyword) FROM public.tracked_keywords WHERE tracked_asin_id=:a
            """), {"a": asin_id})).scalars().all()
            additions = [k for k in body.keywords if k.casefold() not in set(known)]
            if len(known) + len(additions) > 10:
                raise HTTPException(409, "maximum of 10 keywords allowed per ASIN")
            for keyword in additions:
                await conn.execute(text("""
                    INSERT INTO public.tracked_keywords(tracked_asin_id, keyword, marketplace)
                    VALUES (:a, :keyword, :market)
                """), {"a": asin_id, "keyword": keyword, "market": body.marketplace})
                keywords_added += 1
    return {"user_id": str(user["id"]), "asin": body.asin.upper(), "marketplace": body.marketplace,
            "tracked_asin_id": str(asin_id), "keywords_added": keywords_added}


@router.get("/track/{asin}")
async def track_overview(asin: str, request: Request,
                         email: str = Query(..., min_length=3, max_length=254),
                         marketplace: Market = Query("US")):
    async with _engine(request).begin() as conn:
        parent = await _user_asin(conn, email, asin, marketplace)
        rows = (await conn.execute(text("""
            SELECT id, keyword, status, last_organic_rank, last_sponsored_rank, updated_at
            FROM public.tracked_keywords WHERE tracked_asin_id=:a ORDER BY keyword
        """), {"a": parent["tracked_asin_id"]})).mappings().all()
    return {"asin": parent["asin"], "marketplace": marketplace, "label": parent["label"],
            "keywords": [dict(r) for r in rows], "keyword_count": len(rows)}


@router.get("/track/{asin}/kw/{slug}")
async def keyword_history(asin: str, slug: str, request: Request,
                          email: str = Query(..., min_length=3, max_length=254),
                          marketplace: Market = Query("US"),
                          range: Literal["7d", "14d", "30d", "all"] = Query("14d")):
    async with _engine(request).begin() as conn:
        parent = await _user_asin(conn, email, asin, marketplace)
        candidates = (await conn.execute(text("""
            SELECT id, keyword FROM public.tracked_keywords WHERE tracked_asin_id=:a
        """), {"a": parent["tracked_asin_id"]})).mappings().all()
        matches = [dict(r) for r in candidates if keyword_slug(r["keyword"]) == slug]
        if not matches:
            raise HTTPException(404, "keyword not found")
        if len(matches) > 1:
            raise HTTPException(409, "keyword slug collision; use a unique keyword")
        keyword = matches[0]
        history_all = (await conn.execute(text("""
            SELECT captured_date, organic_rank, sponsored_rank
            FROM public.public_serp_snapshots
            WHERE keyword=:keyword AND marketplace=:market AND asin=:asin
            ORDER BY captured_date
        """), {"keyword": keyword["keyword"], "market": marketplace, "asin": asin.upper()})).mappings().all()
        result = classify_keyword(history_all)
        if history_all:
            latest = history_all[-1]
            await conn.execute(text("""
                UPDATE public.tracked_keywords
                SET status=:status, last_organic_rank=:organic, last_sponsored_rank=:sponsored
                WHERE id=:id
            """), {"status": result["status"], "organic": latest["organic_rank"],
                  "sponsored": latest["sponsored_rank"], "id": keyword["id"]})
        days = {"7d": 7, "14d": 14, "30d": 30}.get(range)
        history = history_all if days is None else [
            r for r in history_all
            if r["captured_date"] >= history_all[-1]["captured_date"] - timedelta(days=days - 1)
        ] if history_all else []
    return {"asin": asin.upper(), "marketplace": marketplace, "keyword": keyword["keyword"],
            "current_status": result["status"], "classification_preview": result,
            "range": range, "snapshots": [dict(r) for r in history]}


@router.post("/track/{asin}/keywords", status_code=201)
async def add_keywords(asin: str, body: AddKeywordsBody, request: Request):
    async with _engine(request).begin() as conn:
        parent = await _user_asin(conn, body.email, asin, body.marketplace)
        known = (await conn.execute(text("""
            SELECT lower(keyword) FROM public.tracked_keywords WHERE tracked_asin_id=:a
        """), {"a": parent["tracked_asin_id"]})).scalars().all()
        additions = [k for k in body.keywords if k.casefold() not in set(known)]
        if len(known) + len(additions) > 10:
            raise HTTPException(409, "maximum of 10 keywords allowed per ASIN")
        for keyword in additions:
            await conn.execute(text("""
                INSERT INTO public.tracked_keywords(tracked_asin_id, keyword, marketplace)
                VALUES (:a, :keyword, :market)
            """), {"a": parent["tracked_asin_id"], "keyword": keyword, "market": body.marketplace})
    return {"asin": asin.upper(), "keywords_added": len(additions),
            "keyword_count": len(known) + len(additions)}


@router.delete("/track/user")
async def delete_tracker_user(body: DeleteUserBody, request: Request):
    async with _engine(request).begin() as conn:
        deleted = (await conn.execute(text("""
            DELETE FROM public.tracker_users WHERE email=:email RETURNING id
        """), {"email": body.email})).scalar_one_or_none()
    if deleted is None:
        raise HTTPException(404, "tracker user not found")
    return {"deleted": True, "user_id": str(deleted),
            "note": "User ASINs and keywords were cascade-deleted; shared public SERP snapshots were retained."}
