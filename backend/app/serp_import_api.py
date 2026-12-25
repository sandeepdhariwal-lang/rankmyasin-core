"""Authenticated endpoint for manual organic SERP imports."""
from __future__ import annotations

from datetime import datetime, timezone
from hashlib import sha256
import os
from typing import Any, Literal
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, field_validator

from sqlalchemy import text

from app.config import get_settings
from app.db import fetch_one
from app.crawlbase_serp import CrawlbaseChallengeError, CrawlbaseError, fetch_crawlbase_serp_page
from app.serp_import import build_authorized_provider_serp_import, parse_manual_serp_import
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


class CrawlbaseCollectionRequest(BaseModel):
    email: str = Field(min_length=3, max_length=254)
    keyword: str = Field(min_length=1, max_length=300)
    marketplace: Literal["US", "UK", "DE", "AU"]
    target_asins: list[str] = Field(min_length=1, max_length=5)
    pages: int = Field(default=1, ge=1, le=2)

    @field_validator("email")
    @classmethod
    def clean_email(cls, value: str) -> str:
        cleaned = value.strip().lower()
        if cleaned.count("@") != 1 or "." not in cleaned.rsplit("@", 1)[1]:
            raise ValueError("email must be a valid email address")
        return cleaned

    @field_validator("keyword")
    @classmethod
    def clean_keyword(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("keyword must not be empty")
        return cleaned

    @field_validator("target_asins")
    @classmethod
    def clean_target_asins(cls, values: list[str]) -> list[str]:
        cleaned = [value.strip().upper() for value in values]
        if any(len(value) != 10 or not value.isalnum() for value in cleaned):
            raise ValueError("each target ASIN must contain exactly 10 alphanumeric characters")
        if len(set(cleaned)) != len(cleaned):
            raise ValueError("target_asins must be unique")
        return cleaned


@router.post("/track/provider/collect", status_code=201)
async def collect_authorized_provider_serp(body: CrawlbaseCollectionRequest, request: Request):
    """Acquire at most two Crawlbase pages and persist a provenance-stamped snapshot."""
    return await run_provider_collection(
        body,
        engine=getattr(request.app.state, "engine", None),
        redis=getattr(request.app.state, "redis", None),
    )


async def run_provider_collection(body: CrawlbaseCollectionRequest, *, engine, redis) -> JSONResponse:
    """One Crawlbase collection. Shared by the HTTP route and the tracker's daily job.

    Raises HTTPException with the same status codes the route returns.
    """
    settings = get_settings()
    token = settings.CRAWLBASE_TOKEN
    if token is None or not token.get_secret_value().strip():
        raise HTTPException(503, "Crawlbase provider is not configured")
    javascript_token = os.getenv("CRAWLBASE_JAVASCRIPT_TOKEN", "").strip()
    javascript_fallback_enabled = os.getenv("CRAWLBASE_JAVASCRIPT_FALLBACK", "false").strip().lower() in {
        "1", "true", "yes", "on"
    }

    if engine is None or redis is None:
        raise HTTPException(503, "rank tracker storage is not ready")

    captured_at = datetime.now(timezone.utc)
    day = captured_at.date()
    scope_hash = sha256(body.keyword.casefold().encode("utf-8")).hexdigest()
    lock_base = f"rankmyasin:crawlbase-collect:v1:{body.marketplace}:{day.isoformat()}:{scope_hash}"
    lock_key, done_key = f"{lock_base}:lock", f"{lock_base}:done"
    lock_token = uuid4().hex

    try:
        if await redis.get(done_key):
            raise HTTPException(409, "a provider collection for this keyword already completed today")
        acquired = await redis.set(lock_key, lock_token, nx=True, ex=300)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(503, "provider collection lock is unavailable") from exc
    if not acquired:
        raise HTTPException(409, "a provider collection for this keyword is already running")

    try:
        # Validate ownership and daily uniqueness before spending on a provider request.
        async with engine.begin() as conn:
            await _require_tracked_scope(conn, body)

            existing = await fetch_one(conn, """
                SELECT id FROM public.serp_import_batches
                WHERE lower(keyword) = lower(:keyword)
                  AND marketplace = :marketplace
                  AND captured_date = :captured_date
            """, keyword=body.keyword, marketplace=body.marketplace, captured_date=day)
            if existing:
                raise HTTPException(409, "this keyword already has an import for this marketplace and date")
            legacy = await fetch_one(conn, """
                SELECT count(*)::integer AS n
                FROM public.public_serp_snapshots
                WHERE lower(keyword) = lower(:keyword)
                  AND marketplace = :marketplace
                  AND captured_date = :captured_date
            """, keyword=body.keyword, marketplace=body.marketplace, captured_date=day)
            if int(legacy["n"]):
                raise HTTPException(409, "rank rows already exist for this keyword/date; reconcile before collecting")

        try:
            acquired_pages, request_ids = await _acquire_pages(
                body, token=token.get_secret_value(), javascript_token=javascript_token,
                javascript_fallback_enabled=javascript_fallback_enabled)
            imported = build_authorized_provider_serp_import(
                keyword=body.keyword,
                marketplace=body.marketplace,
                target_asins=body.target_asins,
                pages=acquired_pages,
                captured_at=captured_at,
                request_ids=request_ids,
            )
        except CrawlbaseError as exc:
            raise HTTPException(502, f"Crawlbase acquisition failed: {exc}") from exc
        except SerpContractError as exc:
            raise HTTPException(422, str(exc)) from exc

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

        try:
            await redis.set(done_key, result["batch_id"], ex=48 * 60 * 60)
        except Exception:  # noqa: BLE001
            # The PostgreSQL daily unique key remains authoritative if this cache write fails.
            pass
        return JSONResponse(status_code=200 if result["duplicate"] else 201, content={
            **result,
            "source_type": "authorized_provider",
            "provider": "crawlbase",
            "pages_requested": body.pages,
            "request_ids": request_ids,
        })
    finally:
        try:
            await redis.eval(
                "if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('del', KEYS[1]) else return 0 end",
                1, lock_key, lock_token,
            )
        except Exception:  # noqa: BLE001
            pass



async def _require_tracked_scope(conn, body: CrawlbaseCollectionRequest) -> None:
    """Every target ASIN and the keyword must be tracked by body.email (404 otherwise)."""
    for asin in body.target_asins:
        tracked = await fetch_one(conn, """
            SELECT tk.id
            FROM public.tracker_users u
            JOIN public.tracked_asins ta ON ta.user_id = u.id
            JOIN public.tracked_keywords tk ON tk.tracked_asin_id = ta.id
            WHERE u.email = :email
              AND ta.asin = :asin
              AND ta.marketplace = :marketplace
              AND lower(tk.keyword) = lower(:keyword)
        """, email=body.email, asin=asin.strip().upper(),
             marketplace=body.marketplace, keyword=body.keyword)
        if not tracked:
            raise HTTPException(404, f"{asin} and keyword '{body.keyword}' must be tracked by this account")


async def _acquire_pages(body: CrawlbaseCollectionRequest, *, token: str, javascript_token: str,
                         javascript_fallback_enabled: bool) -> tuple[list[dict[str, Any]], list[str | None]]:
    """Fetch body.pages Crawlbase pages, sequentially, with no automatic retries."""
    acquired_pages: list[dict[str, Any]] = []
    request_ids: list[str | None] = []
    for page_number in range(1, body.pages + 1):
        try:
            page = await fetch_crawlbase_serp_page(
                token=token,
                keyword=body.keyword,
                marketplace=body.marketplace,
                page_number=page_number,
            )
        except CrawlbaseChallengeError:
            # A separate JavaScript token is required by Crawlbase for browser rendering.
            # Keep fallback disabled unless explicitly enabled to control credit usage.
            if not javascript_fallback_enabled or not javascript_token:
                raise
            page = await fetch_crawlbase_serp_page(
                token=javascript_token,
                keyword=body.keyword,
                marketplace=body.marketplace,
                page_number=page_number,
                javascript=True,
            )
        acquired_pages.append({
            "page_number": page.page_number,
            "complete": page.complete,
            "results": page.results,
        })
        request_ids.append(page.request_id)
    return acquired_pages, request_ids


def _provider_config() -> tuple[str, str, bool]:
    token = get_settings().CRAWLBASE_TOKEN
    if token is None or not token.get_secret_value().strip():
        raise HTTPException(503, "Crawlbase provider is not configured")
    javascript_token = os.getenv("CRAWLBASE_JAVASCRIPT_TOKEN", "").strip()
    fallback = os.getenv("CRAWLBASE_JAVASCRIPT_FALLBACK", "false").strip().lower() in {"1", "true", "yes", "on"}
    return token.get_secret_value(), javascript_token, fallback


async def run_rank_sample(body: CrawlbaseCollectionRequest, *, engine, redis, slot_start: datetime) -> dict[str, Any]:
    """One 12-hour rank sample: one Crawlbase acquisition, stored in public.rank_samples.

    The same pages also become the day's official rank observation if today has none yet,
    so the daily history keeps filling without a second paid request. At most one paid
    acquisition per keyword per slot (Redis done-key plus the table's unique slot key).
    Raises HTTPException with the route's status codes.
    """
    token, javascript_token, javascript_fallback_enabled = _provider_config()
    if engine is None or redis is None:
        raise HTTPException(503, "rank tracker storage is not ready")

    scope_hash = sha256(body.keyword.casefold().encode("utf-8")).hexdigest()
    base = f"rankmyasin:crawlbase-sample:v1:{body.marketplace}:{slot_start.isoformat()}:{scope_hash}"
    lock_key, done_key, lock_token = f"{base}:lock", f"{base}:done", uuid4().hex
    try:
        if await redis.get(done_key):
            raise HTTPException(409, "a rank sample for this keyword already exists for this 12-hour slot")
        acquired = await redis.set(lock_key, lock_token, nx=True, ex=300)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(503, "provider collection lock is unavailable") from exc
    if not acquired:
        raise HTTPException(409, "a rank sample for this keyword is already running")

    try:
        async with engine.begin() as conn:
            await _require_tracked_scope(conn, body)
            existing = await fetch_one(conn, """
                SELECT count(*)::integer AS n FROM public.rank_samples
                WHERE lower(keyword) = lower(:keyword) AND marketplace = :marketplace
                  AND slot_start = :slot_start AND asin = ANY(:asins)
            """, keyword=body.keyword, marketplace=body.marketplace, slot_start=slot_start,
                 asins=list(body.target_asins))
            if int(existing["n"]) >= len(body.target_asins):
                raise HTTPException(409, "a rank sample for this keyword already exists for this 12-hour slot")

        captured_at = datetime.now(timezone.utc)
        try:
            pages, request_ids = await _acquire_pages(
                body, token=token, javascript_token=javascript_token,
                javascript_fallback_enabled=javascript_fallback_enabled)
            imported = build_authorized_provider_serp_import(
                keyword=body.keyword, marketplace=body.marketplace, target_asins=body.target_asins,
                pages=pages, captured_at=captured_at, request_ids=request_ids,
            )
        except CrawlbaseError as exc:
            raise HTTPException(502, f"Crawlbase acquisition failed: {exc}") from exc
        except SerpContractError as exc:
            raise HTTPException(422, str(exc)) from exc

        snap = imported.snapshot
        samples = {}
        async with engine.begin() as conn:
            for asin in body.target_asins:
                rank = snap.ranks.get(asin)
                samples[asin] = {"organic_rank": rank.organic_rank if rank else None,
                                 "sponsored_rank": rank.sponsored_rank if rank else None}
                await conn.execute(text("""
                    INSERT INTO public.rank_samples
                        (keyword, marketplace, asin, slot_start, captured_at, organic_rank, sponsored_rank,
                         organic_depth, sponsored_depth, pages_checked, provider, request_ids)
                    VALUES (:keyword, :marketplace, :asin, :slot_start, :captured_at, :organic_rank,
                            :sponsored_rank, :organic_depth, :sponsored_depth, :pages_checked, 'crawlbase',
                            :request_ids)
                    ON CONFLICT (lower(keyword), marketplace, asin, slot_start) DO NOTHING
                """), {"keyword": body.keyword, "marketplace": body.marketplace, "asin": asin,
                       "slot_start": slot_start, "captured_at": captured_at,
                       "organic_depth": snap.organic_depth, "sponsored_depth": snap.sponsored_depth,
                       "pages_checked": len(snap.pages_checked),
                       "request_ids": [r for r in request_ids if r], **samples[asin]})
        try:
            await redis.set(done_key, "1", ex=13 * 60 * 60)
        except Exception:  # noqa: BLE001
            pass  # the table's unique slot key remains authoritative

        # Reuse the same pages as today's official daily observation when today has none.
        daily = "skipped"
        try:
            result = await persist_manual_serp_import(engine=engine, redis=redis, email=body.email,
                                                      imported=imported)
            daily = "duplicate" if result["duplicate"] else "stored"
            day = captured_at.date().isoformat()
            daily_done = (f"rankmyasin:crawlbase-collect:v1:{body.marketplace}:{day}:{scope_hash}:done")
            try:
                await redis.set(daily_done, result["batch_id"], ex=48 * 60 * 60)
            except Exception:  # noqa: BLE001
                pass
        except (SerpImportConflict, SerpImportBusy):
            daily = "already_recorded_today"
        except (SerpImportScopeError, SerpImportUnavailable) as exc:
            daily = f"not_recorded: {exc}"
        return {"slot_start": slot_start.isoformat(), "samples": samples, "daily": daily,
                "request_ids": request_ids}
    finally:
        try:
            await redis.eval(
                "if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('del', KEYS[1]) else return 0 end",
                1, lock_key, lock_token,
            )
        except Exception:  # noqa: BLE001
            pass


@router.get("/track/provider/samples")
async def list_rank_samples(request: Request, email: str, asin: str, keyword: str,
                            marketplace: Literal["US", "UK", "DE", "AU"] = "US", days: int = 7):
    """12-hour rank samples for one tracked ASIN and keyword, newest first (at most 30 days)."""
    engine = getattr(request.app.state, "engine", None)
    if engine is None:
        raise HTTPException(503, "rank tracker storage is not ready")
    try:
        scope = CrawlbaseCollectionRequest(email=email, keyword=keyword, marketplace=marketplace,
                                           target_asins=[asin])
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    days = max(1, min(days, 30))
    async with engine.begin() as conn:
        await _require_tracked_scope(conn, scope)
        rows = (await conn.execute(text("""
            SELECT slot_start, captured_at, organic_rank, sponsored_rank, organic_depth, sponsored_depth,
                   pages_checked
            FROM public.rank_samples
            WHERE lower(keyword) = lower(:keyword) AND marketplace = :marketplace AND asin = :asin
              AND captured_at >= now() - make_interval(days => :days)
            ORDER BY slot_start DESC
        """), {"keyword": scope.keyword, "marketplace": marketplace, "asin": scope.target_asins[0],
               "days": days})).mappings().all()
    return {"asin": scope.target_asins[0], "keyword": scope.keyword, "marketplace": marketplace,
            "samples": [{**r, "slot_start": r["slot_start"].isoformat(),
                         "captured_at": r["captured_at"].isoformat()} for r in rows]}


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
