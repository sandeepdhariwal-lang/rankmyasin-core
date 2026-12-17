from datetime import datetime, timedelta, timezone

from app.intentgraph_run import build_run, funnel_yield
from app.listing_push import FIELDS, build_patches, changed_fields
from app.push_gates import (Claim, FactLine, baseline_gate, fact_sheet_hash, freeze_gate, isolation_gate,
                            push_gates, truth_gate)

NOW = datetime(2026, 12, 20, tzinfo=timezone.utc)
LINES = {"F01", "F02", "F03"}


def claim(field="bullets", keys=("F01",), verdict="ENTAILED"):
    return Claim(field=field, text="Rated from 3 months", line_keys=list(keys), verdict=verdict, verdict_by="Sandeep")


def test_truth_gate_passes_when_every_field_is_backed():
    assert truth_gate(["bullets"], [claim()], LINES) == []


def test_truth_gate_blocks_without_fact_sheet():
    assert "no confirmed fact sheet" in truth_gate(["bullets"], [claim()], None)[0]


def test_truth_gate_blocks_unbacked_field_unknown_line_and_non_entailed():
    blocks = truth_gate(["bullets", "item_highlights"],
                        [claim(keys=("F09",)), claim(field="bullets", verdict="NEUTRAL")], LINES)
    text = " ".join(blocks)
    assert "'item_highlights' changes but has no claim" in text
    assert "F09" in text
    assert "NEUTRAL" in text


def test_truth_gate_blocks_claim_with_no_lines_or_for_untouched_field():
    blocks = truth_gate(["bullets"], [claim(keys=()), claim(field="title")], LINES)
    assert any("cites no fact sheet line" in b for b in blocks)
    assert any("does not touch" in b for b in blocks)


def test_freeze_isolation_and_baseline_gates():
    assert freeze_gate(NOW, NOW + timedelta(days=1))
    assert freeze_gate(NOW, NOW - timedelta(days=1)) == []
    assert freeze_gate(NOW, None) == []
    assert isolation_gate(1) and isolation_gate(0) == []
    assert baseline_gate(1) and baseline_gate(8) == []


def test_push_gates_collects_every_block():
    blocks = push_gates(now=NOW, changed_fields=["bullets"], claims=[claim(verdict="CONTRADICTED")],
                        fact_line_keys=LINES, active_freeze_until=NOW + timedelta(days=3),
                        other_open_experiments=1, sqp_weeks_loaded=1)
    assert {b.split(":")[0] for b in blocks} == {"TRUTH", "FREEZE", "ISOLATION", "BASELINE"}


def test_fact_sheet_hash_ignores_line_order():
    a = FactLine(line_key="F01", claim_text="Minimum age 3 months", evidence_type="SELLER_ATTESTED")
    b = FactLine(line_key="F02", claim_text="Tested to CPSIA", evidence_type="LAB_CERT")
    assert fact_sheet_hash([a, b]) == fact_sheet_hash([b, a])
    assert fact_sheet_hash([a]) != fact_sheet_hash([a, b])


def test_changed_fields_maps_patches_back_to_our_names():
    current = {"title": "Old", "bullets": ["a"]}
    patches = build_patches({"title": "New title", "bullets": ["a"]}, current, "ATVPDKIKX0DER")
    assert changed_fields(patches) == ["title"]
    assert set(FIELDS) >= {"title", "bullets", "item_highlights"}


def sqp(q, week, vol, ac, tc, ap, ps):
    return {"search_query": q, "week_start_date": week, "query_volume": vol, "asin_impressions": 10,
            "asin_clicks": ac, "total_clicks": tc, "asin_purchases": ap, "purchase_share": ps}


def test_funnel_yield_uses_percentage_shares():
    # click share 10/100 = 10%; purchase share 2 at 20% -> 10 market purchases -> 20%; yield 2.0
    assert funnel_yield([sqp("q", "2026-12-06", 100, 10, 100, 2, 20)]) == 2.0
    assert funnel_yield([sqp("q", "2026-12-06", 100, 0, 100, 0, 0)]) is None


def test_build_run_uses_latest_week_and_counts_weeks():
    rows = [sqp("wooden teether", "2026-11-29", 50, 5, 100, 1, 10),
            sqp("wooden teether", "2026-12-06", 80, 8, 100, 1, 10),
            sqp("teething toy", "2026-12-06", 200, 10, 200, 2, 20)]
    out = build_run(rows, {}, {"material": [{"value": "Beech Wood"}]}, "wooden teething toy")
    assert out["sqp_weeks_loaded"] == 2
    assert out["sqp_last_week"] == "2026-12-06"
    assert out["payload"]["queries"] == 2
    assert out["payload"]["not_computed"]["preventable_ppc_drag"]
