"""Layer 3A: embeddings (1536-d halfvec) + PECOS-style ESCI labelling.
Layer 3B: COSMO 15-relation critic (Gemini 2.5 Pro, static system prompt for prompt caching).

ESCI (Amazon Shopping Queries dataset labels):
  E exact (fully relevant), S substitute (relevant type, some attribute mismatch),
  C complement (an accessory used with it), I irrelevant.
"""
from __future__ import annotations

import hashlib
import json
import re

from sqlalchemy import text

from app.context import RunContext
from app.db import Vector, fetch_all, insert
from app.layers.layer1_linter import ABSOLUTE_SAFETY, MEDICAL, PROMO
from app.llm import cosine
from app.prompts import COSMO_RELATIONS, COSMO_SCHEMA, COSMO_SYSTEM

# Similarity thresholds per embedding family (fixture hashing vectors score lower than real models).
SIM_THRESHOLDS = {"live": {"E": 0.62, "S": 0.48}, "fixture": {"E": 0.30, "S": 0.18}}


def _h(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


async def _embed_with_cache(ctx: RunContext, items: list[tuple[str, str, str]]) -> dict[str, list[float]]:
    """items: (object_type, object_ref, text). Re-embeds only when content_hash changed."""
    # Fixture vectors are stored under "fixture/<model>" so they can never be served
    # from cache once LLM_MODE=live.
    model = ctx.settings.EMBEDDING_MODEL if ctx.llm.live else f"fixture/{ctx.settings.EMBEDDING_MODEL}"
    async with ctx.engine.begin() as conn:
        existing = await fetch_all(conn, """
            SELECT object_type, object_ref, content_hash, embedding::text AS emb FROM public.semantic_embeddings
            WHERE tenant_id = :t AND model_name = :m AND object_ref = ANY(:refs)""",
                                   t=ctx.tenant_id, m=model, refs=[i[1] for i in items])
    have = {(r["object_type"], r["object_ref"]): r for r in existing}
    out: dict[str, list[float]] = {}
    todo = []
    for otype, ref, txt in items:
        e = have.get((otype, ref))
        if e and e["content_hash"] == _h(txt):
            out[ref] = json.loads(e["emb"])
        else:
            todo.append((otype, ref, txt))
    if todo:
        vecs = await ctx.llm.embed(sub_layer="3A", texts=[t for _, _, t in todo])
        async with ctx.engine.begin() as conn:
            for (otype, ref, txt), v in zip(todo, vecs):
                await insert(conn, "semantic_embeddings", {
                    "tenant_id": ctx.tenant_id, "asin_id": None if otype == "search_query" else ctx.asin_id,
                    "object_type": otype, "object_ref": ref, "content_hash": _h(txt), "model_name": model,
                    "embedding": Vector(v)},
                    on_conflict="ON CONFLICT (tenant_id, object_type, object_ref, model_name) DO UPDATE SET "
                                "content_hash = EXCLUDED.content_hash, embedding = EXCLUDED.embedding, "
                                "asin_id = EXCLUDED.asin_id, created_at = now()")
                out[ref] = v
        ctx.bump("semantic_embeddings", len(todo))
    ctx.counts["3a_embedding_cache_hits"] = len(items) - len(todo)
    return out


def _conflicts(intent: dict, ents: dict, pdp_low: str) -> list[str]:
    """Attribute mismatches between the query intent and the product."""
    out = []
    mat = (intent.get("material") or "").lower()
    if mat:
        ours = " ".join(m["name"].lower() for m in ents.get("materials", []))
        root = "wood" if mat in ("wooden", "wood", "beechwood") else mat.split()[0]
        if root not in ours and root not in pdp_low:
            out.append(f"material:{mat}")
    aud = intent.get("audience") or ""
    min_m = (ents.get("age_guidance") or {}).get("min_months")
    if m := re.match(r"(\d+)-(\d+) months", aud):
        if min_m is not None and int(m.group(2)) < min_m:
            out.append(f"age:{aud}")
    elif aud == "newborn" and min_m and min_m >= 3:
        out.append("age:newborn")
    return out


def esci_label(sim: float, intent: dict, ents: dict, pdp_low: str, th: dict) -> tuple[str, float, str]:
    if intent.get("complement_of"):
        return "C", 0.8, f"Query is for an accessory used with a {intent['complement_of']}."
    conflicts = _conflicts(intent, ents, pdp_low)
    ptype = intent.get("product_type")
    type_match = bool(ptype) and any(w in pdp_low for w in ptype.split() if len(w) > 3)
    if (type_match or sim >= th["E"]) and not conflicts:
        return "E", min(0.99, 0.6 + sim / 2), "Product type and attributes match the query intent."
    if type_match or sim >= th["S"]:
        why = ("attribute mismatch: " + ", ".join(conflicts)) if conflicts else "related type, weaker semantic match"
        return "S", min(0.95, 0.5 + sim / 2), f"Substitute: {why}."
    if intent.get("is_gift") and sim >= th["S"] * 0.7:
        return "S", 0.5, "Broad gift query; product is a plausible substitute."
    return "I", max(0.5, 1 - sim), "Low semantic overlap and no product-type match."


async def run_layer3a(ctx: RunContext) -> None:
    p = ctx.pdp
    pdp_doc = p["title"] + "\n" + "\n".join(p["bullets"])
    items = [("pdp", f"{ctx.asin}:pdp", pdp_doc)]
    items += [("bullet", f"{ctx.asin}:bullet:{i + 1}", b) for i, b in enumerate(p["bullets"])]
    items += [("search_query", r["search_query"].lower(), r["search_query"].lower()) for r in ctx.sqp]
    vecs = await _embed_with_cache(ctx, items)
    pv = vecs[f"{ctx.asin}:pdp"]
    th = SIM_THRESHOLDS["live" if ctx.llm.live else "fixture"]
    pdp_low = ctx.pdp_text().lower()
    rows = []
    for r in ctx.sqp:
        q = r["search_query"]
        sim = cosine(vecs[q.lower()], pv)
        label, conf, why = esci_label(sim, ctx.intents.get(q, {}), ctx.entities, pdp_low, th)
        rows.append({"run_id": ctx.run_id, "tenant_id": ctx.tenant_id, "asin_id": ctx.asin_id,
                     "search_query": q, "esci_label": label, "cosine_similarity": round(sim, 4),
                     "confidence": round(conf, 3), "rationale": why, "week_start_date": r["week_start_date"]})
    async with ctx.engine.begin() as conn:
        for row in rows:
            await insert(conn, "pecos_esci_scores", row)
    ctx.esci = rows
    ctx.bump("pecos_esci_scores", len(rows))


# ------------------------------------------------------------------ 3B COSMO
COSMO_CUES = {  # fixture-mode heuristics: relation -> regex over PDP text
    "used_for_function": r"teeth(?:er|ing)|chew|massage|grasp",
    "used_for_event": r"shower|birthday|gift|holiday|christmas",
    "target_audience": r"\d+\+?\s*months|newborn|infant|toddler",
    "used_by": r"little hands|baby'?s? (?:hands|mouth)|caregiver|parent",
    "capable_of": r"rattle|sound|chill|clip|grip",
    "is_a": r"teether|teething (?:ring|toy)|rattle|sensory toy",
    "has_property": r"beechwood|silicone|bpa free|\d+(?:\.\d+)?\s*(?:inch|cm|oz|g\b)",
    "cause_effect": r"develop|coordination|motor skill|engag",
    "used_with": r"clip|strap|pouch|holder",
    "used_as": r"rattle|grasping toy|car[- ]seat toy",
    "used_in_location": r"crib|stroller|car seat|play mat|travel|tummy time",
    "used_in_body": r"gums?|molars?|front teeth|hands",
    "used_on_time": r"teething|tummy time|\d+\s*months",
    "x_interested_in": r"natural|untreated|sustainabl|montessori|eco",
    "x_wants": r"clean|wash|dry|astm|cpsia|tested|gift",
}


def fixture_cosmo(pdp_text: str, pdp: dict) -> dict:
    out = []
    early = (pdp["title"] + " " + " ".join(pdp["bullets"][:2])).lower()
    for rel, _desc in COSMO_RELATIONS:
        m = re.search(COSMO_CUES[rel], pdp_text, re.I)
        if not m:
            out.append({"relation_type": rel, "tail_entity": None, "score": 20, "coverage": "missing",
                        "evidence_quote": None, "recommended_fix": f"State the product's {rel.replace('_', ' ')} explicitly."})
            continue
        # evidence: the sentence containing the cue, verbatim
        start = pdp_text.rfind("\n", 0, m.start()) + 1
        seg_end = pdp_text.find("\n", m.end())
        sent = pdp_text[start: seg_end if seg_end != -1 else len(pdp_text)]
        local = max(0, m.start() - start - 60)
        quote = sent[local: local + 160].strip()
        compliant = not (MEDICAL.search(quote) or ABSOLUTE_SAFETY.search(quote) or PROMO.search(quote))
        score = (88 if m.group(0).lower() in early else 72) if compliant else 35
        out.append({"relation_type": rel, "tail_entity": m.group(0), "score": score, "coverage": "explicit",
                    "evidence_quote": quote,
                    "recommended_fix": None if score >= 85 else
                    ("Replace the medical/promotional framing with a compliant, factual description." if not compliant
                     else f"Move the {rel.replace('_', ' ')} detail into the title or first two bullets.")})
    return {"relations": out}


async def run_layer3b(ctx: RunContext) -> None:
    pdp_text = ctx.pdp_text()
    top_queries = [r["search_query"] for r in sorted(ctx.sqp, key=lambda r: -(r["asin_purchases"] or 0))[:15]]
    prompt = ("PDP TEXT:\n<<<\n" + pdp_text + "\n>>>\n\nTOP CONVERTING QUERIES:\n" + "\n".join(top_queries) +
              "\n\nREVIEW FRICTION THEMES:\n" + "\n".join(f"- {c['cluster_label']} ({c['theme_type']})" for c in ctx.friction))
    data = await ctx.llm.generate_json(sub_layer="3B", model=ctx.settings.PRO_MODEL, system=COSMO_SYSTEM,
                                       prompt=prompt, schema=COSMO_SCHEMA,
                                       fixture=lambda: fixture_cosmo(pdp_text, ctx.pdp), temperature=0.0)
    valid = {r for r, _ in COSMO_RELATIONS}
    rows = []
    for r in data.get("relations", []):
        if r.get("relation_type") not in valid:
            continue
        quote, cov, score = r.get("evidence_quote"), r.get("coverage", "missing"), float(r.get("score", 0))
        if quote and quote not in pdp_text:  # enforce verbatim evidence
            quote, cov, score = None, "implicit" if cov == "explicit" else cov, min(score, 40.0)
        rows.append({"run_id": ctx.run_id, "tenant_id": ctx.tenant_id, "asin_id": ctx.asin_id,
                     "relation_type": r["relation_type"], "tail_entity": r.get("tail_entity"),
                     "score": max(0.0, min(100.0, score)), "coverage": cov, "evidence_quote": quote,
                     "recommended_fix": r.get("recommended_fix")})
    async with ctx.engine.begin() as conn:
        for row in rows:
            await insert(conn, "cosmo_relation_scores", row)
    ctx.cosmo = rows
    ctx.bump("cosmo_relation_scores", len(rows))
