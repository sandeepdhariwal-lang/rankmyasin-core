"""Shared analysis core (v3). Used by the paid pipeline layers and by the free report.

Every function takes plain data (PDP dict, catalog facts) plus the LLM gateway and returns plain
data, so both tiers apply exactly the same checks. Database writes stay in the callers.
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from app.layers.catalog import facts_text
from app.layers.layer1_linter import ABSOLUTE_SAFETY, MEDICAL, PROMO, STOPWORDS, lint_pdp
from app.prompts import (COSMO_RELATIONS, COSMO_SCHEMA, COSMO_SYSTEM, IMAGE_SYSTEM, NER_SCHEMA, NER_SYSTEM,
                         RUFUS_QUESTION_SYSTEM, RUFUS_SYSTEM, TITLE_HIGHLIGHTS_SYSTEM)

TITLE_MAX, HIGHLIGHTS_MAX = 75, 125


def pdp_text(pdp: dict) -> str:
    return "\n".join([pdp.get("title") or "", pdp.get("item_highlights") or "", *(pdp.get("bullets") or []),
                      pdp.get("description") or "", pdp.get("a_plus_text") or ""]).strip()


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


# ============================================================== entities (1C)
NEGATED = re.compile(r"(?:\b(?:no|without|zero|free of|free from)\s+(?:\w+\s+){0,2}?{m}\b)|(?:\b{m}[-\s]free\b)", re.I)


def _negated(material: str, text: str) -> bool:
    m = re.escape(material.split()[-1])
    return bool(re.search(NEGATED.pattern.replace("{m}", m), text, re.I))


def merge_entities(llm_out: dict, rules: dict, facts: dict | None, text: str) -> dict:
    """LLM + deterministic rules + catalog facts. Negated materials never count as materials."""
    from app.layers.layer1_ner import _merge
    ents = _merge(llm_out, rules)
    excluded = {e.lower() for e in llm_out.get("excluded_materials") or []}
    excluded |= {str(x).lower() for x in (facts or {}).get("material_free") or []}
    for m in list(ents.get("materials", [])):
        if _negated(m["name"], text):
            excluded.add(m["name"].lower())
    ents["materials"] = [m for m in ents.get("materials", [])
                         if m["name"].lower() not in excluded and not _negated(m["name"], text)]
    ents["excluded_materials"] = sorted(excluded)
    if facts:
        have = {_norm(m["name"]) for m in ents["materials"]}
        for cm in facts.get("materials") or []:
            if _norm(cm) not in have:
                ents["materials"].append({"name": cm, "detail": "catalog attribute"})
        dw = dict(ents.get("dimensions_weight") or {})
        d = facts.get("dimensions_cm") or {}
        if not (dw.get("length_cm") or dw.get("diameter_cm")) and d:
            dw.update({"length_cm": d.get("length"), "width_cm": d.get("width"), "height_cm": d.get("height"),
                       "source": f"catalog {facts.get('dimensions_source')}"})
        if not dw.get("weight_g") and facts.get("weight_g"):
            dw.update({"weight_g": facts["weight_g"], "weight_source": f"catalog {facts.get('weight_source')}"})
        ents["dimensions_weight"] = dw
        if not ents.get("care") and facts.get("care_instructions"):
            ents["care"] = facts["care_instructions"]
            ents["care_source"] = "catalog"
        ag = dict(ents.get("age_guidance") or {})
        ag["catalog_min_months"] = facts.get("min_age_months")
        ag["catalog_age_range"] = facts.get("age_range_description")
        ents["age_guidance"] = ag
    return ents


async def extract_entities(llm, s, pdp: dict, facts: dict | None, sub_layer: str = "1C") -> dict:
    from app.layers.layer1_ner import rule_extract
    text = pdp_text(pdp)
    rules = rule_extract(text, pdp.get("raw_attributes"))
    prompt = ("LISTING:\n" + json.dumps({k: pdp.get(k) for k in ("title", "item_highlights", "bullets",
                                                                  "description", "a_plus_text")}, ensure_ascii=False)
              + "\n\nCATALOG FACTS:\n" + (facts_text(facts) if facts else "(none)"))
    out = await llm.generate_json(sub_layer=sub_layer, model=s.FLASH_MODEL, system=NER_SYSTEM, prompt=prompt,
                                  schema=NER_SCHEMA, fixture=lambda: {**rules, "excluded_materials": [], "care": None})
    return merge_entities(out, rules, facts, text)


# ============================================================== catalog cross-checks
def _listing_age_mins(text: str) -> set[int]:
    from app.layers.layer1_linter import age_minimums
    mins = age_minimums(text)
    if re.search(r"\bnewborns?\b", text, re.I) and not mins:
        mins.add(0)
    return mins


def _f(code: str, severity: str, message: str, evidence: str | None = None, fix: str | None = None) -> dict:
    return {"code": code, "severity": severity, "message": message, "evidence": evidence, "fix": fix}


def catalog_crosschecks(pdp: dict, facts: dict | None, ents: dict) -> list[dict]:
    """Listing copy vs Amazon's catalog record. Severity: critical > high > medium > info."""
    out: list[dict] = []
    title = pdp.get("title") or ""
    text = pdp_text(pdp)
    low = text.lower()
    if len(title) > TITLE_MAX:
        out.append(_f("TITLE_OVER_75", "critical",
                      f"Title is {len(title)} characters; Amazon's limit is 75 since 27 Jul 2026. Over-limit titles "
                      "are rejected on edit and rewritten by Amazon's AI, and Item Highlights stay unavailable.",
                      title[TITLE_MAX:], "Shorten the title to 75 characters and move the rest to Item Highlights."))
    mins = _listing_age_mins(text)
    if len(mins) > 1:
        out.append(_f("AGE_CONFLICT_IN_COPY", "high",
                      f"The listing states different minimum ages: {sorted(mins)} months.",
                      ", ".join(f"{m} months" for m in sorted(mins)), "Use one age grade everywhere."))
    cmin = (facts or {}).get("min_age_months")
    if cmin is not None and mins and cmin not in mins:
        out.append(_f("AGE_CONFLICT_CATALOG", "high",
                      f"Catalog minimum age is {cmin} months, but the copy says {sorted(mins)} months. "
                      "Rufus reads both and may repeat the conflict.",
                      f"manufacturer_minimum_age={cmin}", "Make the catalog age fields match the copy."))
    if facts:
        for cm in facts.get("materials") or []:
            key = cm.lower().replace(" wood", "").strip()
            if key and key not in low:
                out.append(_f("CATALOG_MATERIAL_NOT_IN_COPY", "medium",
                              f"Catalog lists material '{cm}', but the copy never mentions it.", cm,
                              f"Remove '{cm}' from the catalog material field if it is wrong, or state it in the copy."))
        brand = facts.get("brand") or ""
        if brand and _norm(brand) in _norm(text):
            pat = r"\s*".join(re.escape(w) for w in brand.split())
            spelled = {m.group(0) for m in re.finditer(pat, text, re.I)}
            if any(sp != brand for sp in spelled):
                out.append(_f("BRAND_SPELLING", "info",
                              f"Brand is '{brand}' in the catalog but written {sorted(spelled)} in the copy.",
                              ", ".join(sorted(spelled)), "Use one brand spelling everywhere."))
        if facts.get("care_instructions") and not re.search(r"\b(clean|wash|wipe|rinse|care)\b", low):
            out.append(_f("CARE_ONLY_IN_CATALOG", "medium",
                          "Care instructions exist in the catalog but not in the copy shoppers read.",
                          str(facts["care_instructions"])[:120], "Add one bullet with the cleaning method."))
        d = facts.get("dimensions_cm") or {}
        if any(d.values()) and not re.search(r"\d+(?:\.\d+)?\s*(?:cm|mm|inch|in\b|\")", text, re.I):
            out.append(_f("SIZE_ONLY_IN_CATALOG", "medium",
                          "Dimensions are in the catalog but not in the copy; shoppers ask whether it fits small hands.",
                          json.dumps(d), "State the size (and weight) in a bullet."))
        if facts.get("weight_g") and not re.search(r"\d+(?:\.\d+)?\s*(?:g\b|grams?|oz|ounces?)", text, re.I):
            out.append(_f("WEIGHT_ONLY_IN_CATALOG", "info", "Weight is in the catalog but not in the copy.",
                          f"{facts['weight_g']} g ({facts.get('weight_source')})", "Add the weight next to the size."))
        if facts.get("weight_source") == "package":
            out.append(_f("ITEM_WEIGHT_MISSING", "info",
                          "Only the package weight is set; the item weight field is empty.", None,
                          "Fill item_weight in the catalog."))
    if re.search(r"astm|cpsia|en\s?71", low):
        out.append(_f("CERT_CLAIM_NEEDS_PROOF", "info",
                      "The listing names a safety standard. Keep the test report and Children's Product "
                      "Certificate on file; Amazon can ask for them.", None, None))
    if len(pdp.get("bullets") or []) > 5:
        out.append(_f("BULLETS_OVER_5", "info", f"{len(pdp['bullets'])} bullets in the catalog; many placements show 5.",
                      None, "Put the most important facts in bullets 1-5."))
    if not pdp.get("description"):
        out.append(_f("NO_DESCRIPTION", "medium", "No product description.", None, "Add a description."))
    order = {"critical": 0, "high": 1, "medium": 2, "info": 3}
    return sorted(out, key=lambda x: order[x["severity"]])


# ============================================================== COSMO (3B)
CONCRETE = re.compile(r"\d|astm|cpsia|en\s?71|ukca|\bce\b|fsc|bpa|phthalate|lead[-\s]free|beech|walnut|maple|"
                      r"cherry|bamboo|silicone|cotton|rubber|wood\b|hardwood|untreated|unfinished|unpainted|"
                      r"no paint|no plastic|wipe|wash|rinse|air[-\s]dry|boil|steriliz|dishwasher|freez|fridge|"
                      r"months?|newborn|rattle|beads?|ring|petal", re.I)


def _has_concrete(quote: str, facts: dict | None) -> bool:
    """A quote is concrete if it has a number, a named standard, a named material or a physical method."""
    if CONCRETE.search(quote):
        return True
    mats = [m.lower().split()[0] for m in (facts or {}).get("materials") or [] if m]
    return any(m and m in quote.lower() for m in mats)



async def cosmo_critic(llm, s, pdp: dict, facts: dict | None, queries: list[str], friction: list[str],
                       sub_layer: str = "3B", model: str | None = None) -> list[dict]:
    from app.layers.layer3_semantics import fixture_cosmo
    text = pdp_text(pdp)
    prompt = ("PDP TEXT:\n<<<\n" + text + "\n>>>\n\nCATALOG FACTS (not quotable):\n" +
              (facts_text(facts) if facts else "(none)") +
              "\n\nTOP SEARCH QUERIES:\n" + ("\n".join(queries) or "(not available)") +
              "\n\nREVIEW FRICTION THEMES:\n" + ("\n".join(f"- {f}" for f in friction) or "(not available)"))
    data = await llm.generate_json(sub_layer=sub_layer, model=model or s.PRO_MODEL, system=COSMO_SYSTEM,
                                   prompt=prompt, schema=COSMO_SCHEMA,
                                   fixture=lambda: fixture_cosmo(text, {"title": pdp.get("title") or "",
                                                                        "bullets": pdp.get("bullets") or []}))
    valid = {r for r, _ in COSMO_RELATIONS}
    early = "\n".join([pdp.get("title") or "", pdp.get("item_highlights") or "", *(pdp.get("bullets") or [])[:2]])
    rows, seen = [], set()
    for r in data.get("relations", []):
        rel = r.get("relation_type")
        if rel not in valid or rel in seen:
            continue
        seen.add(rel)
        quote, cov, score = r.get("evidence_quote"), r.get("coverage", "missing"), float(r.get("score", 0))
        spec = r.get("has_concrete_spec")
        if spec is None:  # fixture or older model output: infer from the quote
            spec = bool(quote and re.search(r"\d|astm|cpsia|beech|walnut|maple|silicone|cotton", quote, re.I))
        if quote and quote not in text:  # evidence must be verbatim
            quote, cov, score, spec = None, ("implicit" if cov == "explicit" else cov), min(score, 45.0), False
        if quote:
            spec = bool(spec) and _has_concrete(quote, facts)   # the model's "concrete" claim is checked
            if score >= 90 and quote not in early:              # 90+ needs title / highlights / bullets 1-2
                score = 89.0
        if cov == "explicit" and not spec:
            score = min(score, 70.0)       # depth cap: generic mentions never exceed 70
        if cov == "implicit":
            score = min(score, 49.0)
        if cov == "missing":
            score = min(score, 29.0)
        if quote and (MEDICAL.search(quote) or ABSOLUTE_SAFETY.search(quote)):
            score = min(score, 29.0)
        rows.append({"relation_type": rel, "tail_entity": r.get("tail_entity"), "score": round(max(0.0, score), 1),
                     "coverage": cov, "evidence_quote": quote, "has_concrete_spec": bool(spec),
                     "recommended_fix": r.get("recommended_fix")})
    for rel, _ in COSMO_RELATIONS:  # model skipped a relation: count it as missing, never as perfect
        if rel not in seen:
            rows.append({"relation_type": rel, "tail_entity": None, "score": 0.0, "coverage": "missing",
                         "evidence_quote": None, "has_concrete_spec": False, "recommended_fix": None})
    return rows


# ============================================================== Rufus (4B)
QUESTION_BANK_V3 = [  # (question, priority, intent, answer keywords) fixture + fallback set
    ("What age is this suitable for, and is it safe for a newborn?", "MUST", "age", ["months", "newborn", "age"]),
    ("What exactly is it made of, and is the wood finished or treated?", "MUST", "material",
     ["beech", "wood", "silicone", "untreated", "unfinished", "paint"]),
    ("Is it tested to safety standards like ASTM F963 or CPSIA?", "MUST", "safety", ["astm", "cpsia", "tested"]),
    ("Are there any small parts or choking risks?", "MUST", "choking", ["choking", "small parts", "one piece", "solid"]),
    ("How do I clean it, and can it be boiled or sterilized?", "MUST", "care", ["clean", "wash", "wipe", "boil", "steril"]),
    ("Will the wood splinter, crack or get moldy if it gets wet?", "MUST", "durability",
     ["splinter", "crack", "mold", "smooth", "sanded", "dry"]),
    ("Is it BPA-free and free of plastic and paint?", "MUST", "material", ["bpa", "plastic", "paint"]),
    ("How big is it, and can small hands hold it?", "SHOULD", "size", ["inch", "cm", "grip", "hold", "hands"]),
    ("How much does it weigh?", "SHOULD", "size", ["oz", "gram", " g ", "lightweight"]),
    ("Is the rattle sound loud or gentle?", "SHOULD", "sound", ["rattle", "sound", "gentle", "soft"]),
    ("Does it help with motor skills or sensory development?", "SHOULD", "development",
     ["develop", "motor", "sensory", "coordination", "grasp"]),
    ("Can it attach to a pacifier clip or stroller?", "SHOULD", "compatibility", ["clip", "strap", "stroller"]),
    ("Does it come in gift-ready packaging?", "SHOULD", "gift", ["gift box", "packag", "gift-ready", "box"]),
    ("Can it go in the fridge or freezer for extra relief?", "SHOULD", "care", ["fridge", "freez", "chill"]),
    ("How do I care for the wood over time (oiling)?", "SHOULD", "care", ["oil", "beeswax", "condition"]),
    ("Is it suitable for back molars?", "SHOULD", "fit", ["molar", "back teeth"]),
    ("What colors or shapes does it come in?", "SHOULD", "variant", ["color", "flower", "shape"]),
    ("Is it Montessori-friendly?", "SHOULD", "values", ["montessori", "waldorf"]),
]


def category_questions(questions: list[dict]) -> list[dict]:
    return [q for q in questions if q.get("scope", "category") == "category"]


def question_set_id(questions: list[dict]) -> str:
    return hashlib.sha256(json.dumps([q["question"] for q in questions]).encode()).hexdigest()[:16]


async def rufus_questions(llm, s, pdp: dict, facts: dict | None, ents: dict, friction: list[str],
                          customer_qs: list[str], query_qs: list[str], n: int, sub_layer: str = "4B") -> list[dict]:
    ctx = {"product_type": (facts or {}).get("product_type") or (facts or {}).get("item_type_keyword"),
           "title": pdp.get("title"), "facts": {k: ents.get(k) for k in ("materials", "excluded_materials",
                                                                         "age_guidance", "safety_certs",
                                                                         "dimensions_weight", "acoustic_sensory")},
           "catalog_facts": facts_text(facts) if facts else None, "review_themes": friction[:20],
           "customer_questions": customer_qs[:20], "question_like_search_queries": query_qs[:20]}
    product_intents = {"values", "fit", "variant", "compatibility"}
    fixture = {"questions": [{"question": q, "priority": p, "intent_category": i,
                              "scope": "product" if i in product_intents else "category"}
                             for q, p, i, _ in QUESTION_BANK_V3[:n]]}
    out = await llm.generate_json(sub_layer=sub_layer, model=s.FLASH_MODEL, system=RUFUS_QUESTION_SYSTEM,
                                  prompt=f"N = {n}\nCONTEXT:\n" + json.dumps(ctx, ensure_ascii=False, default=str),
                                  schema=None, fixture=lambda: fixture)
    qs, seen = [], set()
    for q in out.get("questions", []):
        if isinstance(q, str):
            q = {"question": q, "priority": "SHOULD", "intent_category": "other"}
        text_ = str(q.get("question") or "").strip()
        if not text_ or text_.lower() in seen:
            continue
        seen.add(text_.lower())
        qs.append({"question": text_, "priority": "MUST" if q.get("priority") == "MUST" else "SHOULD",
                   "scope": "product" if q.get("scope") == "product" else "category",
                   "intent_category": str(q.get("intent_category") or "other")[:40]})
    return qs[:n] or fixture["questions"]


def _fixture_answers(questions: list[dict], text: str, facts: dict | None) -> dict:
    sents = [x.strip() for x in re.split(r"(?<=[.!?])\s+|\n", text) if len(x.strip()) > 8]
    bank = {q: k for q, _, _, k in QUESTION_BANK_V3}
    ans = []
    for q in questions:
        keys = bank.get(q["question"]) or [w for w in re.findall(r"[a-z]{4,}", q["question"].lower())
                                            if w not in STOPWORDS]
        hits = [x for x in sents if any(k in x.lower() for k in keys)]
        status = "full" if len(hits) >= 2 else ("partial" if hits else "none")
        ans.append({"buyer_question": q["question"], "simulated_answer": " ".join(hits[:2]) or "The listing doesn't say.",
                    "answer_status": status, "evidence_quotes": hits[:2], "catalog_only": False,
                    "missing_info": None if status == "full" else f"A direct, specific answer to: {q['question']}"})
    return {"answers": ans}


async def rufus_answers(llm, s, pdp: dict, facts: dict | None, questions: list[dict],
                        sub_layer: str = "4B") -> list[dict]:
    text = pdp_text(pdp)
    out = await llm.generate_json(
        sub_layer=sub_layer, model=s.FLASH_MODEL, system=RUFUS_SYSTEM,
        prompt="PDP TEXT:\n<<<\n" + text + "\n>>>\nCATALOG FACTS (not quotable):\n" +
               (facts_text(facts) if facts else "(none)") + "\nQUESTIONS:\n" +
               json.dumps([q["question"] for q in questions], ensure_ascii=False),
        schema=None, fixture=lambda: _fixture_answers(questions, text, facts))
    answers = out.get("answers", [])
    rows = []
    for i, q in enumerate(questions):
        a = answers[i] if i < len(answers) and isinstance(answers[i], dict) else {}
        quotes = [x for x in a.get("evidence_quotes") or [] if isinstance(x, str)]
        verified = [x for x in quotes if x in text]
        status = a.get("answer_status") if a.get("answer_status") in ("full", "partial", "none") else \
            ("full" if a.get("answerable") else "none")
        missing = a.get("missing_info")
        catalog_only = bool(a.get("catalog_only"))
        # Post-checks: the model's verdict must agree with its own evidence and its own "missing" note.
        if status == "full" and missing:
            status = "partial"
        if status in ("full", "partial") and not verified:
            status = "partial" if catalog_only else "none"
            missing = missing or ("Stated only in catalog attributes; add it to the copy." if catalog_only
                                  else "No verifiable statement in the listing.")
        rows.append({"question_rank": i + 1, "buyer_question": q["question"], "priority": q["priority"],
                     "scope": q.get("scope", "category"),
                     "intent_category": q["intent_category"], "simulated_answer": a.get("simulated_answer"),
                     "answer_status": status, "answerable": status == "full",
                     "grounding_score": round(len(verified) / len(quotes), 3) if quotes else 0.0,
                     "evidence_quotes": verified, "catalog_only": catalog_only,
                     "missing_info": None if status == "full" else missing})
    return rows


def rufus_coverage(rows: list[dict]) -> float | None:
    """MUST counts double; full=1, partial=0.5, none=0."""
    if not rows:
        return None
    w = {"MUST": 1.0, "SHOULD": 0.5}
    v = {"full": 1.0, "partial": 0.5, "none": 0.0}
    return sum(w[r["priority"]] * v[r["answer_status"]] for r in rows) / sum(w[r["priority"]] for r in rows)


# ============================================================== title + highlights
def listing_age_grade(pdp: dict) -> tuple[str | None, bool]:
    """The age grade as the listing states it (title first, then bullets in order), and whether the copy
    states more than one minimum age."""
    from app.layers.layer1_linter import AGE_CHAIN, AGE_MIN, age_minimums
    grade = None
    for chunk in [pdp.get("title") or "", *(pdp.get("bullets") or [])]:
        m = AGE_CHAIN.search(chunk) or AGE_MIN.search(chunk)
        if m:
            grade = m.group(0).strip()
            break
    return grade, len(age_minimums(pdp_text(pdp))) > 1


def required_title_words(pdp: dict, facts: dict | None, market_words: list[str]) -> list[str]:
    """Market vocabulary + the material word(s) the current title already uses."""
    title = (pdp.get("title") or "").lower()
    mats = []
    for m in (facts or {}).get("materials") or []:
        w = m.lower().replace(" wood", "").strip()
        for cand in (w + "wood", w):
            if cand and cand in title:
                mats.append(cand)
                break
    return sorted(set(market_words) | set(mats))


def _title_problems(t: str, h: str, brand: str | None, required: list[str], age: str | None,
                    orig_len: int) -> list[str]:
    probs = []
    if len(t) > TITLE_MAX:
        probs.append(f"title is {len(t)} characters (max {TITLE_MAX})")
    if len(h) > HIGHLIGHTS_MAX:
        probs.append(f"highlights are {len(h)} characters (max {HIGHLIGHTS_MAX})")
    if PROMO.search(t + " " + h) or MEDICAL.search(t + " " + h) or ABSOLUTE_SAFETY.search(t + " " + h):
        probs.append("restricted wording")
    if re.search(r"[!$?_{}^~#<>*]", t):
        probs.append("restricted characters in title")
    if brand and brand not in t:
        probs.append(f"brand must appear exactly as '{brand}'")
    both = (t + " " + h).lower()
    miss = [w for w in required if w not in both]
    if miss:
        probs.append(f"missing required words: {miss}")
    if age:
        nums = re.findall(r"\d+", age)
        if nums and not all(n in t for n in nums):
            probs.append(f"title must state the age grade '{age}'")
    if orig_len >= 60 and len(t) < 60:
        probs.append(f"title uses only {len(t)} of {TITLE_MAX} characters")
    return probs


async def title_and_highlights(llm, s, pdp: dict, facts: dict | None, protected: list[str],
                               sub_layer: str = "4C") -> dict:
    title = pdp.get("title") or ""
    brand = (facts or {}).get("brand") or pdp.get("brand")
    age, conflict = listing_age_grade(pdp)
    required = required_title_words(pdp, facts, protected)

    def fixture():
        parts = [p_.strip() for p_ in re.split(r"\s*[|,–-]\s*", title) if p_.strip()]
        t = brand or ""
        for p_ in parts:
            if brand and _norm(p_) == _norm(brand):
                continue
            if len((t + " " + p_).strip()) <= TITLE_MAX:
                t = (t + " " + p_).strip()
        if age and age not in t and len(t + ", " + age) <= TITLE_MAX:
            t += ", " + age
        rest = [p_ for p_ in parts if p_ not in t]
        return {"title": t, "item_highlights": ", ".join(rest)[:HIGHLIGHTS_MAX], "kept_words": required,
                "moved_to_highlights": rest, "dropped": [], "age_conflict_flag": conflict}

    note: list[str] = []
    best = None
    for _ in range(3):
        out = await llm.generate_json(
            sub_layer=sub_layer, model=s.FLASH_MODEL, system=TITLE_HIGHLIGHTS_SYSTEM,
            prompt=json.dumps({"BRAND": brand, "REQUIRED": required, "AGE GRADE": age, "AGE_CONFLICT": conflict,
                               "listing": {k: pdp.get(k) for k in ("title", "bullets")},
                               "catalog_facts": facts_text(facts) if facts else None,
                               "problems_with_previous_attempt": note}, ensure_ascii=False),
            schema=None, fixture=fixture)
        t, h = str(out.get("title") or "").strip(), str(out.get("item_highlights") or "").strip()
        note = _title_problems(t, h, brand, required, age, len(title))
        cand = {**out, "title": t, "item_highlights": h, "title_len": len(t), "highlights_len": len(h),
                "valid": not note, "problems": note, "age_grade_used": age, "age_conflict_flag": conflict,
                "required_words": required, "brand": brand}
        if best is None or len(note) < len(best["problems"]):
            best = cand
        if not note:
            break
    return best or {}


# ============================================================== images
async def image_review(llm, s, images: list[dict], facts: dict | None, sub_layer: str = "IMG") -> dict | None:
    """Gemini vision over the carousel (URLs come from the Catalog Items API). None if images unavailable."""
    import httpx
    picks = [im for im in images if im.get("url")][: s.FREE_MAX_IMAGES]
    if not picks:
        return None
    def fixture():
        variants = {im["variant"] for im in picks}
        return {"main_image": {"white_background": True, "product_fills_frame": True,
                               "text_or_badges_on_main": False, "notes": "fixture"},
                "coverage": {"scale_or_in_hand": len(variants) >= 4, "dimensions_infographic": len(variants) >= 5,
                             "material_closeup": len(variants) >= 3, "safety_or_certification_callout": False,
                             "lifestyle_in_use": len(variants) >= 4, "packaging_or_gift": len(variants) >= 6,
                             "care_instructions": False},
                "claims_in_images": [], "risky_image_claims": [], "recommended_shots": []}
    blobs: list[tuple[bytes, str]] = []
    if llm.live:
        async with httpx.AsyncClient(timeout=20, follow_redirects=True) as http:
            for im in picks:
                try:
                    r = await http.get(im["url"])
                    if r.status_code == 200 and r.headers.get("content-type", "").startswith("image/"):
                        blobs.append((r.content, r.headers["content-type"].split(";")[0]))
                except httpx.HTTPError:
                    continue
        if not blobs:
            return None
    out = await llm.generate_json(sub_layer=sub_layer, model=s.FLASH_MODEL, system=IMAGE_SYSTEM,
                                  prompt="PRODUCT FACTS:\n" + (facts_text(facts) if facts else "(none)") +
                                         f"\nIMAGES: {len(blobs) or len(picks)} in carousel order.",
                                  schema=None, fixture=fixture, images=blobs or None)
    out["images_reviewed"] = len(blobs) or len(picks)
    return out


def image_crosschecks(rev: dict | None, facts: dict | None) -> list[dict]:
    """Run the copy rules over text read from the images, and compare image figures with the catalog."""
    if not rev:
        return []
    out = []
    claims = [str(c) for c in rev.get("claims_in_images") or []]
    for c in claims:
        for name, rx in (("medical", MEDICAL), ("absolute safety", ABSOLUTE_SAFETY), ("promotional", PROMO)):
            if rx.search(c):
                out.append(_f("IMAGE_RESTRICTED_WORDING", "high", f"Image text uses {name} wording: '{c}'.", c,
                              "Reword the image text; the copy rules apply to images too."))
    blob = " ".join(claims)
    w = (facts or {}).get("weight_g")
    if w:
        for m in re.finditer(r"(\d+(?:\.\d+)?)\s*(g|grams?|oz|ounces?)\b", blob, re.I):
            g = float(m.group(1)) * (28.3495 if m.group(2).lower().startswith("o") else 1)
            if abs(g - w) / w > 0.10:
                out.append(_f("IMAGE_WEIGHT_MISMATCH", "medium",
                              f"An image states {m.group(0)} ({g:.0f} g) but the catalog says {w:.0f} g.",
                              m.group(0), "Correct whichever figure is wrong so Rufus and shoppers see one weight."))
                break
    dims = [v for v in ((facts or {}).get("dimensions_cm") or {}).values() if v]
    if dims:
        for m in re.finditer(r"(\d+(?:\.\d+)?)\s*(cm|mm|in(?:ch(?:es)?)?\b|\")", blob, re.I):
            u = m.group(2).lower()
            v = float(m.group(1)) * (0.1 if u == "mm" else 2.54 if u.startswith("in") or u == '"' else 1)
            if min(abs(v - d) / d for d in dims) > 0.15:
                out.append(_f("IMAGE_SIZE_MISMATCH", "medium",
                              f"An image states {m.group(0)}, which matches none of the catalog dimensions {dims} cm.",
                              m.group(0), "Align the image and catalog measurements."))
                break
    return out


def image_score(rev: dict | None) -> float | None:
    if not rev:
        return None
    cov = rev.get("coverage") or {}
    main = rev.get("main_image") or {}
    pts = sum(bool(v) for v in cov.values()) / max(1, len(cov))
    main_ok = 1.0 if main.get("white_background") and not main.get("text_or_badges_on_main") else 0.5
    risky = 0.2 if (rev.get("risky_image_claims") or rev.get("_restricted_text")) else 0.0
    return round(max(0.0, 0.7 * pts + 0.3 * main_ok - risky), 4)


# ============================================================== scoring
BASE_WEIGHTS = {
    "lint_compliance": 0.15, "entity_completeness": 0.10, "cosmo_coverage": 0.20, "rufus_answerability": 0.20,
    "catalog_consistency": 0.10, "image_coverage": 0.10,
    # paid tier only (null in the free tier, so they drop out and the rest are renormalized)
    "esci_exact_share": 0.15, "fapat_coverage": 0.10, "friction_health": 0.05, "sqp_click_efficiency": 0.10,
}
HARD_COMPLIANCE_RULES = {"R01_TITLE_LENGTH", "R05_PROMOTIONAL_CLAIM", "R12_MEDICAL_CLAIM", "R13_ABSOLUTE_SAFETY",
                         "R15_CHOKING_WARNING", "R17_COMPETITOR_BRAND"}
COMPLIANCE_PENALTY = 8.0
CROSSCHECK_COST = {"critical": 0.35, "high": 0.25, "medium": 0.1, "info": 0.0}


def lint_score(lint: list[dict]) -> float:
    errs = [l for l in lint if l["severity"] == "error"]
    warns = [l for l in lint if l["severity"] == "warning"]
    bad = sum(not l["passed"] for l in errs) + 0.4 * sum(not l["passed"] for l in warns)
    return round(max(0.0, 1 - bad / max(1, len(errs) + 0.4 * len(warns))), 4)


def entity_score(e: dict) -> float:
    dw = e.get("dimensions_weight") or {}
    return round(sum([bool(e.get("materials")), bool(dw.get("length_cm") or dw.get("diameter_cm")),
                      bool(dw.get("weight_g")), (e.get("age_guidance") or {}).get("min_months") is not None,
                      bool(e.get("safety_certs")), bool(e.get("care")),
                      bool((e.get("acoustic_sensory") or {}).get("sound") or (e.get("acoustic_sensory") or {}).get("textures"))])
                 / 7, 4)


def cosmo_score(rows: list[dict]) -> float | None:
    return round(sum(r["score"] for r in rows) / len(rows) / 100, 4) if rows else None


def consistency_score(findings: list[dict]) -> float:
    # the title limit is already penalized by lint rule R01, so it is not counted twice here
    return round(max(0.0, 1 - sum(CROSSCHECK_COST[f["severity"]] for f in findings if f["code"] != "TITLE_OVER_75")), 4)


def readiness(features: dict[str, float | None], lint: list[dict]) -> dict:
    active = {k: w for k, w in BASE_WEIGHTS.items() if features.get(k) is not None}
    tot = sum(active.values()) or 1.0
    raw = sum(w / tot * float(features[k]) for k, w in active.items())
    penalty = COMPLIANCE_PENALTY * sum(1 for l in lint if l["rule_code"] in HARD_COMPLIANCE_RULES and not l["passed"])
    return {"overall": round(max(0.0, 100 * raw - penalty), 1), "penalty": penalty,
            "weights_used": {k: round(w / tot, 4) for k, w in active.items()},
            "components": {k: (round(100 * v, 1) if v is not None else None) for k, v in features.items()},
            "missing_inputs": sorted(k for k in BASE_WEIGHTS if features.get(k) is None)}


def lint_dicts(pdp: dict) -> list[dict]:
    return [r.__dict__ for r in lint_pdp(pdp)]
