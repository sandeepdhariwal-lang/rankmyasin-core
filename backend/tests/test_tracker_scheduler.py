"""Daily test crawl on the tracker service."""
from __future__ import annotations

import asyncio
from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from fastapi.responses import JSONResponse
from pydantic import SecretStr

from app import serp_import_api, tracker_scheduler as ts
from app.config import Settings

IST = ZoneInfo("Asia/Kolkata")


def _settings(**kw) -> Settings:
    return Settings(DATABASE_URL=SecretStr("postgresql://u:p@localhost/x"), _env_file=None, **kw)


def test_next_run_later_today_and_tomorrow():
    assert ts.next_run(datetime(2026, 12, 24, 8, 0, tzinfo=IST), "09:00", IST) == datetime(2026, 12, 24, 9, 0, tzinfo=IST)
    assert ts.next_run(datetime(2026, 12, 24, 9, 0, tzinfo=IST), "09:00", IST) == datetime(2026, 12, 25, 9, 0, tzinfo=IST)
    utc_now = datetime(2026, 12, 24, 4, 0, tzinfo=ZoneInfo("UTC"))  # 09:30 IST
    assert ts.next_run(utc_now, "09:00", IST) == datetime(2026, 12, 25, 9, 0, tzinfo=IST)


def test_passed_today():
    assert not ts.passed_today(datetime(2026, 12, 24, 8, 59, tzinfo=IST), "09:00", IST)
    assert ts.passed_today(datetime(2026, 12, 24, 9, 0, tzinfo=IST), "09:00", IST)


def test_build_request_page_one_single_target():
    body = ts.build_request(_settings(DAILY_CRAWL_ENABLED=True, DAILY_CRAWL_EMAIL="Owner@Example.com",
                                      DAILY_CRAWL_ASIN="b0dh4kzmp5", DAILY_CRAWL_KEYWORD=" wooden teether "))
    assert body.target_asins == ["B0DH4KZMP5"]
    assert body.keyword == "wooden teether"
    assert body.email == "owner@example.com"
    assert body.pages == 1 and body.marketplace == "US"


def test_build_request_refuses_missing_target():
    assert ts.build_request(_settings(DAILY_CRAWL_ENABLED=True, DAILY_CRAWL_EMAIL="a@b.co")) is None


def _app():
    return SimpleNamespace(state=SimpleNamespace(engine=object(), redis=object()))


def _body():
    return ts.build_request(_settings(DAILY_CRAWL_EMAIL="a@b.co", DAILY_CRAWL_ASIN="B0DH4KZMP5",
                                      DAILY_CRAWL_KEYWORD="wooden teether"))


def test_run_once_uses_shared_collection_path(monkeypatch):
    seen = {}

    async def fake(body, *, engine, redis):
        seen["body"] = body
        return JSONResponse(status_code=201, content={})

    monkeypatch.setattr(serp_import_api, "run_provider_collection", fake)
    out = asyncio.run(ts.run_once(_app(), _body()))
    assert out == {"status": 201, "result": "collected"}
    assert seen["body"].pages == 1


def test_run_once_never_raises(monkeypatch):
    async def already_done(body, *, engine, redis):
        raise HTTPException(409, "a provider collection for this keyword already completed today")

    async def boom(body, *, engine, redis):
        raise RuntimeError("network down")

    monkeypatch.setattr(serp_import_api, "run_provider_collection", already_done)
    assert asyncio.run(ts.run_once(_app(), _body()))["status"] == 409
    monkeypatch.setattr(serp_import_api, "run_provider_collection", boom)
    assert asyncio.run(ts.run_once(_app(), _body()))["status"] is None


def test_twelve_hour_schedule():
    at = "23:45"
    assert ts.next_run(datetime(2026, 12, 25, 5, 0, tzinfo=IST), at, IST, 12) == datetime(2026, 12, 25, 11, 45, tzinfo=IST)
    assert ts.next_run(datetime(2026, 12, 25, 11, 45, tzinfo=IST), at, IST, 12) == datetime(2026, 12, 25, 23, 45, tzinfo=IST)
    assert ts.last_run(datetime(2026, 12, 25, 5, 0, tzinfo=IST), at, IST, 12) == datetime(2026, 12, 24, 23, 45, tzinfo=IST)
    assert ts.next_run(datetime(2026, 12, 25, 5, 0, tzinfo=IST), at, IST, 24) == datetime(2026, 12, 25, 23, 45, tzinfo=IST)


def test_slot_start():
    assert ts.slot_start(datetime(2026, 12, 25, 11, 45, tzinfo=IST), IST) == datetime(2026, 12, 25, 0, 0, tzinfo=IST)
    assert ts.slot_start(datetime(2026, 12, 24, 23, 45, tzinfo=IST), IST) == datetime(2026, 12, 24, 12, 0, tzinfo=IST)


def test_run_sample_never_raises(monkeypatch):
    async def busy(body, *, engine, redis, slot_start):
        raise HTTPException(409, "a rank sample for this keyword already exists for this 12-hour slot")

    monkeypatch.setattr(serp_import_api, "run_rank_sample", busy)
    slot = datetime(2026, 12, 25, 0, 0, tzinfo=IST)
    assert asyncio.run(ts.run_sample(_app(), _body(), slot))["status"] == 409
