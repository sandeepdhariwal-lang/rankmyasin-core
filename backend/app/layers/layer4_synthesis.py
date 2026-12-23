"""Layer 4: Rufus RAG simulation (4B), RankFormer readiness scoring (4A), zero-regression rewrite (4C).

Execution order is 4B -> 4A -> 4C so the readiness score can include Rufus answerability.
"""
from __future__ import annotations

import json
import logging
import math
import re
from pathlib import Path

from app.context import RunContext
from app.db import fetch_all, insert
from app.layers.layer1_linter import ABSOLUTE_SAFETY, MEDICAL, PROMO, STOPWORDS, lint_pdp
from app.prompts import REWRITE_SCHEMA, REWRITE_SYSTEM

log = logging.getLogger(__name__)
MODEL_VERSION_BASELINE = "baseline-linear-v1"

# ===================================================================== 4B Rufus
QUESTION_BANK = [  # fixture-mode question generator: (question, keywords that answer it)
    ("What is it made of?", ["beechwood", "silicone", "wood", "material"]),
    ("What age is it suitable for?", ["months", "newborn", "age"]),
    ("How do I clean it?", ["clean", "wash", "wipe", "dry"]),
    ("Can it go in the freezer or dishwasher?", ["freez", "fridge", "dishwasher", "chill"]),
    ("Is it BPA free and safety tested?", ["bpa", "astm", "cpsia", "tested"]),
    ("How big is it and is it easy to hold?", ["inch", "cm", "oz", "grip", "hold"]),
    ("Does it make any sound?", ["rattle", "sound"]),
    ("Is the wood treated or finished?", ["untreated", "unfinished", "varnish", "oil"]),
    ("Will it reach the back molars?", ["molar", "back teeth"]),
    ("Does it come gift-wrapped or in gift packaging?", ["packag", "gift box", "gift-ready"]),
]


def _sentences(text: str) -> list[str]:
    return [s.strip() for s in re.split(r"(?<=[.!?])\s+|\n", text) if len(s.strip()) > 8]


def fixture_rufus_questions(ctx: RunContext) -> dict:
    # weight bank questions by how often reviews/Q&A raise their theme
    corpus = " ".join(q for c in ctx.friction for q in c.get("representative_quotes", [])).lower()
    scored = sorted(QUESTION_BANK, key=lambda qb: -sum(corpus.count(k) for k in qb[1]))
    return {"questions": [q for q, _ in scored[:8]]}


def fixture_rufus_answers(questions: list[str], pdp_text: str) -> dict:
    sents = _sentences(pdp_text)
    kw = dict(QUESTION_BANK)
    answers = []
    for q in questions:
        keys = kw.get(q) or [w for w in re.findall(r"[a-z]{4,}", q.lower()) if w not in STOPWORDS]
        hits = [s for s in sents if any(k in s.lower() for k in keys)]
        if hits:
            answers.append({"buyer_question": q, "simulated_answer": " ".join(hits[:2]), "answerable": True,
                            "evidence_quotes": hits[:2], "missing_info": None})
        else:
            answers.append({"buyer_question": q, "simulated_answer": "The listing doesn't say.", "answerable": False,
                            "evidence_quotes": [], "missing_info": f"Add a direct answer to: {q}"})
    return {"answers": answers}


QUESTION_LIKE = re.compile(r"^(how|can|is|are|does|do|what|which|will|should|why|when)\b|\?$", re.I)


async def run_layer4b(ctx: RunContext) -> None:
    from app.analysis import rufus_answers, rufus_questions
    async with ctx.engine.begin() as conn:
        qa = await fetch_all(conn, "SELECT body FROM public.customer_reviews_qa WHERE asin_id=:a AND source_type='qa' "
                                   "ORDER BY helpful_votes DESC LIMIT 20", a=ctx.asin_id)
    friction = [f"{c['cluster_label']} ({c['theme_type']}, {c.get('mention_count')})" for c in ctx.friction]
    query_qs = [r["search_query"] for r in ctx.sqp if QUESTION_LIKE.search(r["search_query"] or "")]
    questions = await rufus_questions(ctx.llm, ctx.settings, ctx.pdp, ctx.facts or None, ctx.entities, friction,
                                      [r["body"] for r in qa], query_qs, ctx.settings.RUFUS_QUESTION_COUNT)
    rows = await rufus_answers(ctx.llm, ctx.settings, ctx.pdp, ctx.facts or None, questions)
    async with ctx.engine.begin() as conn:
        for r in rows:
            await insert(conn, "rufus_rag_simulations", {
                "run_id": ctx.run_id, "tenant_id": ctx.tenant_id, "asin_id": ctx.asin_id,
                **{k: r[k] for k in ("question_rank", "buyer_question", "simulated_answer", "answerable",
                                     "grounding_score", "evidence_quotes", "missing_info", "priority",
                                     "answer_status", "intent_category")}})
    ctx.rufus = rows
    ctx.bump("rufus_rag_simulations", len(rows))


# ===================================================================== 4A RankFormer
MODEL_VERSION_BASELINE = "baseline-nullsafe-v3"


def build_features(ctx: RunContext) -> dict[str, float | None]:
    """Shared v3 features + paid-only SQP features. Missing inputs are None (dropped and renormalized)."""
    from app.analysis import consistency_score, cosmo_score, entity_score, lint_score, rufus_coverage
    vol = {r["search_query"]: (r["query_volume"] or 0) for r in ctx.sqp}
    tot = sum(vol.get(r["search_query"], 0) for r in ctx.esci)
    esci = (sum(vol.get(r["search_query"], 0) for r in ctx.esci if r["esci_label"] == "E") / tot) if tot else None
    top = [f for f in ctx.fapat if (f.get("avg_cart_add_lift") or 0) > 0]
    fapat = (sum(bool(f["present_in_pdp"]) for f in top) / len(top)) if top else None
    sev = {"low": 1, "medium": 2, "high": 3, "critical": 5}
    fr = [c for c in ctx.friction if c["theme_type"] == "friction"]
    total_mentions = sum((c.get("mention_count") or 0) for c in ctx.friction)
    friction = (max(0.0, 1 - sum(sev.get(c.get("severity"), 1) * (c.get("mention_count") or 1) for c in fr)
                    / (3 * total_mentions))) if total_mentions else None
    ratios = [float(r["click_share"]) / float(r["impression_share"]) for r in ctx.sqp
              if r.get("impression_share") and r.get("click_share") is not None and float(r["impression_share"]) > 0]
    sqp = min(1.0, (sum(ratios) / len(ratios)) / 1.5) if ratios else None
    return {"lint_compliance": lint_score(ctx.lint), "entity_completeness": entity_score(ctx.entities),
            "cosmo_coverage": cosmo_score(ctx.cosmo), "rufus_answerability": rufus_coverage(ctx.rufus),
            "catalog_consistency": consistency_score(ctx.crosschecks) if ctx.facts else None,
            "image_coverage": None,
            "esci_exact_share": round(esci, 4) if esci is not None else None,
            "fapat_coverage": round(fapat, 4) if fapat is not None else None,
            "friction_health": round(friction, 4) if friction is not None else None,
            "sqp_click_efficiency": round(sqp, 4) if sqp is not None else None}


def lift_estimates(f: dict[str, float | None], overall: float) -> tuple[float | None, float | None]:
    """Uncalibrated estimate; only produced when every driver has real data (never from defaults)."""
    ctr_keys, cvr_keys = ("esci_exact_share", "lint_compliance", "cosmo_coverage"), \
        ("rufus_answerability", "friction_health", "fapat_coverage")
    gap = 100 - overall
    k = 2 / (1 + math.exp(-gap / 25)) - 1
    ctr = cvr = None
    if all(f.get(x) is not None for x in ctr_keys):
        ctr = round(25 * k * ((1 - f["esci_exact_share"]) * 0.5 + (1 - f["lint_compliance"]) * 0.3
                              + (1 - f["cosmo_coverage"]) * 0.2), 2)
    if all(f.get(x) is not None for x in cvr_keys):
        cvr = round(20 * k * ((1 - f["rufus_answerability"]) * 0.4 + (1 - f["friction_health"]) * 0.3
                              + (1 - f["fapat_coverage"]) * 0.3), 2)
    return ctr, cvr


async def run_layer4a(ctx: RunContext) -> None:
    from app.analysis import BASE_WEIGHTS, readiness
    f = build_features(ctx)
    r = readiness(f, ctx.lint)
    overall, version = r["overall"], MODEL_VERSION_BASELINE
    path = ctx.settings.RANKFORMER_MODEL_PATH
    if path and Path(path).exists():
        try:
            import lightgbm as lgb  # optional dependency, trained on outcome data
            booster = lgb.Booster(model_file=path)
            overall = float(max(0, min(100, booster.predict([[f[k] if f[k] is not None else float("nan")
                                                              for k in BASE_WEIGHTS]])[0])))
            version = f"lightgbm:{Path(path).name}"
        except Exception:
            log.exception("LightGBM model failed; using baseline")
    ctr, cvr = lift_estimates(f, overall)
    async with ctx.engine.begin() as conn:
        await insert(conn, "rankformer_predictions", {
            "run_id": ctx.run_id, "tenant_id": ctx.tenant_id, "asin_id": ctx.asin_id, "model_version": version,
            "overall_readiness": overall, "component_scores": r["components"],
            "predicted_ctr_lift_pct": ctr, "predicted_cvr_lift_pct": cvr,
            "feature_vector": {"features": f, "weights_used": r["weights_used"], "missing_inputs": r["missing_inputs"],
                               "compliance_penalty": r["penalty"], "lift_is_uncalibrated_estimate": True}})
    ctx.counts["overall_readiness"] = int(round(overall))
    ctx.bump("rankformer_predictions", 1)


# ===================================================================== 4C rewrite
def _stem(w: str) -> str:
    w = w.lower()
    for suf in ("ies", "es", "s"):
        if len(w) > 4 and w.endswith(suf):
            return w[: -len(suf)] + ("y" if suf == "ies" else "")
    return w


def protected_keywords(ctx: RunContext) -> list[dict]:
    """Top-N converting SQP queries -> root tokens that must survive a rewrite."""
    conv = sorted(ctx.sqp, key=lambda r: (-(r["asin_purchases"] or 0), -(r["asin_cart_adds"] or 0)))
    out, seen = [], set()
    for r in conv:
        q = r["search_query"].lower()
        roots = [t for t in re.findall(r"[a-z]+", q) if t not in STOPWORDS and len(t) > 2]
        if not roots or q in seen:
            continue
        seen.add(q)
        out.append({"query": q, "roots": roots, "asin_purchases": r["asin_purchases"]})
        if len(out) >= ctx.settings.PROTECTED_KEYWORD_COUNT:
            break
    return out


def retention_check(rw: dict, protected: list[dict]) -> tuple[float, list[str]]:
    text_ = " ".join([rw.get("title", ""), rw.get("item_highlights") or "", *rw.get("bullets", []),
                      rw.get("backend_keywords", "")]).lower()
    have = {_stem(w) for w in re.findall(r"[a-z]+", text_)}
    roots = sorted({_stem(r) for p in protected for r in p["roots"]})
    missing = [r for r in roots if r not in have]
    pct = 100.0 * (len(roots) - len(missing)) / max(1, len(roots))
    return round(pct, 2), missing


_REPLACEMENTS = [  # compliant substitutes for restricted phrasing (fixture rewriter)
    (r"SOOTHES SORE GUMS:\s*Relieves teething pain fast\s*-\s*the textured silicone petals massage sore gums and "
     r"help with teething pain relief for", "TEXTURED FOR CHEWING: Soft, textured silicone petals give little ones "
     "something satisfying to chew, designed for"),
    (r"SOOTHES SORE GUMS:\s*", "TEXTURED FOR CHEWING: "),
    (r"Relieves teething pain fast\s*-\s*", ""),
    (r"\bmassage sore gums and help with teething pain relief\b", "give babies a textured surface to chew"),
    (r"\bsooth\w*\b", "comfort"),
    (r",?\s*Best Baby Shower Gift!?", ""),
    (r"\bbest\b\s*", ""),
    (r"!+", ""),
    (r"\s*-\s*teether teether teether toy for teething babies\.?", "."),
]


def fixture_rewrite(pdp: dict, protected: list[dict], missing_hint: list[str], ents: dict) -> dict:
    def clean(s: str) -> str:
        for pat, rep in _REPLACEMENTS:
            s = re.sub(pat, rep, s, flags=re.I)
        return re.sub(r"\s{2,}", " ", s).strip(" ,-")

    title = clean(pdp["title"])
    # de-duplicate repeated words in title (keep first two occurrences)
    seen: dict[str, int] = {}
    words = []
    for w in title.split():
        k = re.sub(r"\W", "", w.lower())
        seen[k] = seen.get(k, 0) + 1
        if k in STOPWORDS or seen[k] <= 2:
            words.append(w)
    title = " ".join(words).rstrip(" ,-")
    overflow = ""
    if len(title) > 75:  # 75-char policy: cut at a word boundary, rest goes to Item Highlights
        cut = title[:76].rsplit(" ", 1)[0].rstrip(" ,-&")
        overflow, title = title[len(cut):].strip(" ,-&"), cut
    bullets = [clean(b)[:255] for b in pdp["bullets"]][:5]
    while len(bullets) < 5:
        bullets.append("CARE: Hand wash silicone with warm soapy water; wipe wood with a damp cloth and air dry.")
    desc = clean(pdp.get("description") or "")
    vis = " ".join([title, *bullets]).lower()
    vis_stems = {_stem(w) for w in re.findall(r"[a-z]+", vis)}
    roots = sorted({r for p in protected for r in p["roots"]} | set(missing_hint))
    backend_terms: list[str] = []
    for w in re.findall(r"[a-z0-9-]+", (pdp.get("backend_keywords") or "").lower()) + roots:
        if (_stem(w) not in vis_stems and w not in backend_terms and w not in STOPWORDS
                and w not in ("sophie", "giraffe", "alternative")):
            backend_terms.append(w)
    backend = ""
    for w in sorted(backend_terms, key=lambda w: w not in roots):  # roots first
        if len((backend + " " + w).strip().encode()) < 249:
            backend = (backend + " " + w).strip()
    return {"title": title, "item_highlights": overflow[:125].rsplit(" ", 1)[0] if len(overflow) > 125 else overflow,
            "bullets": bullets, "description": desc, "backend_keywords": backend,
            "change_rationale": [
                {"field": "title", "change": "removed promotional phrase and repeated words", "reason": "R03/R05"},
                {"field": "bullets", "change": "replaced medical claims with functional language", "reason": "R12"},
                {"field": "backend_keywords", "change": "removed competitor brand and visible duplicates; added protected roots",
                 "reason": "R11/R17 and zero-regression"}]}


async def _amazon_rules(ctx: RunContext) -> tuple[dict | None, list[dict]]:
    """The stored schema and rejected phrases for this listing. A rewrite still runs without them."""
    from app.schema_cache import cached_schema, load_phrases
    mp = ctx.settings.MARKETPLACE_ID
    try:
        return (await cached_schema(ctx.engine, ctx.tenant_id, mp, ctx.pdp.get("product_type")),
                await load_phrases(ctx.engine, ctx.tenant_id, mp))
    except Exception:
        log.exception("4C: Amazon's rules could not be loaded; drafting with the linter only")
        return None, []


def amazon_rule_errors(rw: dict, pdp: dict, schema: dict | None, phrases: list[dict], marketplace_id: str) -> list[dict]:
    """What Amazon would reject in a drafted rewrite, in the shape the next attempt's prompt uses."""
    from app.draft_checks import check_draft
    from app.listing_push import build_patches
    fields = ("title", "item_highlights", "bullets", "description", "backend_keywords")
    proposed = {k: rw[k] for k in fields if rw.get(k)}
    current = {k: pdp.get(k) for k in fields}
    found = check_draft(proposed=proposed, current=current, patches=build_patches(proposed, current, marketplace_id),
                        live_attrs=None, schema=schema, phrases=phrases, policy=False)
    return [{"rule": f["code"], "message": f"{f['field']}: {f['message']}", "evidence": f["evidence"]}
            for f in found if f["severity"] == "error"]


async def run_layer4c(ctx: RunContext) -> None:
    protected = protected_keywords(ctx)
    if not protected:
        # Without SQP data there is nothing to protect, so a "100% retention" check would pass
        # trivially. Don't produce a rewrite that looks safe but isn't.
        ctx.counts["rewrite_skipped_no_sqp"] = 1
        log.warning("4C: no SQP data for %s; rewrite skipped (zero-regression check needs search terms)", ctx.asin)
        return
    lint_fail = [l for l in ctx.lint if not l["passed"]]
    gaps = {"cosmo_low": [r for r in ctx.cosmo if float(r["score"]) < 70],
            "rufus_unanswered": [{"q": r["buyer_question"], "priority": r.get("priority"), "missing": r["missing_info"]}
                                 for r in ctx.rufus if r.get("answer_status", "none") != "full"],
            "catalog_conflicts": ctx.crosschecks,
            "fapat_missing": [f for f in ctx.fapat if not f["present_in_pdp"]][:10],
            "friction_fixes": [c.get("recommended_pdp_fix") for c in ctx.friction if c.get("recommended_pdp_fix")]}
    missing: list[str] = []
    prev_lint: list[dict] = []
    schema, phrases = await _amazon_rules(ctx)
    for attempt in range(1, ctx.settings.REWRITE_MAX_ATTEMPTS + 1):
        prompt = json.dumps({
            "source_listing": {k: ctx.pdp.get(k) for k in ("title", "bullets", "description", "backend_keywords", "a_plus_text")},
            "protected_keyword_roots": sorted({r for p in protected for r in p["roots"]}),
            "lint_failures": [{"rule": l["rule_code"], "message": l["message"], "evidence": l["evidence"]} for l in lint_fail],
            "gaps": gaps, "facts": ctx.entities,
            "catalog_facts": ctx.facts,
            "previous_attempt_missing_roots": missing,
            "previous_attempt_lint_errors": prev_lint,
        }, ensure_ascii=False, default=str)
        rw = await ctx.llm.generate_json(sub_layer="4C", model=ctx.settings.PRO_MODEL, system=REWRITE_SYSTEM,
                                         prompt=prompt, schema=REWRITE_SCHEMA,
                                         fixture=lambda m=list(missing): fixture_rewrite(ctx.pdp, protected, m, ctx.entities))
        pct, missing = retention_check(rw, protected)
        new_lint = lint_pdp({**ctx.pdp, **{k: rw.get(k) for k in ("title", "item_highlights", "bullets",
                                                                     "description", "backend_keywords")}})
        lint_errors = [{"rule": l.rule_code, "message": l.message, "evidence": l.evidence}
                       for l in new_lint if not l.passed and l.severity == "error"]
        lint_errors += amazon_rule_errors(rw, ctx.pdp, schema, phrases, ctx.settings.MARKETPLACE_ID)
        ok = pct == 100.0 and not lint_errors
        log.info("4C attempt %d: retention %.1f%% missing=%s lint_errors=%d", attempt, pct, missing, len(lint_errors))
        if ok:
            async with ctx.engine.begin() as conn:
                rid = await insert(conn, "listing_rewrites", {
                    "run_id": ctx.run_id, "tenant_id": ctx.tenant_id, "asin_id": ctx.asin_id,
                    "base_snapshot_id": ctx.snapshot_id, "proposed_title": rw["title"],
                    "proposed_item_highlights": rw.get("item_highlights"),
                    "proposed_bullets": rw["bullets"], "proposed_description": rw.get("description"),
                    "proposed_backend_keywords": rw.get("backend_keywords"), "protected_keywords": protected,
                    "keyword_retention_pct": pct, "regression_check_ok": True,
                    "lint_violations": [{"rule": l.rule_code, "severity": l.severity, "message": l.message}
                                        for l in new_lint if not l.passed],
                    "change_rationale": rw.get("change_rationale", []), "status": "pending_review"},
                    returning="rewrite_id")
            ctx.counts["rewrite_attempts"] = attempt
            ctx.bump("listing_rewrites", 1)
            ctx.counts["rewrite_id"] = str(rid)  # type: ignore[assignment]
            return
        prev_lint = lint_errors
    ctx.counts["rewrite_attempts"] = ctx.settings.REWRITE_MAX_ATTEMPTS
    ctx.counts["rewrite_rejected"] = 1
    log.warning("4C: no rewrite passed the zero-regression gate after %d attempts", ctx.settings.REWRITE_MAX_ATTEMPTS)
