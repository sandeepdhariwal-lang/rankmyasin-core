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
from app.prompts import (REWRITE_SCHEMA, REWRITE_SYSTEM, RUFUS_QUESTION_SYSTEM, RUFUS_SYSTEM)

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


async def run_layer4b(ctx: RunContext) -> None:
    pdp_text = ctx.pdp_text()
    async with ctx.engine.begin() as conn:
        qa = await fetch_all(conn, "SELECT body FROM public.customer_reviews_qa WHERE asin_id=:a AND source_type='qa' "
                                   "ORDER BY helpful_votes DESC LIMIT 20", a=ctx.asin_id)
    ctx_blob = json.dumps({"friction": [{k: c.get(k) for k in ("cluster_label", "theme_type", "mention_count")}
                                        for c in ctx.friction],
                           "customer_questions": [r["body"] for r in qa],
                           "query_intents": list(ctx.intents.values())[:25]}, ensure_ascii=False)
    qs = await ctx.llm.generate_json(sub_layer="4B", model=ctx.settings.FLASH_MODEL, system=RUFUS_QUESTION_SYSTEM,
                                     prompt=ctx_blob, schema=None, fixture=lambda: fixture_rufus_questions(ctx))
    questions = [q for q in qs.get("questions", []) if isinstance(q, str)][:8]
    ans = await ctx.llm.generate_json(
        sub_layer="4B", model=ctx.settings.FLASH_MODEL, system=RUFUS_SYSTEM,
        prompt="PDP TEXT:\n<<<\n" + pdp_text + "\n>>>\nQUESTIONS:\n" + json.dumps(questions),
        schema=None, fixture=lambda: fixture_rufus_answers(questions, pdp_text), temperature=0.0)
    rows = []
    for i, a in enumerate(ans.get("answers", [])[:8]):
        quotes = [q for q in a.get("evidence_quotes", []) if isinstance(q, str)]
        verified = [q for q in quotes if q in pdp_text]
        grounding = (len(verified) / len(quotes)) if quotes else 0.0
        answerable = bool(a.get("answerable")) and bool(verified)
        rows.append({"run_id": ctx.run_id, "tenant_id": ctx.tenant_id, "asin_id": ctx.asin_id,
                     "question_rank": i + 1, "buyer_question": a.get("buyer_question") or questions[i],
                     "simulated_answer": a.get("simulated_answer"), "answerable": answerable,
                     "grounding_score": round(grounding, 3), "evidence_quotes": verified,
                     "missing_info": a.get("missing_info")})
    async with ctx.engine.begin() as conn:
        for r in rows:
            await insert(conn, "rufus_rag_simulations", r)
    ctx.rufus = rows
    ctx.bump("rufus_rag_simulations", len(rows))


# ===================================================================== 4A RankFormer
WEIGHTS = {  # baseline linear model; sums to 1.0
    "lint_compliance": 0.15, "entity_completeness": 0.10, "cosmo_coverage": 0.20, "esci_exact_share": 0.15,
    "rufus_answerability": 0.15, "fapat_coverage": 0.10, "friction_health": 0.05, "sqp_click_efficiency": 0.10,
}


def build_features(ctx: RunContext) -> dict[str, float]:
    errs = [l for l in ctx.lint if l["severity"] == "error"]
    warns = [l for l in ctx.lint if l["severity"] == "warning"]
    lint = 1 - (sum(not l["passed"] for l in errs) * 1.0 + sum(not l["passed"] for l in warns) * 0.4) / max(1, len(errs) + 0.4 * len(warns))
    e = ctx.entities
    ent = sum([bool(e.get("materials")), bool((e.get("dimensions_weight") or {}).get("diameter_cm") or
               (e.get("dimensions_weight") or {}).get("length_cm")), bool((e.get("age_guidance") or {}).get("min_months") is not None),
               bool(e.get("safety_certs")), bool(e.get("functional_claims")),
               bool((e.get("acoustic_sensory") or {}).get("sound") or (e.get("acoustic_sensory") or {}).get("textures"))]) / 6
    cosmo = (sum(float(r["score"]) for r in ctx.cosmo) / len(ctx.cosmo) / 100) if ctx.cosmo else 0.0
    vol = {r["search_query"]: (r["query_volume"] or 0) for r in ctx.sqp}
    tot = sum(vol.get(r["search_query"], 0) for r in ctx.esci) or 1
    esci = sum(vol.get(r["search_query"], 0) for r in ctx.esci if r["esci_label"] == "E") / tot if ctx.esci else 0.0
    rufus = (sum(r["answerable"] for r in ctx.rufus) / len(ctx.rufus)) if ctx.rufus else 0.0
    top = [f for f in ctx.fapat if (f.get("avg_cart_add_lift") or 0) > 0]
    fapat = (sum(bool(f["present_in_pdp"]) for f in top) / len(top)) if top else 0.5
    sev = {"low": 1, "medium": 2, "high": 3, "critical": 5}
    fr = [c for c in ctx.friction if c["theme_type"] == "friction"]
    pain = sum(sev.get(c.get("severity"), 1) * (c.get("mention_count") or 1) for c in fr)
    total_mentions = sum((c.get("mention_count") or 0) for c in ctx.friction) or 1
    friction = max(0.0, 1 - pain / (3 * total_mentions))
    ratios = [float(r["click_share"]) / float(r["impression_share"]) for r in ctx.sqp
              if r.get("impression_share") and r.get("click_share") is not None and float(r["impression_share"]) > 0]
    sqp = min(1.0, (sum(ratios) / len(ratios)) / 1.5) if ratios else 0.5
    return {"lint_compliance": round(max(0, lint), 4), "entity_completeness": round(ent, 4),
            "cosmo_coverage": round(cosmo, 4), "esci_exact_share": round(esci, 4),
            "rufus_answerability": round(rufus, 4), "fapat_coverage": round(fapat, 4),
            "friction_health": round(friction, 4), "sqp_click_efficiency": round(sqp, 4)}


# Policy violations that can get a listing suppressed: each costs a flat 8 points.
HARD_COMPLIANCE_RULES = {"R05_PROMOTIONAL_CLAIM", "R12_MEDICAL_CLAIM", "R13_ABSOLUTE_SAFETY",
                         "R15_CHOKING_WARNING", "R17_COMPETITOR_BRAND"}
COMPLIANCE_PENALTY = 8.0


def compliance_penalty(lint: list[dict]) -> float:
    return COMPLIANCE_PENALTY * sum(1 for l in lint if l["rule_code"] in HARD_COMPLIANCE_RULES and not l["passed"])


def baseline_score(f: dict[str, float], penalty: float = 0.0) -> tuple[float, float, float]:
    readiness = max(0.0, 100 * sum(WEIGHTS[k] * f[k] for k in WEIGHTS) - penalty)
    gap = 100 - readiness
    # Lift estimates: logistic in the gap, capped. CTR is driven by title-facing signals, CVR by PDP depth.
    ctr_drivers = (1 - f["esci_exact_share"]) * 0.5 + (1 - f["lint_compliance"]) * 0.3 + (1 - f["cosmo_coverage"]) * 0.2
    cvr_drivers = (1 - f["rufus_answerability"]) * 0.4 + (1 - f["friction_health"]) * 0.3 + (1 - f["fapat_coverage"]) * 0.3
    ctr = 25 * (2 / (1 + math.exp(-gap / 25)) - 1) * ctr_drivers
    cvr = 20 * (2 / (1 + math.exp(-gap / 25)) - 1) * cvr_drivers
    return round(readiness, 2), round(ctr, 2), round(cvr, 2)


async def run_layer4a(ctx: RunContext) -> None:
    f = build_features(ctx)
    version = MODEL_VERSION_BASELINE
    penalty = compliance_penalty(ctx.lint)
    readiness, ctr, cvr = baseline_score(f, penalty)
    path = ctx.settings.RANKFORMER_MODEL_PATH
    if path and Path(path).exists():
        try:
            import lightgbm as lgb  # optional dependency
            booster = lgb.Booster(model_file=path)
            readiness = float(max(0, min(100, booster.predict([[f[k] for k in WEIGHTS]])[0])))
            version = f"lightgbm:{Path(path).name}"
        except Exception:  # fall back to baseline, but say so
            log.exception("LightGBM model failed; using baseline")
    async with ctx.engine.begin() as conn:
        await insert(conn, "rankformer_predictions", {
            "run_id": ctx.run_id, "tenant_id": ctx.tenant_id, "asin_id": ctx.asin_id, "model_version": version,
            "overall_readiness": readiness,
            "component_scores": {k: round(100 * v, 1) for k, v in f.items()},
            "predicted_ctr_lift_pct": ctr, "predicted_cvr_lift_pct": cvr,
            "feature_vector": {"features": f, "weights": WEIGHTS, "compliance_penalty": penalty}})
    ctx.counts["overall_readiness"] = int(round(readiness))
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
    text_ = " ".join([rw.get("title", ""), *rw.get("bullets", []), rw.get("backend_keywords", "")]).lower()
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
    title = " ".join(words)[:200].rstrip(" ,-")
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
    return {"title": title, "bullets": bullets, "description": desc, "backend_keywords": backend,
            "change_rationale": [
                {"field": "title", "change": "removed promotional phrase and repeated words", "reason": "R03/R05"},
                {"field": "bullets", "change": "replaced medical claims with functional language", "reason": "R12"},
                {"field": "backend_keywords", "change": "removed competitor brand and visible duplicates; added protected roots",
                 "reason": "R11/R17 and zero-regression"}]}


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
            "rufus_unanswered": [r["missing_info"] for r in ctx.rufus if not r["answerable"]],
            "fapat_missing": [f for f in ctx.fapat if not f["present_in_pdp"]][:10],
            "friction_fixes": [c.get("recommended_pdp_fix") for c in ctx.friction if c.get("recommended_pdp_fix")]}
    missing: list[str] = []
    prev_lint: list[dict] = []
    for attempt in range(1, ctx.settings.REWRITE_MAX_ATTEMPTS + 1):
        prompt = json.dumps({
            "source_listing": {k: ctx.pdp.get(k) for k in ("title", "bullets", "description", "backend_keywords", "a_plus_text")},
            "protected_keyword_roots": sorted({r for p in protected for r in p["roots"]}),
            "lint_failures": [{"rule": l["rule_code"], "message": l["message"], "evidence": l["evidence"]} for l in lint_fail],
            "gaps": gaps, "facts": ctx.entities,
            "previous_attempt_missing_roots": missing,
            "previous_attempt_lint_errors": prev_lint,
        }, ensure_ascii=False, default=str)
        rw = await ctx.llm.generate_json(sub_layer="4C", model=ctx.settings.PRO_MODEL, system=REWRITE_SYSTEM,
                                         prompt=prompt, schema=REWRITE_SCHEMA,
                                         fixture=lambda m=list(missing): fixture_rewrite(ctx.pdp, protected, m, ctx.entities),
                                         temperature=0.4)
        pct, missing = retention_check(rw, protected)
        new_lint = lint_pdp({**ctx.pdp, **{k: rw.get(k) for k in ("title", "bullets", "description", "backend_keywords")}})
        lint_errors = [{"rule": l.rule_code, "message": l.message, "evidence": l.evidence}
                       for l in new_lint if not l.passed and l.severity == "error"]
        ok = pct == 100.0 and not lint_errors
        log.info("4C attempt %d: retention %.1f%% missing=%s lint_errors=%d", attempt, pct, missing, len(lint_errors))
        if ok:
            async with ctx.engine.begin() as conn:
                rid = await insert(conn, "listing_rewrites", {
                    "run_id": ctx.run_id, "tenant_id": ctx.tenant_id, "asin_id": ctx.asin_id,
                    "base_snapshot_id": ctx.snapshot_id, "proposed_title": rw["title"],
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
