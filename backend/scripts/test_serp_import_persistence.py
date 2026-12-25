"""CI integration test for manual SERP import persistence.

The script refuses non-local Postgres/Redis endpoints and cleans up all fixture rows.
"""
from __future__ import annotations

import asyncio
import json
from copy import deepcopy
from datetime import datetime, timezone
from urllib.parse import urlparse
from uuid import uuid4

from redis.asyncio import Redis
from sqlalchemy import text

from app.config import get_settings
from app.db import fetch_all, make_engine
from app.serp_import import parse_manual_serp_import
from app.serp_persistence import (
    SerpImportConflict,
    persist_manual_serp_import,
    serp_import_redis_keys,
)


def _assert_local_services() -> None:
    settings = get_settings()
    db_host = urlparse(settings.DATABASE_URL.get_secret_value()).hostname
    redis_host = urlparse(settings.REDIS_URL).hostname
    allowed = {"127.0.0.1", "localhost", "::1"}
    if db_host not in allowed or redis_host not in allowed:
        raise RuntimeError(
            "refusing to run SERP persistence integration test unless Postgres and Redis are local"
        )


async def _run() -> None:
    _assert_local_services()
    settings = get_settings()
    engine = make_engine(null_pool=True)
    redis = Redis.from_url(settings.REDIS_URL)

    unique = uuid4().hex[:8]
    email = f"serp-import-{unique}@example.invalid"
    keyword = f"serp import ci {unique}"
    asin_one = "B0SIMP0001"
    asin_two = "B0SIMP0002"
    captured_at = datetime.now(timezone.utc).replace(microsecond=0)
    captured_date = captured_at.date()
    lock_key, done_key = serp_import_redis_keys(keyword, "US", captured_date)

    payload = {
        "schema_version": 1,
        "source": "manual_import",
        "source_reference": f"ci-serp-{unique}.json",
        "captured_at": captured_at.isoformat(),
        "search_location": "United States",
        "language_code": "en_US",
        "device": "desktop",
        "keyword": keyword,
        "marketplace": "US",
        "target_asins": [asin_one, asin_two],
        "pages": [
            {
                "page_number": 1,
                "complete": True,
                "results": [
                    {"asin": asin_two, "placement": "organic", "position": 1},
                    {"asin": asin_one, "placement": "sponsored", "position": 2},
                    {"asin": asin_one, "placement": "organic", "position": 3},
                ],
            }
        ],
    }

    try:
        async with engine.begin() as conn:
            user_id = (await conn.execute(text("""
                INSERT INTO public.tracker_users(email)
                VALUES (:email)
                RETURNING id
            """), {"email": email})).scalar_one()
            tracked_asin_ids = {}
            for asin in (asin_one, asin_two):
                tracked_asin_ids[asin] = (await conn.execute(text("""
                    INSERT INTO public.tracked_asins(user_id, asin, marketplace, label)
                    VALUES (:user_id, :asin, 'US', 'CI fixture')
                    RETURNING id
                """), {"user_id": user_id, "asin": asin})).scalar_one()

            group_id = (await conn.execute(text("""
                INSERT INTO public.tracker_keyword_groups(
                    user_id, keyword, marketplace, search_depth, primary_tracked_asin_id
                )
                VALUES (:user_id, :keyword, 'US', 2, :primary_asin_id)
                RETURNING id
            """), {
                "user_id": user_id,
                "keyword": keyword,
                "primary_asin_id": tracked_asin_ids[asin_one],
            })).scalar_one()

            for asin, role in ((asin_one, "primary"), (asin_two, "competitor")):
                await conn.execute(text("""
                    INSERT INTO public.tracked_keywords(
                        tracked_asin_id, keyword, marketplace, keyword_group_id, track_role
                    )
                    VALUES (:tracked_asin_id, :keyword, 'US', :group_id, :track_role)
                """), {
                    "tracked_asin_id": tracked_asin_ids[asin],
                    "keyword": keyword,
                    "group_id": group_id,
                    "track_role": role,
                })

        imported = parse_manual_serp_import(payload)
        first = await persist_manual_serp_import(
            engine=engine, redis=redis, email=email, imported=imported
        )
        assert first["duplicate"] is False, first
        assert first["snapshots_written"] == 2, first
        assert first["ranks"][asin_one]["organic_rank"] == 2, first
        assert first["ranks"][asin_one]["sponsored_rank"] == 1, first
        assert first["ranks"][asin_two]["organic_rank"] == 1, first
        assert first["ranks"][asin_two]["sponsored_rank"] is None, first
        assert first["organic_results_written"] == 2, first
        assert first["sponsored_results_written"] == 1, first

        replay = await persist_manual_serp_import(
            engine=engine, redis=redis, email=email, imported=imported
        )
        assert replay["duplicate"] is True, replay
        assert replay["batch_id"] == first["batch_id"], replay
        assert replay["snapshots_written"] == 2, replay

        conflicting_payload = deepcopy(payload)
        conflicting_payload["source_reference"] = f"conflicting-ci-serp-{unique}.json"
        conflict = parse_manual_serp_import(conflicting_payload)
        try:
            await persist_manual_serp_import(
                engine=engine, redis=redis, email=email, imported=conflict
            )
        except SerpImportConflict:
            pass
        else:
            raise AssertionError("a different import for the same keyword/marketplace/day was accepted")

        async with engine.begin() as conn:
            rows = await fetch_all(conn, """
                SELECT asin, organic_rank, sponsored_rank, source_type, import_batch_id
                FROM public.public_serp_snapshots
                WHERE keyword = :keyword AND marketplace = 'US' AND captured_date = :captured_date
                ORDER BY asin
            """, keyword=keyword, captured_date=captured_date)
            assert len(rows) == 2, rows
            assert all(row["source_type"] == "manual_import" for row in rows), rows
            by_asin = {row["asin"]: row for row in rows}
            assert by_asin[asin_one]["organic_rank"] == 2, rows
            assert by_asin[asin_one]["sponsored_rank"] == 1, rows
            assert by_asin[asin_two]["organic_rank"] == 1, rows
            assert by_asin[asin_two]["sponsored_rank"] is None, rows
            assert all(str(row["import_batch_id"]) == first["batch_id"] for row in rows), rows

            organic_results = await fetch_all(conn, """
                SELECT asin, organic_rank, sponsored_rank
                FROM public.serp_import_result_rows
                WHERE import_batch_id = :batch_id
                ORDER BY organic_rank NULLS LAST, sponsored_rank
            """, batch_id=first["batch_id"])
            result_by_asin = {row["asin"]: row for row in organic_results}
            assert result_by_asin[asin_one]["organic_rank"] == 2, organic_results
            assert result_by_asin[asin_one]["sponsored_rank"] == 1, organic_results
            assert result_by_asin[asin_two]["organic_rank"] == 1, organic_results
            assert result_by_asin[asin_two]["sponsored_rank"] is None, organic_results

            tracked = await fetch_all(conn, """
                SELECT asin, last_organic_rank, last_sponsored_rank
                FROM public.tracked_keywords tk
                JOIN public.tracked_asins ta ON ta.id = tk.tracked_asin_id
                WHERE ta.user_id = (SELECT id FROM public.tracker_users WHERE email = :email)
                ORDER BY asin
            """, email=email)
            tracked_by_asin = {row["asin"]: row for row in tracked}
            assert tracked_by_asin[asin_one]["last_organic_rank"] == 2, tracked
            assert tracked_by_asin[asin_one]["last_sponsored_rank"] == 1, tracked
            assert tracked_by_asin[asin_two]["last_organic_rank"] == 1, tracked
            assert tracked_by_asin[asin_two]["last_sponsored_rank"] is None, tracked

        assert await redis.get(done_key), "Redis daily completion marker was not stored"
        assert await redis.get(lock_key) is None, "Redis import lock was not released"
        print(json.dumps({
            "status": "passed",
            "snapshots_written": first["snapshots_written"],
            "organic_results_written": first["organic_results_written"],
            "sponsored_results_written": first["sponsored_results_written"],
            "replay_duplicate": replay["duplicate"],
            "conflicting_same_day_import_rejected": True,
            "redis_completion_marker": True,
        }))
    finally:
        async with engine.begin() as conn:
            # Rank history is delete-protected; this test opts in for its own cleanup only.
            await conn.execute(text("SET LOCAL rankmyasin.allow_rank_delete = 'on'"))
            await conn.execute(text("""
                DELETE FROM public.public_serp_snapshots
                WHERE keyword = :keyword AND marketplace = 'US' AND captured_date = :captured_date
            """), {"keyword": keyword, "captured_date": captured_date})
            await conn.execute(text("""
                DELETE FROM public.serp_import_batches
                WHERE keyword = :keyword AND marketplace = 'US' AND captured_date = :captured_date
            """), {"keyword": keyword, "captured_date": captured_date})
            await conn.execute(text("DELETE FROM public.tracker_users WHERE email = :email"),
                               {"email": email})
        await redis.delete(lock_key, done_key)
        await redis.aclose()
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(_run())
