import os
from datetime import date

os.environ.setdefault("DATABASE_URL", "postgresql://u:p@localhost:5432/db")

from app.config import get_settings  # noqa: E402
from app.layers.layer1_ingest import last_full_week  # noqa: E402


def test_weekly_jobs_run_on_wednesday_with_the_loop_after_the_load():
    from app.worker import celery_app
    s = get_settings()
    load, loop = (celery_app.conf.beat_schedule[k]["schedule"] for k in ("weekly-delta", "learning-loop"))
    assert load.day_of_week == loop.day_of_week == {3}  # cron: Sunday is 0
    assert load.hour == {s.BEAT_HOUR} and loop.hour == {s.LEARNING_HOUR} and s.LEARNING_HOUR > s.BEAT_HOUR


def test_a_wednesday_run_asks_for_the_week_that_ended_on_saturday():
    assert last_full_week(date(2026, 12, 30)) == (date(2026, 12, 20), date(2026, 12, 26))
