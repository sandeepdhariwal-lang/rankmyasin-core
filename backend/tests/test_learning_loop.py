from datetime import date, timedelta

from app.learning_loop import (find_regressions, group_misses, pick_hard, read_outcome, reason_group, score_batch,
                               split_pool, wilson)


def lab(fit, esci="E", conf=0.9, reason="ESCI E"):
    return {"fit": fit, "esci_label": esci, "confidence": conf, "fit_reason": reason}


def test_split_pool_is_repeatable_and_does_not_overlap():
    pool = [{"search_query": f"q{i}"} for i in range(100)]
    fair, rest = split_pool(pool, 20, "ASIN:4")
    assert len(fair) == 10 and len(rest) == 40 and not set(fair) & set(rest)
    assert split_pool(pool, 20, "ASIN:4") == (fair, rest)
    assert split_pool(pool, 20, "ASIN:5")[0] != fair


def test_split_pool_with_few_searches():
    fair, rest = split_pool([{"search_query": "a"}, {"search_query": "b"}], 20, "x")
    assert sorted(fair) == ["a", "b"] and rest == []


def test_pick_hard_prefers_doubt_and_spreads_reasons():
    labels = {f"w{i}": lab("S", conf=0.5, reason=f"another wood: {i}") for i in range(6)}
    labels["sure"] = lab("E", conf=0.99)
    labels["overruled"] = lab("N", conf=0.6, reason="another brand: x")
    got = pick_hard(list(labels), labels, 4)
    assert "overruled" in got and "sure" not in got
    assert sum(q.startswith("w") for q in got) == 3
    assert len(pick_hard(list(labels), labels, 7)) == 7  # still fills the batch when reasons run out


def test_reason_group():
    assert reason_group("another wood: maple") == "another wood"
    assert reason_group("claim 'organic' is not on the listing or fact sheet") == "claim"
    assert reason_group(None) == "unknown"


def test_score_batch_keeps_the_fair_half_apart():
    items = [{"search_query": q, "pick": p, "engine_fit": f, "fit_reason": "ESCI E"}
             for q, p, f in (("a", "random", "E"), ("b", "random", "E"), ("c", "hard", "S"), ("d", "hard", "N"))]
    r = score_batch(items, {"a": "E", "b": "S", "c": "S"})
    assert r["random"] == {"n": 2, "agree": 1, "agreement": 0.5}
    assert r["hard"] == {"n": 1, "agree": 1, "agreement": 1.0}
    assert [m["search_query"] for m in r["misses"]] == ["b"] and r["not_judged"] == ["d"]


def test_wilson_range():
    lo, hi = wilson(9, 10)
    assert 0.59 < lo < 0.61 and 0.98 < hi < 0.99
    assert wilson(0, 0) is None


def row(q, gold, engine, reason="ESCI E"):
    return {"search_query": q, "gold_fit": gold, "engine_fit": engine, "agree": gold == engine, "fit_reason": reason}


def test_regressions_ignore_rejudged_and_new_searches():
    before = [row("broke", "E", "E"), row("rejudged", "E", "E"), row("always wrong", "N", "E")]
    now = [row("broke", "E", "S"), row("rejudged", "S", "E"), row("always wrong", "N", "E"), row("new", "E", "N")]
    assert [r["search_query"] for r in find_regressions(before, now)] == ["broke"]
    assert find_regressions(None, now) == []


def test_group_misses_biggest_first():
    rows = [row("a", "N", "S", "another wood: maple"), row("b", "N", "S", "another wood: oak"), row("c", "E", "S"),
            row("d", "E", "E")]
    g = group_misses(rows)
    assert [(x["engine_reason"], x["count"]) for x in g] == [("another wood", 2), ("ESCI E", 1)]


APPLIED = date(2026, 12, 16)  # a Wednesday; its SQP week starts Sunday 13 Dec


def weeks(start, n, clicks, total, purchases=5, share=10.0):
    return [{"week_start_date": start + timedelta(days=7 * i), "asin_clicks": clicks, "total_clicks": total,
             "asin_purchases": purchases, "purchase_share": share} for i in range(n)]


def test_outcome_leaves_out_the_push_week_and_nets_off_the_season():
    before, push, after = date(2026, 11, 29), date(2026, 12, 13), date(2026, 12, 20)
    treated = weeks(before, 2, 50, 1000) + weeks(push, 1, 999, 1000) + weeks(after, 2, 90, 1000)
    controls = weeks(before, 2, 50, 1000) + weeks(after, 2, 60, 1000)
    r = read_outcome(APPLIED, treated, controls)
    assert r["changed"]["before"]["weeks"] == 2 and r["changed"]["after"]["clicks"] == 180
    assert r["changed"]["click_share_lift"] == 0.8 and r["controls"]["click_share_lift"] == 0.2
    assert r["readable"] and r["lift_vs_controls"]["click_share"] == 0.5
    assert r["lift_vs_controls"]["purchase_share"] == 0.0


def test_outcome_with_little_data_gives_no_lift():
    treated = weeks(date(2026, 11, 29), 2, 4, 1000) + weeks(date(2026, 12, 20), 2, 9, 1000)
    r = read_outcome(APPLIED, treated, treated)
    assert not r["readable"] and r["lift_vs_controls"] == {"click_share": None, "purchase_share": None}
