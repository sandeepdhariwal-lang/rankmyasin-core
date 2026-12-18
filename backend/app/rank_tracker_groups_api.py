"""Keyword-group API used by the Cloudflare presentation layer.

All ownership is resolved from the verified account email supplied by the
trusted Worker. The Worker must never forward a browser-supplied email.
"""
from __future__ import annotations

import os
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import text

from app.db import fetch_all, fetch_one

router = APIRouter(prefix="/track/groups", tags=["Internal Rank Tracker"])
Market = Literal["US", "UK", "DE", "AU"]


class KeywordGroupCreateBody(BaseModel):
    email: str = Field(min_length=3, max_length=254, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
    asin: str = Field(pattern=r"^[A-Za-z0-9]{10}$")
    keyword: str = Field(min_length=1, max_length=250)
    marketplace: Market = "US"
    search_depth: Literal[2] = 2
    label: str | None = Field(default=None, max_length=120)

    @field_validator("email")
    @classmethod
    def clean_email(cls, value: str) -> str:
        return value.strip().lower()

    @field_validator("asin")
    @classmethod
    def clean_asin(cls, value: str) -> str:
        return value.strip().upper()

    @field_validator("keyword")
    @classmethod
    def clean_keyword(cls, value: str) -> str:
        return value.strip()


class KeywordGroupCompetitorBody(BaseModel):
    email: str = Field(min_length=3, max_length=254, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
    asin: str = Field(pattern=r"^[A-Za-z0-9]{10}$")
    label: str | None = Field(default=None, max_length=120)

    @field_validator("email")
    @classmethod
    def clean_email(cls, value: str) -> str:
        return value.strip().lower()

    @field_validator("asin")
    @classmethod
    def clean_asin(cls, value: str) -> str:
        return value.strip().upper()


def _marketplace_filter(marketplace: Market | None) -> tuple[str, dict[str, str]]:
    """Build an optional predicate without binding an untyped NULL parameter."""
    if marketplace is None:
        return "", {}
    return "AND g.marketplace = :marketplace", {"marketplace": marketplace}


def _engine(request: Request):
    engine = getattr(request.app.state, "engine", None)
    if engine is None:
        raise HTTPException(503, "database is not ready")
    return engine


def _max_asins() -> int:
    try:
        count = int(os.getenv("INTERNAL_BETA_MAX_ASINS", "5"))
    except ValueError as exc:
        raise HTTPException(500, "INTERNAL_BETA_MAX_ASINS must be an integer") from exc
    if not 1 <= count <= 5:
        raise HTTPException(500, "INTERNAL_BETA_MAX_ASINS must be between 1 and 5")
    return count


async def _owned_group(conn, group_id: UUID, email: str):
    row = await fetch_one(conn, """
        SELECT g.id, g.user_id, g.keyword, g.marketplace, g.search_depth,
               g.primary_tracked_asin_id, g.created_at,
               ta.asin AS primary_asin, ta.label AS primary_label
        FROM public.tracker_keyword_groups g
        JOIN public.tracker_users u ON u.id = g.user_id
        JOIN public.tracked_asins ta ON ta.id = g.primary_tracked_asin_id
        WHERE g.id = :group_id AND u.email = :email
    """, group_id=group_id, email=email.strip().lower())
    if not row:
        raise HTTPException(404, "keyword group not found")
    return dict(row)


@router.get("")
async def list_keyword_groups(
    request: Request,
    email: str = Query(..., min_length=3, max_length=254),
    marketplace: Market | None = Query(None),
):
    """List the caller's primary keyword trackers and latest dual-rank readings."""
    marketplace_clause, marketplace_params = _marketplace_filter(marketplace)
    async with _engine(request).begin() as conn:
        rows = await fetch_all(conn, f"""
            SELECT
                g.id::text AS id,
                p.id::text AS primary_keyword_id,
                g.primary_tracked_asin_id::text AS primary_tracked_asin_id,
                primary_asin.asin,
                g.keyword,
                g.marketplace,
                g.search_depth,
                g.created_at,
                (SELECT GREATEST(COUNT(*) - 1, 0)::integer
                   FROM public.tracked_keywords member
                  WHERE member.keyword_group_id = g.id) AS competitor_count,
                p.status AS keyword_status,
                latest.organic_rank AS latest_rank,
                latest.sponsored_rank AS latest_sponsored_rank,
                CASE
                    WHEN latest.id IS NULL THEN NULL
                    WHEN latest.organic_rank IS NULL THEN 'not_found'
                    ELSE 'found'
                END AS latest_status,
                previous.organic_rank AS previous_rank,
                previous.sponsored_rank AS previous_sponsored_rank
            FROM public.tracker_users u
            JOIN public.tracker_keyword_groups g ON g.user_id = u.id
            JOIN public.tracked_asins primary_asin ON primary_asin.id = g.primary_tracked_asin_id
            JOIN public.tracked_keywords p
              ON p.keyword_group_id = g.id AND p.track_role = 'primary'
            LEFT JOIN LATERAL (
                SELECT s.id, s.organic_rank, s.sponsored_rank
                FROM public.public_serp_snapshots s
                WHERE lower(s.keyword) = lower(g.keyword)
                  AND s.marketplace = g.marketplace
                  AND s.asin = primary_asin.asin
                  AND s.source_type IN ('manual_import', 'authorized_provider')
                ORDER BY s.captured_date DESC, s.id DESC
                LIMIT 1
            ) latest ON TRUE
            LEFT JOIN LATERAL (
                SELECT s.organic_rank, s.sponsored_rank
                FROM public.public_serp_snapshots s
                WHERE lower(s.keyword) = lower(g.keyword)
                  AND s.marketplace = g.marketplace
                  AND s.asin = primary_asin.asin
                  AND s.source_type IN ('manual_import', 'authorized_provider')
                ORDER BY s.captured_date DESC, s.id DESC
                OFFSET 1 LIMIT 1
            ) previous ON TRUE
            WHERE u.email = :email
              {marketplace_clause}
            ORDER BY g.created_at DESC
        """, email=email.strip().lower(), **marketplace_params)
    return {"tracks": [dict(row) for row in rows]}


@router.post("", status_code=201)
async def create_keyword_group(body: KeywordGroupCreateBody, request: Request):
    """Create one primary ASIN/keyword group. Competitors are added separately."""
    async with _engine(request).begin() as conn:
        user = await fetch_one(conn, """
            INSERT INTO public.tracker_users(email)
            VALUES (:email)
            ON CONFLICT(email) DO UPDATE SET email = EXCLUDED.email
            RETURNING id
        """, email=body.email)
        user_id = user["id"]
        await conn.execute(
            text("SELECT id FROM public.tracker_users WHERE id = :user_id FOR UPDATE"),
            {"user_id": user_id},
        )

        existing_group = await fetch_one(conn, """
            SELECT id
            FROM public.tracker_keyword_groups
            WHERE user_id = :user_id
              AND lower(keyword) = lower(:keyword)
              AND marketplace = :marketplace
        """, user_id=user_id, keyword=body.keyword, marketplace=body.marketplace)
        if existing_group:
            raise HTTPException(409, "this keyword is already tracked for this marketplace")

        tracked_asin = await fetch_one(conn, """
            SELECT id FROM public.tracked_asins
            WHERE user_id = :user_id AND asin = :asin AND marketplace = :marketplace
        """, user_id=user_id, asin=body.asin, marketplace=body.marketplace)
        if tracked_asin:
            tracked_asin_id = tracked_asin["id"]
            if body.label is not None:
                await conn.execute(text("""
                    UPDATE public.tracked_asins SET label = :label WHERE id = :id
                """), {"label": body.label, "id": tracked_asin_id})
        else:
            asin_count = await fetch_one(conn, """
                SELECT count(*)::integer AS n FROM public.tracked_asins WHERE user_id = :user_id
            """, user_id=user_id)
            if int(asin_count["n"]) >= _max_asins():
                raise HTTPException(409, f"internal beta limit is {_max_asins()} ASINs per user")
            tracked_asin_id = (await fetch_one(conn, """
                INSERT INTO public.tracked_asins(user_id, asin, marketplace, label)
                VALUES (:user_id, :asin, :marketplace, :label)
                RETURNING id
            """, user_id=user_id, asin=body.asin, marketplace=body.marketplace, label=body.label))["id"]

        group = await fetch_one(conn, """
            INSERT INTO public.tracker_keyword_groups(
                user_id, keyword, marketplace, search_depth, primary_tracked_asin_id
            )
            VALUES (:user_id, :keyword, :marketplace, :search_depth, :primary_asin_id)
            RETURNING id
        """, user_id=user_id, keyword=body.keyword, marketplace=body.marketplace,
             search_depth=body.search_depth, primary_asin_id=tracked_asin_id)

        primary_keyword = await fetch_one(conn, """
            INSERT INTO public.tracked_keywords(
                tracked_asin_id, keyword, marketplace, keyword_group_id, track_role
            )
            VALUES (:asin_id, :keyword, :marketplace, :group_id, 'primary')
            RETURNING id
        """, asin_id=tracked_asin_id, keyword=body.keyword, marketplace=body.marketplace,
             group_id=group["id"])

    return {
        "id": str(group["id"]),
        "keyword_id": str(primary_keyword["id"]),
        "asin": body.asin,
        "keyword": body.keyword,
        "marketplace": body.marketplace,
        "search_depth": body.search_depth,
        "competitor_count": 0,
    }


@router.get("/{group_id}")
async def get_keyword_group(
    group_id: UUID,
    request: Request,
    email: str = Query(..., min_length=3, max_length=254),
):
    """Return group membership and the latest organic + sponsored observations."""
    async with _engine(request).begin() as conn:
        group = await _owned_group(conn, group_id, email)
        tracked = await fetch_all(conn, """
            SELECT tk.id::text AS id, ta.asin, tk.track_role, tk.updated_at AS created_at
            FROM public.tracked_keywords tk
            JOIN public.tracked_asins ta ON ta.id = tk.tracked_asin_id
            WHERE tk.keyword_group_id = :group_id
            ORDER BY CASE tk.track_role WHEN 'primary' THEN 0 ELSE 1 END, ta.created_at, ta.asin
        """, group_id=group_id)

        latest_batch = await fetch_one(conn, """
            SELECT id, captured_at, source_type, pages_checked, organic_depth, sponsored_depth
            FROM public.serp_import_batches
            WHERE lower(keyword) = lower(:keyword) AND marketplace = :marketplace
            ORDER BY captured_date DESC, created_at DESC
            LIMIT 1
        """, keyword=group["keyword"], marketplace=group["marketplace"])

        results = []
        sponsored_results = []
        if latest_batch:
            results = await fetch_all(conn, """
                SELECT asin, organic_rank, sponsored_rank
                FROM public.serp_import_result_rows
                WHERE import_batch_id = :batch_id
                  AND organic_rank IS NOT NULL
                ORDER BY organic_rank
                LIMIT 20
            """, batch_id=latest_batch["id"])
            sponsored_results = await fetch_all(conn, """
                SELECT asin, organic_rank, sponsored_rank
                FROM public.serp_import_result_rows
                WHERE import_batch_id = :batch_id
                  AND sponsored_rank IS NOT NULL
                ORDER BY sponsored_rank
                LIMIT 20
            """, batch_id=latest_batch["id"])

        latest_ranks = await fetch_all(conn, """
            SELECT
                tk.id::text AS track_id,
                ta.asin,
                tk.track_role,
                latest.captured_date AS checked_at,
                latest.organic_rank,
                latest.sponsored_rank,
                CASE
                    WHEN latest.id IS NULL OR latest.organic_rank IS NULL THEN 'not_found'
                    ELSE 'found'
                END AS status,
                CASE
                    WHEN latest.id IS NULL OR latest.sponsored_rank IS NULL THEN 'not_found'
                    ELSE 'found'
                END AS sponsored_status
            FROM public.tracked_keywords tk
            JOIN public.tracked_asins ta ON ta.id = tk.tracked_asin_id
            LEFT JOIN LATERAL (
                SELECT s.id, s.captured_date, s.organic_rank, s.sponsored_rank
                FROM public.public_serp_snapshots s
                WHERE lower(s.keyword) = lower(:keyword)
                  AND s.marketplace = :marketplace
                  AND s.asin = ta.asin
                  AND s.source_type IN ('manual_import', 'authorized_provider')
                ORDER BY s.captured_date DESC, s.id DESC
                LIMIT 1
            ) latest ON TRUE
            WHERE tk.keyword_group_id = :group_id
            ORDER BY CASE tk.track_role WHEN 'primary' THEN 0 ELSE 1 END, ta.asin
        """, group_id=group_id, keyword=group["keyword"], marketplace=group["marketplace"])

    return {
        "keyword": {
            "id": str(group["id"]),
            "keyword": group["keyword"],
            "marketplace": group["marketplace"],
            "search_depth": group["search_depth"],
            "asin": group["primary_asin"],
        },
        "tracked": [dict(row) for row in tracked],
        "latest_snapshot": (
            {
                "id": str(latest_batch["id"]),
                "checked_at": latest_batch["captured_at"].isoformat(),
                "provider": latest_batch["source_type"],
                "pages_checked": len(latest_batch["pages_checked"]),
                "organic_depth": latest_batch["organic_depth"],
                "sponsored_depth": latest_batch["sponsored_depth"],
            }
            if latest_batch else None
        ),
        "results": [dict(row) for row in results],
        "sponsored_results": [dict(row) for row in sponsored_results],
        "latest_ranks": [dict(row) for row in latest_ranks],
    }


@router.post("/{group_id}/competitors", status_code=201)
async def add_keyword_competitor(
    group_id: UUID,
    body: KeywordGroupCompetitorBody,
    request: Request,
):
    """Add one competitor ASIN to a keyword group owned by the caller."""
    async with _engine(request).begin() as conn:
        group = await _owned_group(conn, group_id, body.email)
        await conn.execute(
            text("SELECT id FROM public.tracker_keyword_groups WHERE id = :id FOR UPDATE"),
            {"id": group_id},
        )

        exists_in_group = await fetch_one(conn, """
            SELECT id FROM public.tracked_keywords
            WHERE keyword_group_id = :group_id AND tracked_asin_id IN (
                SELECT id FROM public.tracked_asins WHERE asin = :asin AND user_id = :user_id
            )
        """, group_id=group_id, asin=body.asin, user_id=group["user_id"])
        if exists_in_group:
            raise HTTPException(409, "this ASIN is already tracked for the keyword")

        member_count = await fetch_one(conn, """
            SELECT count(*)::integer AS n FROM public.tracked_keywords
            WHERE keyword_group_id = :group_id
        """, group_id=group_id)
        if int(member_count["n"]) >= 6:
            raise HTTPException(409, "one primary ASIN and up to five competitors are allowed per keyword")

        tracked_asin = await fetch_one(conn, """
            SELECT id FROM public.tracked_asins
            WHERE user_id = :user_id AND asin = :asin AND marketplace = :marketplace
        """, user_id=group["user_id"], asin=body.asin, marketplace=group["marketplace"])
        if tracked_asin:
            tracked_asin_id = tracked_asin["id"]
            if body.label is not None:
                await conn.execute(text("""
                    UPDATE public.tracked_asins SET label = :label WHERE id = :id
                """), {"label": body.label, "id": tracked_asin_id})
        else:
            asin_count = await fetch_one(conn, """
                SELECT count(*)::integer AS n FROM public.tracked_asins WHERE user_id = :user_id
            """, user_id=group["user_id"])
            if int(asin_count["n"]) >= _max_asins():
                raise HTTPException(409, f"internal beta limit is {_max_asins()} ASINs per user")
            tracked_asin_id = (await fetch_one(conn, """
                INSERT INTO public.tracked_asins(user_id, asin, marketplace, label)
                VALUES (:user_id, :asin, :marketplace, :label)
                RETURNING id
            """, user_id=group["user_id"], asin=body.asin, marketplace=group["marketplace"],
                 label=body.label))["id"]

        keyword_row = await fetch_one(conn, """
            INSERT INTO public.tracked_keywords(
                tracked_asin_id, keyword, marketplace, keyword_group_id, track_role
            )
            VALUES (:asin_id, :keyword, :marketplace, :group_id, 'competitor')
            RETURNING id
        """, asin_id=tracked_asin_id, keyword=group["keyword"], marketplace=group["marketplace"],
             group_id=group_id)

    return {
        "id": str(keyword_row["id"]),
        "asin": body.asin,
        "keyword": group["keyword"],
        "track_role": "competitor",
        "keyword_group_id": str(group_id),
    }


@router.get("/{group_id}/history")
async def keyword_group_history(
    group_id: UUID,
    request: Request,
    email: str = Query(..., min_length=3, max_length=254),
):
    """Return daily history for the group's primary ASIN."""
    async with _engine(request).begin() as conn:
        group = await _owned_group(conn, group_id, email)
        rows = await fetch_all(conn, """
            SELECT
                s.captured_date AS checked_at,
                s.organic_rank,
                s.sponsored_rank,
                CASE WHEN s.organic_rank IS NULL THEN 'not_found' ELSE 'found' END AS status,
                CASE WHEN s.sponsored_rank IS NULL THEN 'not_found' ELSE 'found' END AS sponsored_status,
                COALESCE(cardinality(b.pages_checked), 0) AS pages_checked,
                s.source_type AS provider
            FROM public.public_serp_snapshots s
            LEFT JOIN public.serp_import_batches b ON b.id = s.import_batch_id
            WHERE lower(s.keyword) = lower(:keyword)
              AND s.marketplace = :marketplace
              AND s.asin = :asin
              AND s.source_type IN ('manual_import', 'authorized_provider')
            ORDER BY s.captured_date DESC
            LIMIT 180
        """, keyword=group["keyword"], marketplace=group["marketplace"], asin=group["primary_asin"])
    return {"history": [dict(row) for row in rows]}
