"""The weekly learning loop: IntentGraph's version of how a language model is trained.

  data        the searches shoppers really typed (SQP, loaded every Wednesday by the weekly run)
  predict     the engine labels a new batch E/S/N, and those answers are frozen before anyone judges it
  label       the brand owner judges the same searches
  test        frozen answers against the owner's: a fair score, because the engine had not seen the answers
  regression  today's engine on every judged search: did anything it used to get right break?
  improve     misses grouped by the rule that caused them, as the to-do list for the next engine change
  reward      did pushed listing changes win click and purchase share, against the brand's untouched listings?

The loop never edits its own rules, never writes to Amazon and never sets an experiment's verdict. Rule
changes still go through a pull request, and listing changes still need the owner's approval.

Half of each batch is picked at random and half where the engine is least sure. Only the random half counts
as the fair test: the hard half is chosen because it is hard, so scoring it would understate the engine.
"""
from __future__ import annotations

import json
import math
import os
import random
from collections.abc import Awaitable, Callable
from datetime import date, datetime, timedelta, timezone
from typing import Any

from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncEngine

from app.config import Settings, get_settings
from app.db import fetch_all, fetch_one, insert
from app.gold_eval import FIT_FROM_ESCI, asin_with_brand, label_queries, run_gold_eval
from app.intentgraph_run import ENGINE_RELEASE, _share_totals

POOL_WEEKS = 10            # searches considered: the last 10 loaded weeks
HARD_POOL = 40             # most-shown unjudged searches the hard half is chosen from
JUDGED_ENOUGH = 0.8        # score a batch once this share of it is judged
MAX_PER_REASON = 3         # hard picks per engine reason, so one weak rule cannot fill the batch
MIN_OUTCOME_CLICKS = 30    # fewer clicks than this on either side is too little to read
MIN_OUTCOME_WEEKS = 2


# ---------------------------------------------------------------- pure parts
def reason_group(reason: str | None) -> str:
    """'another wood: maple' -> 'another wood'; "claim 'organic' is not on ..." -> 'claim'."""
    r = (reason or "unknown").split(":")[0].strip()
    return "claim" if r.startswith("claim ") else r


def split_pool(pool: list[dict], size: int, seed: str) -> tuple[list[str], list[str]]:
    """pool: unjudged searches, most shown first. Returns (random picks, candidates for the hard picks)."""
    queries = [p["search_query"] for p in pool]
    fair = random.Random(seed).sample(queries, min(size - size // 2, len(queries)))
    taken = set(fair)
    return fair, [q for q in queries if q not in taken][:HARD_POOL]


def pick_hard(candidates: list[str], labels: dict[str, dict], n: int) -> list[str]:
    """The searches the engine is least sure of: low confidence, or an owner rule overruling the ESCI label."""
    def doubt(q: str) -> float:
        lab = labels[q]
        return 1 - float(lab["confidence"]) + (0.5 if FIT_FROM_ESCI[lab["esci_label"]] != lab["fit"] else 0)

    ranked = sorted((q for q in candidates if q in labels), key=doubt, reverse=True)
    out, per_reason = [], {}
    for q in ranked:
        g = reason_group(labels[q]["fit_reason"])
        if len(out) < n and per_reason.get(g, 0) < MAX_PER_REASON:
            out.append(q)
            per_reason[g] = per_reason.get(g, 0) + 1
    for q in ranked:  # too few distinct reasons: fill up with the next most doubtful
        if len(out) < n and q not in out:
            out.append(q)
    return out


def wilson(agree: int, n: int) -> list[float] | None:
    """95% range for an agreement rate; honest about how little 10 judgments can prove."""
    if not n:
        return None
    z, p = 1.96, agree / n
    mid, half = p + z * z / (2 * n), z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return [round((mid - half) / (1 + z * z / n), 3), round((mid + half) / (1 + z * z / n), 3)]


def score_batch(items: list[dict], judged: dict[str, str]) -> dict[str, Any]:
    """Frozen engine answers against the owner's. judged: search_query -> E/S/N."""
    out: dict[str, Any] = {}
    for pick in ("random", "hard"):
        rows = [i for i in items if i["pick"] == pick and i["search_query"] in judged]
        agree = sum(i["engine_fit"] == judged[i["search_query"]] for i in rows)
        out[pick] = {"n": len(rows), "agree": agree, "agreement": round(agree / len(rows), 3) if rows else None}
    out["misses"] = [{"search_query": i["search_query"], "pick": i["pick"], "engine_fit": i["engine_fit"],
                      "owner_fit": judged[i["search_query"]], "fit_reason": i["fit_reason"]}
                     for i in items if i["search_query"] in judged and i["engine_fit"] != judged[i["search_query"]]]
    out["not_judged"] = [i["search_query"] for i in items if i["search_query"] not in judged]
    return out


def find_regressions(before: list[dict] | None, now: list[dict]) -> list[dict]:
    """Searches the engine used to get right and now gets wrong, leaving out ones the owner re-judged."""
    was = {r["search_query"]: r for r in before or []}
    return [{"search_query": r["search_query"], "owner_fit": r["gold_fit"], "engine_fit": r["engine_fit"],
             "fit_reason": r.get("fit_reason")}
            for r in now if r["agree"] is False and (p := was.get(r["search_query"]))
            and p["agree"] and p["gold_fit"] == r["gold_fit"]]


def group_misses(rows: list[dict]) -> list[dict]:
    """Current misses over the whole gold set, grouped by what the engine based its answer on, biggest first."""
    groups: dict[tuple, list[str]] = {}
    for r in rows:
        if r["agree"] is False:
            key = (r["gold_fit"], r["engine_fit"], reason_group(r.get("fit_reason")))
            groups.setdefault(key, []).append(r["search_query"])
    return [{"owner_fit": k[0], "engine_fit": k[1], "engine_reason": k[2], "count": len(q), "searches": sorted(q)}
            for k, q in sorted(groups.items(), key=lambda kv: (-len(kv[1]), kv[0]))]


def _side(rows: list[dict], first: date | None, last: date | None) -> dict[str, Any]:
    """Click and purchase share over the full weeks that start in [first, last]."""
    rows = [r for r in rows if (not first or r["week_start_date"] >= first)
            and (not last or r["week_start_date"] <= last)]
    ac, tc, ap, tp = _share_totals(rows)
    return {"weeks": len({r["week_start_date"] for r in rows}), "clicks": int(ac), "purchases": int(ap),
            "click_share_pct": round(100 * ac / tc, 3) if tc else None,
            "purchase_share_pct": round(100 * ap / tp, 3) if tp else None}


def _lift(before: dict, after: dict, key: str) -> float | None:
    b, a = before[key], after[key]
    return round(a / b - 1, 3) if b and a is not None else None


def read_outcome(applied: date, treated: list[dict], controls: list[dict]) -> dict[str, Any]:
    """Before and after a push, on full weeks only (the week of the push is left out), for the changed ASIN and
    for the brand's unchanged ASINs. lift_vs_controls is what remains after the season's effect on both."""
    # SQP weeks start on Sunday. The push week is the one that contains the push date.
    push_week = applied - timedelta(days=(applied.weekday() + 1) % 7)
    out: dict[str, Any] = {}
    for name, rows in (("changed", treated), ("controls", controls)):
        b = _side(rows, None, push_week - timedelta(days=7))
        a = _side(rows, push_week + timedelta(days=7), None)
        out[name] = {"before": b, "after": a, "click_share_lift": _lift(b, a, "click_share_pct"),
                     "purchase_share_lift": _lift(b, a, "purchase_share_pct")}
    t, c = out["changed"], out["controls"]
    enough = (t["after"]["weeks"] >= MIN_OUTCOME_WEEKS
              and min(t["before"]["clicks"], t["after"]["clicks"]) >= MIN_OUTCOME_CLICKS)
    out["readable"] = enough
    out["lift_vs_controls"] = {
        k: round((1 + t[f"{k}_lift"]) / (1 + c[f"{k}_lift"]) - 1, 3)
        if enough and t[f"{k}_lift"] is not None and c[f"{k}_lift"] not in (None, -1) else None
        for k in ("click_share", "purchase_share")}
    return out


# ---------------------------------------------------------------- database and engine
async def enrolled_asins(engine: AsyncEngine, brand: str) -> list[str]:
    """Own ASINs the owner has started judging. A new ASIN joins through POST /asins/{asin}/learning/run."""
    async with engine.begin() as conn:
        rows = await fetch_all(conn, """
            SELECT a.asin FROM public.asins a JOIN public.tenants t USING (tenant_id)
            WHERE t.brand_name=:b AND t.is_active AND NOT a.is_competitor
              AND (EXISTS (SELECT 1 FROM public.gold_judgments g WHERE g.asin_id=a.asin_id)
                   OR EXISTS (SELECT 1 FROM public.learning_cycles l WHERE l.asin_id=a.asin_id))
            ORDER BY a.asin""", b=brand)
    return [r["asin"] for r in rows]


async def live_listing(s: Settings, asin: str) -> dict[str, Any]:
    """The listing as Amazon holds it now (read-only), or the test file in fixture mode."""
    if s.INGEST_MODE == "sp_api":
        from app.listing_push import ListingPusher
        return await ListingPusher(s).find(asin)
    if s.INGEST_MODE == "fixture":
        from app.layers.layer1_ingest import load_fixture
        pdp = load_fixture(asin)["pdp"]
        return {"current": pdp, "attributes": pdp.get("raw_attributes") or {}}
    raise LookupError("the learning loop needs INGEST_MODE=sp_api")


async def _open_cycle(engine: AsyncEngine, asin_id) -> dict | None:
    async with engine.begin() as conn:
        return await fetch_one(conn, """SELECT * FROM public.learning_cycles
                                        WHERE asin_id=:a AND status='awaiting_judgments'""", a=asin_id)


async def _judged(engine: AsyncEngine, asin_id, queries: list[str]) -> dict[str, str]:
    async with engine.begin() as conn:
        rows = await fetch_all(conn, """SELECT lower(search_query) AS q, fit FROM public.gold_judgments
                                        WHERE asin_id=:a AND lower(search_query) = ANY(:qs)""",
                               a=asin_id, qs=[q.lower() for q in queries])
    by_low = {r["q"]: r["fit"] for r in rows}
    return {q: by_low[q.lower()] for q in queries if q.lower() in by_low}


async def _outcomes(engine: AsyncEngine, a: dict) -> list[dict]:
    """Read every pushed change of this ASIN whose measurement window has ended."""
    async with engine.begin() as conn:
        changes = await fetch_all(conn, """
            SELECT change_id, applied_at, experiment_status, note FROM public.listing_changes
            WHERE asin_id=:a AND applied_at IS NOT NULL AND freeze_until < now()
              AND experiment_status IN ('ACTIVE_MEASURING','VALIDATED_WIN','NEUTRAL','REGRESSION')
            ORDER BY applied_at""", a=a["asin_id"])
        if not changes:
            return []
        rows = await fetch_all(conn, """
            SELECT q.*, EXISTS (SELECT 1 FROM public.listing_changes c
                                WHERE c.asin_id=q.asin_id AND c.applied_at IS NOT NULL) AS was_changed
            FROM public.sp_api_sqp_weekly q JOIN public.asins x USING (asin_id)
            WHERE q.tenant_id=:t AND NOT x.is_competitor AND q.week_start_date < current_date - 6""", t=a["tenant_id"])
    treated = [r for r in rows if r["asin_id"] == a["asin_id"]]
    controls = [r for r in rows if not r["was_changed"]]
    out = []
    for i, c in enumerate(changes):
        # Only the weeks between the previous push and the next one, so no result includes another change.
        start = changes[i - 1]["applied_at"].date() if i else None
        end = changes[i + 1]["applied_at"].date() if i + 1 < len(changes) else None

        def between(r: dict, start=start, end=end) -> bool:
            w = r["week_start_date"]
            return (not start or w > start) and (not end or w + timedelta(days=6) < end)

        out.append({"change_id": str(c["change_id"]), "applied_on": c["applied_at"].date().isoformat(),
                    "note": c["note"], "recorded_status": c["experiment_status"],
                    **read_outcome(c["applied_at"].date(), [r for r in treated if between(r)],
                                   [r for r in controls if between(r)])})
    return out


async def _score(engine: AsyncEngine, redis: Redis, a: dict, cycle: dict, judged: dict[str, str],
                 live: dict) -> dict[str, Any]:
    async with engine.begin() as conn:
        prev = await fetch_one(conn, """SELECT agreement, result FROM public.gold_eval_runs WHERE asin_id=:a
                                        ORDER BY created_at DESC LIMIT 1""", a=a["asin_id"])
        past = await fetch_all(conn, """SELECT result FROM public.learning_cycles
                                        WHERE asin_id=:a AND status='scored'""", a=a["asin_id"])
    batch = score_batch(cycle["items"], judged)
    n = batch["random"]["n"] + sum(p["result"]["test"]["random"]["n"] for p in past)
    agree = batch["random"]["agree"] + sum(p["result"]["test"]["random"]["agree"] for p in past)
    now = await run_gold_eval(engine, redis, a["asin"], live, budget_usd=get_settings().LEARNING_BUDGET_USD)
    result = {
        "test": batch,
        "fair_test_all_batches": {"n": n, "agree": agree, "agreement": round(agree / n, 3) if n else None,
                                  "range_95": wilson(agree, n)},
        "gold_set": {"n": now["scored"], "agree": now["agree"],
                     "agreement": now["agreement"],
                     "previous_agreement": float(prev["agreement"]) if prev and prev["agreement"] is not None else None},
        "regressions": find_regressions(prev["result"].get("rows") if prev else None, now["rows"]),
        "to_fix": group_misses(now["rows"]),
        "outcomes": await _outcomes(engine, a),
    }
    async with engine.begin() as conn:
        await fetch_one(conn, """UPDATE public.learning_cycles SET status='scored', scored_at=now(),
                                   result=CAST(:r AS jsonb) WHERE cycle_id=:c RETURNING cycle_id""",
                        r=_json(result), c=cycle["cycle_id"])
    return result


def _json(v: Any) -> str:
    return json.dumps(v, ensure_ascii=False, default=str)


async def _open(engine: AsyncEngine, redis: Redis, a: dict, live: dict) -> dict[str, Any]:
    s = get_settings()
    async with engine.begin() as conn:
        pool = await fetch_all(conn, """
            SELECT q.search_query, sum(q.asin_impressions) AS impressions, sum(q.asin_clicks) AS clicks,
                   sum(q.asin_purchases) AS purchases, sum(q.query_volume) AS searches
            FROM public.sp_api_sqp_weekly q
            WHERE q.asin_id=:a
              AND q.week_start_date > (SELECT max(week_start_date) FROM public.sp_api_sqp_weekly WHERE asin_id=:a)
                                      - CAST(:days AS integer)
              AND NOT EXISTS (SELECT 1 FROM public.gold_judgments g
                              WHERE g.asin_id=q.asin_id AND lower(g.search_query)=lower(q.search_query))
              AND NOT EXISTS (SELECT 1 FROM public.learning_cycles l, jsonb_array_elements(l.items) i
                              WHERE l.asin_id=q.asin_id AND lower(i->>'search_query')=lower(q.search_query))
            GROUP BY q.search_query HAVING sum(q.asin_impressions) > 0
            ORDER BY impressions DESC, q.search_query""", a=a["asin_id"], days=7 * POOL_WEEKS)
        last = await fetch_one(conn, """
            SELECT greatest((SELECT coalesce(max(batch),0) FROM public.gold_judgments WHERE asin_id=:a),
                            (SELECT coalesce(max(batch),0) FROM public.learning_cycles WHERE asin_id=:a)) AS b""",
                               a=a["asin_id"])
    if not pool:
        return {"status": "no_new_searches"}
    batch = last["b"] + 1
    size = s.LEARNING_BATCH_SIZE
    fair, rest = split_pool(pool, size, f"{a['asin']}:{batch}")
    out = await label_queries(engine, redis, a, live, fair + rest, run_mode="learning_loop",
                              budget_usd=s.LEARNING_BUDGET_USD)
    hard = pick_hard(rest, out["labels"], size - len(fair))
    stats = {p["search_query"]: p for p in pool}
    items = []
    for q in fair + hard:
        lab = out["labels"][q]
        items.append({"search_query": q, "pick": "random" if q in fair else "hard", "engine_fit": lab["fit"],
                      "fit_reason": lab["fit_reason"], "engine_esci": lab["esci_label"],
                      "confidence": lab["confidence"],
                      **{k: int(stats[q][k] or 0) for k in ("impressions", "clicks", "purchases", "searches")}})
    random.Random(f"order:{a['asin']}:{batch}").shuffle(items)  # don't show the owner which half is which
    async with engine.begin() as conn:
        cycle_id = await insert(conn, "learning_cycles", {
            "tenant_id": a["tenant_id"], "asin_id": a["asin_id"], "pipeline_run_id": out["run_id"], "batch": batch,
            "engine_release": ENGINE_RELEASE, "engine_commit": os.environ.get("RAILWAY_GIT_COMMIT_SHA"),
            "items": items}, returning="cycle_id", on_conflict="ON CONFLICT DO NOTHING")
    if not cycle_id:
        return {"status": "already_open"}
    return {"status": "opened", "batch": batch, "searches": [i["search_query"] for i in items]}


async def run_step(engine: AsyncEngine, redis: Redis, asin: str, live: Callable[[], Awaitable[dict]],
                   open_new: bool) -> dict[str, Any]:
    """Score the open batch if enough of it is judged; then, when open_new, open the next one.
    A batch still waiting for judgments blocks a new one, so they never pile up on the owner."""
    a = await asin_with_brand(engine, asin)
    out: dict[str, Any] = {"asin": asin, "scored": None, "opened": None}
    cycle = await _open_cycle(engine, a["asin_id"])
    listing = None
    if cycle:
        judged = await _judged(engine, a["asin_id"], [i["search_query"] for i in cycle["items"]])
        if len(judged) < math.ceil(JUDGED_ENOUGH * len(cycle["items"])):
            return {**out, "waiting": {"batch": cycle["batch"], "judged": len(judged), "of": len(cycle["items"])}}
        listing = await live()
        out["scored"] = {"batch": cycle["batch"], **await _score(engine, redis, a, cycle, judged, listing)}
    if open_new:
        out["opened"] = await _open(engine, redis, a, listing or await live())
    return out


async def report(engine: AsyncEngine, asin_id, asin: str) -> dict[str, Any]:
    async with engine.begin() as conn:
        rows = await fetch_all(conn, """SELECT batch, status, engine_release, engine_commit, items, result, opened_at,
                                               scored_at FROM public.learning_cycles WHERE asin_id=:a
                                        ORDER BY batch DESC LIMIT 12""", a=asin_id)
    waiting = next((r for r in rows if r["status"] == "awaiting_judgments"), None)
    return {
        "asin": asin,
        # The engine's own answers stay out of this until the batch is scored, so they can't sway the owner.
        "waiting_for_judgments": {
            "batch": waiting["batch"], "opened_at": waiting["opened_at"],
            "days_open": (datetime.now(timezone.utc) - waiting["opened_at"]).days,
            "searches": [{k: i[k] for k in ("search_query", "impressions", "clicks", "purchases", "searches")}
                         for i in waiting["items"]]} if waiting else None,
        "scored": [{"batch": r["batch"], "scored_at": r["scored_at"], "engine_commit": r["engine_commit"],
                    **r["result"]} for r in rows if r["status"] == "scored"],
    }
