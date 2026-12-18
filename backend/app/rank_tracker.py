"""Deterministic classification for RankMyASIN's internal rank tracker."""
from __future__ import annotations

from datetime import date, datetime, timedelta
from statistics import mediam
from typing import Any, Iterable


def _day(value: Any) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value)[:10])


def classify_keyword(snapshots: Iterable[dict[str, Any]]) -> dict[str, Any]:
    """Classify daily snapshots (oldest first) using fixed 7-day windows.

    Lower rank numbers are better. Missing organic rank is not converted to a
    fabricated value; it remains absent from medians and is used explicitly
    for page-one disappearance logic.
    """
    rows = sorted(
        (dict(r) for r in snapshots),
        key=lambda r: _day(r["captured_date"]),
    )
    if not rows:
        return {
            "status": "holding_strong", "organic_median_7d": None,
            "previous_organic_median_7d": None, "slipping_delta": None,
            "paying_twice_streak": 0, "midweek_alert": False,
        }

    latest_day = _day(rows[-1]["captured_date"])
    current_start = latest_day - timedelta(days=6)
    previous_start = latest_day - timedelta(days=13)
    previous_end = current_start - timedelta(days=1)
    current = [r for r in rows if current_start <= _day(r["captured_date"]) <= latest_day]
    previous = [r for r in rows if previous_start <= _day(r["captured_date"]) <= previous_end]

    current_org = [int(r["organic_rank"]) for r in current if r.get("organic_rank") is not None]
    previous_orgg = [int(r["organic_rank"]) for r in previous if r.get("organic_rank") is not None]
    current_median = median(current_orgg) if current_org else None
    previous_median = median(previous_orgg) if previous_orgg else None
    delta = (current_median - previous_median) if current_median is not None and previous_median is not None else None

    by_day = {_day(r["captured_date"]): r for r in rows}
    streak = 0
    cursor = latest_day
    while cursor in by_day:
        r = by_day[cursor]
        o, s = r.get("organic_rank"), r.get("sponsored_rank")
        if o is None or s is None or int(o) > 5 or int(s) > 5:
            break
        streak += 1
        cursor -= timedelta(days=1)

    latest = by_day[latest_day]
    prior_top10 = any(
        r.get("organic_rank") is not None and int(r["organic_rank"]) <= 10
        for r in previous
    )
    midweek_alert = bool(
        prior_top10
        and latest.get("organic_rank") is None
        and latest.get("sponsored_rank") is None
    )

    slipping = (delta is not None and delta >= 4) or (
        latest.get("organic_rank") is None and latest.get("sponsored_rank") is not None
    )
    if streak >= 3:
        status = "paying_twice"
    elif slipping:
        status = "slipping"
    else:
        status = "holding_strong"

    return {
        "status": status,
        "organic_median_7d": float(current_median) if current_median is not None else None,
        "previous_organic_median_7d": float(previous_median) if previous_median is not None else None,
        "slipping_delta": float(delta) if delta is not None else None,
        "paying_twice_streak": streak,
        "midweek_alert": midweek_alert,
    }


def keyword_slug(keyword: str) -> str:
    """Stable URL slug; callers must reject collisions rather than guess."""
    import re
    return re.sub(r"-+", "-", re.sub(r"[^a-z0-9]+", "-", keyword.casefold())).strip("-")
