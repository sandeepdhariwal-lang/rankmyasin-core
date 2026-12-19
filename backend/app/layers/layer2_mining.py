"""Layer 2: review friction (2A), query intent with cache (2B), FAPAT (2C), LSGT brand graph (2D)."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
from collections import defaultdict
from itertools import combinations

from sqlalchemy import text

from app.context import RunContext
from app.db import chunks, fetch_all, insert
from app.prompts import FRICTION_MAP_SYSTEM, FRICTION_REDUCE_SYSTEM, INTENT_SYSTEM

log = logging.getLogger(__name__)

# ============================================================ 2A review friction
THEME_RULES = [  # fixture-mode clustering: (label, type, severity, regex, pdp fix)
    ("wood roughens after washing", "friction", "medium", r"rough|fuzzy|splinter",
     "Add care steps: wipe the wood with a damp cloth, air dry, and condition occasionally with food-safe oil."),
    ("water trapped / mold concern", "friction", "high", r"mold|mould|trapped|dry it",
     "Explain how the petals and ring are joined and how to dry them fully after cleaning."),
    ("odor out of the box", "friction", "medium", r"smell|odor|odour",
     "Mention washing before first use and that the silicone is food-grade."),
    ("size / reach for molars", "friction", "low", r"too big|back molars|back gums|reach",
     "State the petal size and which teeth it reaches."),
    ("freezer / dishwasher unclear", "question", "medium", r"freez|fridge|dishwasher|cold",
     "State plainly: silicone can be chilled in the fridge; do not freeze or dishwash the wood."),
    ("wood finish question", "question", "low", r"finish|oil|wax|varnish",
     "State that the beechwood is unfinished (no oils or varnish)."),
    ("age suitability question", "question", "low", r"what age|age is",
     "Put the age grade (3+ months) in the title and first bullet."),
    ("easy for small hands to grip", "delight", "low", r"grip|hold|little hands|lightweight|light and",
     "Lead a bullet with the weight and ring diameter to support grip claims."),
    ("gift-worthy design and packaging", "delight", "low", r"gift|packaging|cute|beautiful|design",
     "Mention gift-ready packaging in a bullet for baby-shower intent."),
    ("pleasant soft rattle", "delight", "low", r"rattle|sound",
     "Describe the rattle as soft and gentle."),
]


def _fixture_mentions(items: list[dict]) -> dict:
    mentions = []
    for it in items:
        body = f"{it.get('title') or ''} {it['body']}"
        for label, ttype, _sev, pat, _fix in THEME_RULES:
            m = re.search(pat, body, re.I)
            if m:
                sent = next((s for s in re.split(r"(?<=[.!?])\s+", it["body"]) if re.search(pat, s, re.I)), it["body"])
                senti = ((it.get("rating") or 3) - 3) / 2 if ttype != "question" else 0.0
                mentions.append({"external_id": it["external_id"], "theme": label, "theme_type": ttype,
                                 "sentiment": senti, "quote": sent[:160]})
    return {"mentions": mentions}


def _fixture_reduce(mentions: list[dict], total_items: int) -> dict:
    by = defaultdict(list)
    for m in mentions:
        by[m["theme"]].append(m)
    meta = {r[0]: r for r in THEME_RULES}
    clusters = []
    for label, ms in by.items():
        _l, ttype, sev, _p, fix = meta.get(label, (label, ms[0]["theme_type"], "low", "", None))
        clusters.append({"cluster_label": label, "theme_type": ttype,
                         "sentiment": round(sum(m["sentiment"] for m in ms) / len(ms), 3),
                         "mention_count": len(ms), "severity": sev,
                         "representative_quotes": [m["quote"] for m in ms[:3]], "recommended_pdp_fix": fix})
    return {"clusters": sorted(clusters, key=lambda c: -c["mention_count"])}


async def run_layer2a(ctx: RunContext) -> None:
    async with ctx.engine.begin() as conn:
        items = await fetch_all(conn, """SELECT external_id, source_type, rating, title, body, answer
                                         FROM public.customer_reviews_qa WHERE asin_id = :a
                                         ORDER BY captured_at DESC LIMIT 500""", a=ctx.asin_id)
    if not items:
        log.info("2A: no reviews/Q&A for %s", ctx.asin)
        return

    async def map_batch(batch):
        payload = [{"external_id": i["external_id"], "type": i["source_type"], "rating": i["rating"],
                    "title": i["title"], "body": i["body"], "answer": i["answer"]} for i in batch]
        return await ctx.llm.generate_json(
            sub_layer="2A", model=ctx.settings.FLASH_MODEL, system=FRICTION_MAP_SYSTEM,
            prompt="ITEMS:\n" + json.dumps(payload, ensure_ascii=False), schema=None,
            fixture=lambda: _fixture_mentions(list(batch)))

    mapped = await asyncio.gather(*(map_batch(b) for b in chunks(items, 25)))
    mentions = [m for r in mapped for m in r.get("mentions", [])]
    reduced = await ctx.llm.generate_json(
        sub_layer="2A", model=ctx.settings.FLASH_MODEL, system=FRICTION_REDUCE_SYSTEM,
        prompt=f"TOTAL_ITEMS: {len(items)}\nMENTIONS:\n" + json.dumps(mentions, ensure_ascii=False),
        schema=None, fixture=lambda: _fixture_reduce(mentions, len(items)))
    clusters = reduced.get("clusters", [])
    async with ctx.engine.begin() as conn:
        for c in clusters:
            await insert(conn, "review_friction_insights", {
                "run_id": ctx.run_id, "tenant_id": ctx.tenant_id, "asin_id": ctx.asin_id,
                "cluster_label": c["cluster_label"][:200], "theme_type": c["theme_type"],
                "sentiment": max(-1, min(1, float(c.get("sentiment") or 0))),
                "mention_count": int(c.get("mention_count") or 0),
                "share_pct": round(100 * int(c.get("mention_count") or 0) / len(items), 2),
                "severity": c.get("severity") if c.get("severity") in ("low", "medium", "high", "critical") else "low",
                "representative_quotes": c.get("representative_quotes", [])[:3],
                "recommended_pdp_fix": c.get("recommended_pdp_fix")})
    ctx.friction = clusters
    ctx.bump("review_friction_insights", len(clusters))


# ============================================================ 2B query intent
def normalize_query(q: str) -> str:
    return re.sub(r"\s+", " ", q.lower()).strip()


def query_hash(q: str) -> str:
    return hashlib.sha256(normalize_query(q).encode()).hexdigest()


COMPLEMENTS = {"clip": "teether", "strap": "teether", "holder": "pacifier", "case": "teether", "pouch": "teether"}
PRODUCT_TYPES = ["teething ring", "teether", "teething toy", "rattle", "sensory toy", "baby toy"]
MATERIAL_WORDS = ["natural rubber", "rubber", "leather", "stainless steel", "silicone", "plastic", "beechwood", "wooden",
                  "wood", "bpa free", "organic", "natural"]


def rule_intent(q: str) -> dict:
    n = normalize_query(q)
    aud = None
    if m := re.search(r"(\d{1,2})\s*-\s*(\d{1,2})\s*months", n):
        aud = f"{m.group(1)}-{m.group(2)} months"
    elif m := re.search(r"(\d{1,2})\s*months", n):
        aud = f"{m.group(1)}+ months"
    elif "newborn" in n:
        aud = "newborn"
    comp = next((v for k, v in COMPLEMENTS.items() if re.search(rf"\b{k}s?\b", n)), None)
    ptype = next((p for p in PRODUCT_TYPES if p in n), None) or ("teether" if "teeth" in n else None)
    mat = next((w for w in MATERIAL_WORDS if w in n), None)
    gift = bool(re.search(r"gift|shower|present", n))
    attrs = [w for w in ["montessori", "freezer", "flower", "rattle", "bpa free", "sensory"] if w in n]
    return {"query": q, "product_type": ptype, "audience": aud, "material": mat,
            "occasion": "baby shower" if "shower" in n else None, "attributes": attrs,
            "is_gift": gift, "complement_of": comp, "brand": None, "claims": []}


def intent_is_current(facets: dict) -> bool:
    """Cached facets from before the brand/claims facets (19 Dec 2026) are asked again."""
    return isinstance(facets, dict) and "brand" in facets and "claims" in facets


async def run_layer2b(ctx: RunContext) -> None:
    queries = [r["search_query"] for r in ctx.sqp]
    if not queries:
        return
    hashes = {q: query_hash(q) for q in queries}
    found: dict[str, dict] = {}
    redis_hits = pg_hits = 0

    # 1) Redis (24h TTL)
    vals = await ctx.redis.mget([f"qi:{h}" for h in hashes.values()])
    for (q, h), v in zip(hashes.items(), vals):
        if v and intent_is_current(f := json.loads(v)):
            found[q] = f
            redis_hits += 1
    # 2) Postgres cache
    missing = [q for q in queries if q not in found]
    if missing:
        async with ctx.engine.begin() as conn:
            rows = await fetch_all(conn, "SELECT query_hash, intent_facets FROM public.query_intent_cache "
                                         "WHERE query_hash = ANY(:hs)", hs=[hashes[q] for q in missing])
            by_hash = {r["query_hash"]: r["intent_facets"] for r in rows}
            for q in missing:
                if hashes[q] in by_hash and intent_is_current(by_hash[hashes[q]]):
                    found[q] = by_hash[hashes[q]]
                    pg_hits += 1
            if by_hash:
                await conn.execute(text(
                    "UPDATE public.query_intent_cache SET hit_count = hit_count + 1, last_used_at = now() "
                    "WHERE query_hash = ANY(:hs)"), {"hs": list(by_hash)})
    # 3) LLM for the rest, batched
    missing = [q for q in queries if q not in found]
    for batch in chunks(missing, 25):
        out = await ctx.llm.generate_json(
            sub_layer="2B", model=ctx.settings.FLASH_MODEL, system=INTENT_SYSTEM,
            prompt="QUERIES:\n" + json.dumps(list(batch), ensure_ascii=False), schema=None,
            fixture=lambda b=batch: {"intents": [rule_intent(q) for q in b]})
        intents = out.get("intents", [])
        async with ctx.engine.begin() as conn:
            for q, facets in zip(batch, intents):
                facets["query"] = q
                found[q] = facets
                await insert(conn, "query_intent_cache", {
                    "query_hash": hashes[q], "search_query": normalize_query(q), "intent_facets": facets,
                    "model_name": ctx.settings.FLASH_MODEL if ctx.llm.live else f"fixture/{ctx.settings.FLASH_MODEL}"},
                    on_conflict="ON CONFLICT (query_hash) DO UPDATE SET intent_facets = EXCLUDED.intent_facets, "
                                "last_used_at = now()")
                ctx.bump("query_intent_cache", 1)
    # backfill Redis for everything not already there
    pipe = ctx.redis.pipeline()
    for q in queries:
        pipe.set(f"qi:{hashes[q]}", json.dumps(found[q]), ex=ctx.settings.INTENT_CACHE_TTL_S)
    await pipe.execute()
    ctx.intents = found
    ctx.counts["2b_redis_hits"] = redis_hits
    ctx.counts["2b_pg_hits"] = pg_hits
    ctx.counts["2b_llm_queries"] = len(missing)


# ============================================================ 2C FAPAT (pure SQL)
FAPAT_SQL = """
WITH conv AS (            -- high-converting queries: cart-add share beats impression share (last 4 weeks)
  SELECT lower(search_query) AS q, SUM(query_volume) AS vol,
         AVG(cart_add_share - impression_share) AS lift
  FROM public.sp_api_sqp_weekly
  WHERE asin_id = :asin_id
    AND week_start_date >= (SELECT max(week_start_date) FROM public.sp_api_sqp_weekly WHERE asin_id = :asin_id) - 21
    AND cart_add_share > impression_share
  GROUP BY 1
),
ent AS (                  -- this run's extracted entities
  SELECT * FROM public.extracted_entities WHERE run_id = :run_id
),
attrs AS (                -- attribute candidates from the PDP's entities ...
  SELECT 'material' AS attribute_type, lower(m->>'name') AS attribute_value FROM ent, jsonb_array_elements(ent.materials) m
  UNION SELECT 'safety_cert', lower(c->>'standard') FROM ent, jsonb_array_elements(ent.safety_certs) c
  UNION SELECT 'sound', lower(ent.acoustic_sensory->>'sound') FROM ent WHERE ent.acoustic_sensory->>'sound' IS NOT NULL
  UNION SELECT 'color', lower(c #>> '{}') FROM ent, jsonb_array_elements(COALESCE(ent.acoustic_sensory->'colors','[]')) c
  UNION SELECT 'age_months', (ent.age_guidance->>'min_months') || ' months' FROM ent WHERE ent.age_guidance->>'min_months' IS NOT NULL
  UNION                   -- ... and from intent facets of converting queries (finds gaps the PDP doesn't state)
  SELECT f.k, lower(f.v) FROM public.query_intent_cache c
  JOIN conv ON conv.q = c.search_query
  CROSS JOIN LATERAL (
    SELECT 'material', c.intent_facets->>'material' UNION ALL
    SELECT 'audience', c.intent_facets->>'audience' UNION ALL
    SELECT 'occasion', c.intent_facets->>'occasion' UNION ALL
    SELECT 'attribute', a #>> '{}' FROM jsonb_array_elements(COALESCE(c.intent_facets->'attributes','[]')) a
  ) f(k, v)
  WHERE f.v IS NOT NULL AND f.v <> ''
),
pdp AS (
  SELECT lower(title || ' ' || bullets::text || ' ' || COALESCE(description,'') || ' ' || COALESCE(a_plus_text,'')) AS txt
  FROM public.pdp_snapshots WHERE snapshot_id = :snapshot_id
),
matched AS (
  SELECT a.attribute_type, a.attribute_value, conv.q, conv.vol, conv.lift
  FROM attrs a JOIN conv ON EXISTS (
    SELECT 1 FROM regexp_split_to_table(regexp_replace(a.attribute_value, '[^a-z0-9 ]', ' ', 'g'), '\\s+') w
    WHERE length(w) >= 3 AND conv.q LIKE '%' || w || '%'
      -- generic words would link unrelated attributes ("lead free" ~ "bpa free teether")
      AND w NOT IN ('free', 'grade', 'food', 'sound', 'months', 'month', 'baby', 'babies', 'toy', 'toys', 'natural', 'for', 'and', 'the', 'set', 'age'))
)
INSERT INTO public.fapat_attribute_patterns
  (run_id, tenant_id, asin_id, attribute_type, attribute_value, converting_query_count, total_query_volume,
   avg_cart_add_lift, cooccurrence_score, present_in_pdp, example_queries)
SELECT :run_id, :tenant_id, :asin_id, m.attribute_type, m.attribute_value,
       COUNT(DISTINCT m.q), COALESCE(SUM(m.vol), 0)::int,
       ROUND(AVG(m.lift)::numeric, 4),
       ROUND((COUNT(DISTINCT m.q)::numeric / NULLIF((SELECT COUNT(*) FROM conv), 0)), 4),
       bool_or(EXISTS (SELECT 1 FROM pdp, regexp_split_to_table(m.attribute_value, '\\s+') w
                       WHERE length(w) >= 3 AND pdp.txt LIKE '%' || w || '%')),
       to_jsonb((array_agg(DISTINCT m.q))[1:5])
FROM matched m
GROUP BY m.attribute_type, m.attribute_value
RETURNING attribute_type, attribute_value, converting_query_count, total_query_volume, avg_cart_add_lift, present_in_pdp
"""


async def run_layer2c(ctx: RunContext) -> None:
    async with ctx.engine.begin() as conn:
        res = await conn.execute(text(FAPAT_SQL), {"run_id": ctx.run_id, "tenant_id": ctx.tenant_id,
                                                   "asin_id": ctx.asin_id, "snapshot_id": ctx.snapshot_id})
        ctx.fapat = [dict(r._mapping) for r in res]
    ctx.bump("fapat_attribute_patterns", len(ctx.fapat))


# ============================================================ 2D LSGT brand graph
async def run_layer2d(ctx: RunContext) -> None:
    """Query-overlap graph across the brand's ASINs (latest SQP week).

    cannibalization: both ASINs earn meaningful impression share on the same queries.
    age_graduation:  target's min age is above source's, and they share queries (next-stage cross-sell).
    cross_sell:      overlapping audience without heavy impression competition.
    """
    async with ctx.engine.begin() as conn:
        rows = await fetch_all(conn, """
            WITH wk AS (SELECT max(week_start_date) d FROM public.sp_api_sqp_weekly WHERE tenant_id = :t)
            SELECT s.asin_id, lower(s.search_query) q, s.query_volume vol, s.impression_share imp
            FROM public.sp_api_sqp_weekly s JOIN public.asins a USING (asin_id), wk
            WHERE s.tenant_id = :t AND s.week_start_date = wk.d AND a.is_monitored AND NOT a.is_competitor""",
                               t=ctx.tenant_id)
        ages = {r["asin_id"]: r["m"] for r in await fetch_all(conn, """
            SELECT DISTINCT ON (asin_id) asin_id, (age_guidance->>'min_months')::int m
            FROM public.extracted_entities WHERE asin_id IN (SELECT asin_id FROM public.asins WHERE tenant_id = :t)
            ORDER BY asin_id, created_at DESC""", t=ctx.tenant_id)}
        week = (await fetch_all(conn, "SELECT max(week_start_date) d FROM public.sp_api_sqp_weekly WHERE tenant_id=:t",
                                t=ctx.tenant_id))[0]["d"]
    qs: dict = defaultdict(dict)
    for r in rows:
        qs[r["asin_id"]][r["q"]] = (r["vol"] or 0, float(r["imp"] or 0))
    edges = []
    src = ctx.asin_id
    for other in qs:
        if other == src or src not in qs:
            continue
        a, b = qs[src], qs[other]
        shared = set(a) & set(b)
        if not shared:
            continue
        jacc = len(shared) / len(set(a) | set(b))
        both_visible = [q for q in shared if a[q][1] >= 1.0 and b[q][1] >= 1.0]
        weight = sum(a[q][0] for q in shared)
        sa, sb = ages.get(src), ages.get(other)
        if sa is not None and sb is not None and sb > sa:
            etype, rec = "age_graduation", "Cross-link as the next-stage product (A+ comparison chart / virtual bundle)."
        elif len(both_visible) / len(shared) >= 0.5:
            etype, rec = "cannibalization", ("Both ASINs compete for the same queries; differentiate titles by "
                                             "age/material or concentrate ad spend on one per query.")
        else:
            etype, rec = "cross_sell", "Shared audience with low head-to-head competition; add to a brand bundle."
        top_shared = sorted(shared, key=lambda q: -a[q][0])[:10]
        edges.append({"run_id": ctx.run_id, "tenant_id": ctx.tenant_id, "source_asin_id": src,
                      "target_asin_id": other, "edge_type": etype, "shared_query_count": len(shared),
                      "overlap_jaccard": round(jacc, 4), "weight": weight, "shared_queries": top_shared,
                      "recommendation": rec, "week_start_date": week})
    async with ctx.engine.begin() as conn:
        for e in edges:
            await insert(conn, "lsgt_brand_graph_edges", e)
    ctx.bump("lsgt_brand_graph_edges", len(edges))
