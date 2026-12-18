"""Atomic persistence for dual-rank manual SERP imports."""
from __future__ import annotations

import hashlib
import json
import logging
from datetime import date
from typing import Any
from uuid import uuid4

from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.db import fetch_all, fetch_one
from app.rank_tracker import classify_keyword
from app.serp_import import ManualSerpImport

log = logging.getLogger(__name__)

_IMPORT_LOCK_TTL_SECONDS = 120
_IMPORT_DONE_TTL_SECONDS = 48 * 60 * 60
_RELEASE_LOCK_SCRIPT = (
    "if redis.call('get', KEYS[1]) == ARGV[1] "
    "then return redis.call('del', KEYS[1]) else return 0 end"
)


class SerpImportBusy(RuntimeError):
    """Another import for the same keyword/marketplace/day is in progress."""


class SerpImportConflict(RuntimeError):
    """The keyword/marketplace/day already has a different or incompatible import."""


class SerpImportScopeError(RuntimeError):
    """The caller does not track every ASIN/keyword in the submitted observation."""


class SerpImportUnavailable(RuntimeError):
    """Redis is unavailable, so the import lock cannot be safely acquired."""


def serp_import_redis_keys(keyword: str, marketplace: str, captured_date: date) -> tuple[str, str]:
    """Stable Redis lock/dedup keys for a keyword, marketplace and capture day."""
    digest = hashlib.sha256(keyword.strip().casefold().encode("utf-8")).hexdigest()
    base = f"rankmyasin:serp-import:v1:{marketplace.upper()}:{captured_date.isoformat()}:{digest}"
    return f"{base}:lock", f"{base}:done"


def _rank_payload(imported: ManualSerpImport) -> dict[str, dict[str, Any]]:
    return {
        asin: {
            "organic_rank": rank.organic_rank,
            "sponsored_rank": rank.sponsored_rank,
            "presence": rank.presence,
        }
        for asin, rank in imported.snapshot.ranks.items()
    }


async def persist_manual_serp_import(
    *,
    engine: AsyncEngine,
    redis: Redis,
    email: str,
    imported: ManualSerpImport,
) -> dict[str, Any]:
    """Persist one keyword/day batch atomically with Redis and PostgreSQL deduplication.

    PostgreSQL's unique batch key is authoritative and permanent. Redis serializes
    concurrent requests and caches the completed day's checksum for a short period.
    Both placement ranks are persisted; a missing placement remains NULL.
    """
    snapshot = imported.snapshot
    if imported.source_type not in {"manual_import", "authorized_provider"}:
        raise SerpImportScopeError("unsupported SERP source type")
    targets = list(snapshot.ranks)
    if not 1 <= len(targets) <= 5:
        raise SerpImportScopeError("an import must contain between 1 and 5 target ASINs")

    captured_date = snapshot.captured_at.date()
    lock_key, done_key = serp_import_redis_keys(snapshot.keyword, snapshot.marketplace, captured_date)
    lock_token = uuid4().hex
    try:
        acquired = await redis.set(lock_key, lock_token, nx=True, ex=_IMPORT_LOCK_TTL_SECONDS)
    except Exception as exc:  # noqa: BLE001
        raise SerpImportUnavailable("Redis is unavailable; no SERP data was written") from exc
    if not acquired:
        raise SerpImportBusy("an import for this keyword and capture date is already running")

    result: dict[str, Any]
    try:
        try:
            cached_done = await redis.get(done_key)
        except Exception as exc:  # noqa: BLE001
            raise SerpImportUnavailable("Redis is unavailable; no SERP data was written") from exc

        async with engine.begin() as conn:
            tracked_keywords: dict[str, str] = {}
            for asin in targets:
                tracked = await fetch_one(conn, """
                    SELECT tk.id AS keyword_id
                    FROM public.tracker_users u
                    JOIN public.tracked_asins ta ON ta.user_id = u.id
                    JOIN public.tracked_keywords tk ON tk.tracked_asin_id = ta.id
                    WHERE u.email = :email
                      AND ta.asin = :asin
                      AND ta.marketplace = :marketplace
                      AND lower(tk.keyword) = lower(:keyword)
                """, email=email.strip().lower(), asin=asin, marketplace=snapshot.marketplace,
                     keyword=snapshot.keyword)
                if not tracked:
                    raise SerpImportScopeError(
                        f"{asin} and keyword '{snapshot.keyword}' must both be tracked by this account"
                    )
                tracked_keywords[asin] = str(tracked["keyword_id"])

            existing_batch = await fetch_one(conn, """
                SELECT id, import_checksum
                FROM public.serp_import_batches
                WHERE lower(keyword) = lower(:keyword)
                  AND marketplace = :marketplace
                  AND captured_date = :captured_date
            """, keyword=snapshot.keyword, marketplace=snapshot.marketplace, captured_date=captured_date)

            if existing_batch:
                if existing_batch["import_checksum"] != imported.import_checksum:
                    raise SerpImportConflict(
                        "this keyword already has a different import for this marketplace and date"
                    )
                existing_count = await fetch_one(conn, """
                    SELECT count(*)::integer AS n
                    FROM public.public_serp_snapshots
                    WHERE import_batch_id = :batch_id
                """, batch_id=existing_batch["id"])
                result_counts = await fetch_one(conn, """
                    SELECT
                        count(*) FILTER (WHERE organic_rank IS NOT NULL)::integer AS organic,
                        count(*) FILTER (WHERE sponsored_rank IS NOT NULL)::integer AS sponsored
                    FROM public.serp_import_result_rows
                    WHERE import_batch_id = :batch_id
                """, batch_id=existing_batch["id"])
                result = {
                    "duplicate": True,
                    "batch_id": str(existing_batch["id"]),
                    "keyword": snapshot.keyword,
                    "marketplace": snapshot.marketplace,
                    "captured_date": captured_date.isoformat(),
                    "snapshots_written": int(existing_count["n"]),
                    "organic_results_written": int(result_counts["organic"]),
                    "sponsored_results_written": int(result_counts["sponsored"]),
                    "ranks": _rank_payload(imported),
                }
            else:
                if cached_done:
                    try:
                        cached_record = json.loads(cached_done)
                    except (TypeError, json.JSONDecodeError):
                        cached_record = {}
                    if cached_record.get("checksum"):
                        raise SerpImportConflict(
                            "Redis has a completed-import marker but the database batch is missing; "
                            "manual reconciliation is required"
                        )
                legacy = await fetch_one(conn, """
                    SELECT count(*)::integer AS n
                    FROM public.public_serp_snapshots
                    WHERE lower(keyword) = lower(:keyword)
                      AND marketplace = :marketplace
                      AND captured_date = :captured_date
                """, keyword=snapshot.keyword, marketplace=snapshot.marketplace, captured_date=captured_date)
                if int(legacy["n"]):
                    raise SerpImportConflict(
                        "rank rows already exist for this keyword/date without an import batch; "
                        "reconcile those legacy rows before importing"
                    )

                batch = await fetch_one(conn, """
                    INSERT INTO public.serp_import_batches (
                        keyword, marketplace, captured_date, captured_at, source_type,
                        source_reference, search_location, language_code, device,
                        import_checksum, organic_depth, sponsored_depth, pages_checked
                    ) VALUES (
                        :keyword, :marketplace, :captured_date, :captured_at, :source_type,
                        :source_reference, :search_location, :language_code, :device,
                        :import_checksum, :organic_depth, :sponsored_depth, CAST(:pages_checked AS smallint[])
                    )
                    RETURNING id
                """, keyword=snapshot.keyword, marketplace=snapshot.marketplace,
                     captured_date=captured_date, captured_at=snapshot.captured_at,
                     source_type=imported.source_type,
                     source_reference=imported.source_reference,
                     search_location=imported.search_location,
                     language_code=imported.language_code, device=imported.device,
                     import_checksum=imported.import_checksum,
                     organic_depth=snapshot.organic_depth, sponsored_depth=snapshot.sponsored_depth,
                     pages_checked=list(snapshot.pages_checked))
                batch_id = batch["id"]

                organic_results_written = len(snapshot.organic_results)
                sponsored_results_written = len(snapshot.sponsored_results)
                all_result_asins = set(snapshot.organic_results) | set(snapshot.sponsored_results)
                for result_asin in all_result_asins:
                    await conn.execute(text("""
                        INSERT INTO public.serp_import_result_rows (
                            import_batch_id, asin, organic_rank, sponsored_rank
                        ) VALUES (:batch_id, :asin, :organic_rank, :sponsored_rank)
                    """), {
                        "batch_id": batch_id,
                        "asin": result_asin,
                        "organic_rank": snapshot.organic_results.get(result_asin),
                        "sponsored_rank": snapshot.sponsored_results.get(result_asin),
                    })

                written = 0
                for asin, rank in snapshot.ranks.items():
                    row = await fetch_one(conn, """
                        INSERT INTO public.public_serp_snapshots (
                            keyword, marketplace, asin, organic_rank, sponsored_rank,
                            captured_date, source_type, import_batch_id
                        ) VALUES (
                            :keyword, :marketplace, :asin, :organic_rank, :sponsored_rank,
                            :captured_date, :source_type, :batch_id
                        )
                        RETURNING id
                    """, keyword=snapshot.keyword, marketplace=snapshot.marketplace,
                         asin=asin, organic_rank=rank.organic_rank, sponsored_rank=rank.sponsored_rank,
                         captured_date=captured_date, source_type=imported.source_type, batch_id=batch_id)
                    if not row:
                        raise SerpImportConflict(
                            f"a rank row already exists for {asin} on {captured_date.isoformat()}"
                        )
                    written += 1

                    history = await fetch_all(conn, """
                        SELECT captured_date, organic_rank, sponsored_rank
                        FROM public.public_serp_snapshots
                        WHERE lower(keyword) = lower(:keyword)
                          AND marketplace = :marketplace
                          AND asin = :asin
                          AND source_type IN ('manual_import', 'authorized_provider')
                        ORDER BY captured_date
                    """, keyword=snapshot.keyword, marketplace=snapshot.marketplace, asin=asin)
                    classification = classify_keyword(history)
                    await conn.execute(text("""
                        UPDATE public.tracked_keywords
                        SET status = :status, last_organic_rank = :organic_rank,
                            last_sponsored_rank = :sponsored_rank, updated_at = now()
                        WHERE id = :keyword_id
                    """), {
                        "status": classification["status"],
                        "organic_rank": rank.organic_rank,
                        "sponsored_rank": rank.sponsored_rank,
                        "keyword_id": tracked_keywords[asin],
                    })

                result = {
                    "duplicate": False,
                    "batch_id": str(batch_id),
                    "keyword": snapshot.keyword,
                    "marketplace": snapshot.marketplace,
                    "captured_date": captured_date.isoformat(),
                    "snapshots_written": written,
                    "organic_results_written": organic_results_written,
                    "sponsored_results_written": sponsored_results_written,
                    "ranks": _rank_payload(imported),
                }

        # The DB transaction is committed now. If this cache write fails, the DB
        # unique constraint still guarantees permanent idempotency on a retry.
        try:
            await redis.set(
                done_key,
                json.dumps({"checksum": imported.import_checksum, "result": result}, separators=(",", ":")),
                ex=_IMPORT_DONE_TTL_SECONDS,
            )
        except Exception:  # noqa: BLE001
            log.warning("SERP import committed but Redis completion cache could not be updated", exc_info=True)
        return result
    finally:
        try:
            await redis.eval(_RELEASE_LOCK_SCRIPT, 1, lock_key, lock_token)
        except Exception:  # noqa: BLE001
            log.warning("Could not release SERP import Redis lock; it will expire automatically", exc_info=True)
