from datetime import date, timedelta

from app.rank_tracker import classify_keyword, keyword_slug


def series(start, organic, sponsored=None):
    sponsored = sponsored or [None] * len(organic)
    return [
        {"captured_date": start + timedelta(days=i), "organic_rank": o, "sponsored_rank": s}
        for i, (o, s) in enumerate(zip(organic, sponsored))
    ]


def test_paying_twice_requires_three_consecutive_days():
    rows = series(date(2026, 1, 1), [4, 4, 4], [3, 3, 3])
    assert classify_keyword(rows)["status"] == "paying_twice"
    assert classify_keyword(rows)["paying_twice_streak"] == 3


def test_two_days_is_not_paying_twice():
    rows = series(date(2026, 1, 1), [4, 4], [3, 3])
    assert classify_keyword(rows)["status"] == "holding_strong"


def test_normal_two_spot_jitter_does_not_trigger_slipping():
    rows = series(date(2026, 1, 1), [10] * 7 + [12] * 7)
    result = classify_keyword(rows)
    assert result["slipping_delta"] == 2
    assert result["status"] == "holding_strong"


def test_four_spot_decline_triggers_slipping():
    rows = series(date(2026, 1, 1), [8] * 7 + [12] * 7)
    assert classify_keyword(rows)["status"] == "slipping"


def test_midweek_alert_when_top_ten_organic_disappears_but_sponsored_remains():
    rows = series(date(2026, 1, 1), [8] * 7 + [None] * 7, [None] * 13 + [6])
    result = classify_keyword(rows)
    assert result["status"] == "slipping"
    assert result["midweek_alert"] is True


def test_organic_off_page_one_with_sponsored_presence_is_slipping():
    rows = series(date(2026, 1, 1), [8] * 7 + [11] * 7, [None] * 13 + [4])
    assert classify_keyword(rows)["status"] == "slipping"


def test_midweek_alert_requires_prior_top_ten_and_organic_loss_from_page_one():
    rows = series(date(2026, 1, 1), [8] * 7 + [None] * 7)
    assert classify_keyword(rows)["midweek_alert"] is True


def test_midweek_alert_when_rank_falls_below_page_one():
    rows = series(date(2026, 1, 1), [8] * 7 + [11] * 7)
    assert classify_keyword(rows)["midweek_alert"] is True


def test_keyword_slug_is_stable():
    assert keyword_slug("Wooden Baby Rattle — Natural") == "wooden-baby-rattle-natural"
