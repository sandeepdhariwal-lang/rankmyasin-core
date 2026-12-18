"""Internal beta API for RankMyASIN keyword rank tracking."""
from __future__ import annotations
import os
from datetime import timedelta
from typing import Literal
from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import text

from app.db import fetch_one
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
    def clean_email(cls, v: str) -> str: return v.strip().lower()
    @field_validator("keywords")
    @classmethod
    def clean_keywords(cls, values: list[str]) -> list[str]:
        out = [v.strip() for v in values if v and v.strip()]
        if len(out) != len({v.casefold() for v in out}): raise ValueError("keywords must be unique")
        if any(len(v) > 250 for v in out): raise ValueError("keyword exceeds 250 characters")
        return out

class AddKeywordsBody(BaseModel):
    email: str = Field(min_length=3, max_length=254, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
    marketplace: Market = "US"
    keywords: list[str] = Field(min_length=1, max_length=10)
    @field_validator("email")
    @classmethod
    def clean_email(cls, v: str) -> str: return v.strip().lower()
    @field_validator("keywords")
    @classmethod
    def clean_keywords(cls, values: list[str]) -> list[str]:
        out = [v.strip() for v in values if v and v.strip()]
        if len(out) != len({v.casefold() for v in out}): raise ValueError("keywords must be unique")
        if any(len(v) > 250 for v in out): raise ValueError("keyword exceeds 250 characters")
        return out

class DeleteUserBody(BaseModel):
    email: str = Field(min_length=3, max_length=254, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
    @field_validator("email")
    @classmethod
    def clean_email(cls, v: str) -> str: return v.strip().lower()

def _engine(request: Request):
    engine = getattr(request.app.state, "engine", None)
    if engine is None: raise HTTPException(503, "database is not ready")
    return engine

def _max_asins() -> int:
    try: n = int(os.getenv("INTERNAL_BETA_MAX_ASINS", "5"))
    except ValueError as exc: raise HTTPException(500, "INTERNAL_BETA_MAX_ASINS must be an integer") from exc
    if not 1 <= n <= 5: raise HTTPException(500, "INTERNAL_BETA_MAX_ASINS must be between 1 and 5")
    return n

async def _parent(conn, email: str, asin: str, marketplace: str):
    row = (await conn.execute(text("""
        SELECT u.id user_id, a.id tracked_asin_id, a.asin, a.marketplace, a.label
        FROM public.tracker_users u JOIN public.tracked_asins a ON a.user_id=u.id
        WHERE u.email=:email AND a.asin=:asin AND a.marketplace=:market
    """), {"email": email.lower(), "asin": asin.upper(), "market": marketplace})).mappings().first()
    if not row: raise HTTPException(404, "tracked ASIN not found")
    return dict(row)

@router.post("/track/start", status_code=201)
async def start_tracking(body: TrackStartBody, request: Request):
    added = 0
    async with _engine(request).begin() as conn:
        user = (await conn.execute(text("""
            INSERT INTO public.tracker_users(email) VALUES (:email)
            ON CONFLICT(email) DO UPDATE SET email=EXCLUDED.email RETURNING id
        """), {"email": body.email})).mappings().one()
        await conn.execute(text("SELECT id FROM public.tracker_users WHERE id=:id FOR UPDATE"), {"id": user["id"]})
        existing = (await conn.execute(text("""
            SELECT id FROM public.tracked_asins WHERE user_id=:u AND asin=:asin AND marketplace=:market
        """), {"u": user["id"], "asin": body.asin.upper(), "market": body.marketplace})).mappings().first()
        if existing:
            aid = existing["id"]
            if body.label is not None:
                await conn.execute(text("UPDATE public.tracked_asins SET label=:label WHERE id=:id"),
                                   {"label": body.label, "id": aid})
        else:
            count = (await conn.execute(text("SELECT count(*) FROM public.tracked_asins WHERE user_id=:u"),
                                        {"u": user["id"]})).scalar_one()
            if count >= _max_asins(): raise HTTPException(409, f"internal beta limit is {_max_asins()} ASINs per user")
            aid = (await conn.execute(text("""
                INSERT INTO public.tracked_asins(user_id, asin, marketplace, label)
                VALUES (:u, :asin, :market, :label) RETURNING id
            """), {"u": user["id"], "asin": body.asin.upper(), "market": body.marketplace,
                  "label": body.label})).scalar_one()
        if body.keywords:
            known = (await conn.execute(text("SELECT lower(keyword) FROM public.tracked_keywords WHERE tracked_asin_id=:a"),
                                        {"a": aid})).scalars().all()
            additions = [k for k in body.keywords if k.casefold() not in set(known)]
            if len(known) + len(additions) > 10: raise HTTPException(409, "maximum of 10 keywords allowed per ASIN")
            for kw in additions:
                existing_group = await fetch_one(conn, """
                    SELECT id FROM public.tracker_keyword_groups
                    WHERE user_id = :u AND lower(keyword) = lower(:kw) AND marketplace = :market
                """, u=user["id"], kw=kw, market=body.marketplace)
                if existing_group:
                    raise HTTPException(409, "this keyword already has a primary ASIN; add this ASIN as a competitor")
                group = await fetch_one(conn, """
                    INSERT INTO public.tracker_keyword_groups(
                        user_id, keyword, marketplace, search_depth, primary_tracked_asin_id
                    )
                    VALUES (:u, :kw, :market, 2, :a)
                    RETURNING id
                """, u=user["id"], kw=kw, market=body.marketplace, a=aid)
                await conn.execute(text("""
                    INSERT INTO public.tracked_keywords(
                        tracked_asin_id, keyword, marketplace, keyword_group_id, track_role
                    )
                    VALUES (:a, :kw, :market, :group_id, 'primary')
                """), {"a": aid, "kw": kw, "market": body.marketplace, "group_id": group["id"]})
                added += 1
    return {"user_id": str(user["id"]), "asin": body.asin.upper(), "marketplace": body.marketplace,
            "tracked_asin_id": str(aid), "keywords_added": added}

@router.get("/track/{asin}")
async def track_overview(asin: str, request: Request, email: str = Query(..., min_length=3, max_length=254),
                         marketplace: Market = Query("US")):
    async with _engine(request).begin() as conn:
        p = await _parent(conn, email, asin, marketplace)
        rows = (await conn.execute(text("""
            SELECT id, keyword, status, last_organic_rank, last_sponsored_rank, updated_at
            FROM public.tracked_keywords WHERE tracked_asin_id=:a ORDER BY keyword
        """), {"a": p["tracked_asin_id"]})).mappings().all()
    return {"asin": p["asin"], "marketplace": marketplace, "label": p["label"],
            "keywords": [dict(r) for r in rows], "keyword_count": len(rows)}

@router.get("/track/{asin}/kw/{slug}")
async def keyword_history(asin: str, slug: str, request: Request, email: str = Query(..., min_length=3, max_length=254),
                          marketplace: Market = Query("US"), range: Literal["7d", "14d", "30d", "all"] = Query("14d")):
    async with _engine(request).begin() as conn:
        p = await _parent(conn, email, asin, marketplace)
        kws = (await conn.execute(text("SELECT id, keyword FROM public.tracked_keywords WHERE tracked_asin_id=:a"),
                                  {"a": p["tracked_asin_id"]})).mappings().all()
        matches = [dict(k) for k in kws if keyword_slug(k["keyword"]) == slug]
        if not matches: raise HTTPException(404, "keyword not found")
        if len(matches) > 1: raise HTTPException(409, "keyword slug collision; use a unique keyword")
        kw = matches[0]
        rows = (await conn.execute(text("""
            SELECT s.captured_date, s.organic_rank, s.sponsored_rank, s.source_type,
                   b.source_reference, b.search_location, b.language_code, b.device, b.captured_at
            FROM public.public_serp_snapshots s
            LEFT JOIN public.serp_import_batches b ON b.id = s.import_batch_id
            WHERE lower(s.keyword)=lower(:kw) AND s.marketplace=:market AND s.asin=:asin
              AND s.source_type IN ('manual_import', 'authorized_provider')
            ORDER BY s.captured_date
        """), {"kw": kw["keyword"], "market": marketplace, "asin": asin.upper()})).mappings().all()
        classification = classify_keyword(rows)
        if rows:
            latest = rows[-1]
            await conn.execute(text("""
                UPDATE public.tracked_keywords SET status=:status, last_organic_rank=:organic,
                    last_sponsored_rank=:sponsored WHERE id=:id
            """), {"status": classification["status"], "organic": latest["organic_rank"],
                  "sponsored": latest["sponsored_rank"], "id": kw["id"]})
        n = {"7d": 7, "14d": 14, "30d": 30}.get(range)
        selected = rows if n is None else [r for r in rows if r["captured_date"] >= rows[-1]["captured_date"] - timedelta(days=n-1)] if rows else []
    return {"asin": asin.upper(), "marketplace": marketplace, "keyword": kw["keyword"],
            "current_status": classification["status"], "classification_preview": classification,
            "range": range, "snapshots": [dict(r) for r in selected]}

@router.post("/track/{asin}/keywords", status_code=201)
async def add_keywords(asin: str, body: AddKeywordsBody, request: Request):
    async with _engine(request).begin() as conn:
        p = await _parent(conn, body.email, asin, body.marketplace)
        known = (await conn.execute(text("SELECT lower(keyword) FROM public.tracked_keywords WHERE tracked_asin_id=:a"),
                                    {"a": p["tracked_asin_id"]})).scalars().all()
        additions = [k for k in body.keywords if k.casefold() not in set(known)]
        if len(known) + len(additions) > 10: raise HTTPException(409, "maximum of 10 keywords allowed per ASIN")
        for kw in additions:
            existing_group = await fetch_one(conn, """
                SELECT id FROM public.tracker_keyword_groups
                WHERE user_id = :u AND lower(keyword) = lower(:kw) AND marketplace = :market
            """, u=p["user_id"], kw=kw, market=body.marketplace)
            if existing_group:
                raise HTTPException(409, "this keyword already has a primary ASIN; add this ASIN as a competitor")
            group = await fetch_one(conn, """
                INSERT INTO public.tracker_keyword_groups(
                    user_id, keyword, marketplace, search_depth, primary_tracked_asin_id
                )
                VALUES (:u, :kw, :market, 2, :a)
                RETURNING id
            """, u=p["user_id"], kw=kw, market=body.marketplace, a=p["tracked_asin_id"])
            await conn.execute(text("""
                INSERT INTO public.tracked_keywords(
                    tracked_asin_id, keyword, marketplace, keyword_group_id, track_role
                )
                VALUES (:a, :kw, :market, :group_id, 'primary')
            """), {"a": p["tracked_asin_id"], "kw": kw, "market": body.marketplace, "group_id": group["id"]})
    return {"asin": asin.upper(), "keywords_added": len(additions), "keyword_count": len(known)+len(additions)}

@router.delete("/track/user")
async def delete_tracker_user(body: DeleteUserBody, request: Request):
    async with _engine(request).begin() as conn:
        deleted = (await conn.execute(text("DELETE FROM public.tracker_users WHERE email=:email RETURNING id"),
                                      {"email": body.email})).scalar_one_or_none()
    if deleted is None: raise HTTPException(404, "tracker user not found")
    return {"deleted": True, "user_id": str(deleted),
            "note": "User ASINs and keywords were cascade-deleted; shared public SERP snapshots were retained."}
