"""Layer 1C: entity extraction (Gemini 2.5 Flash, structured JSON) -> extracted_entities.

The rule-based extractor below is the fixture-mode stand-in and also a sanity
check: deterministic facts it finds are merged into the LLM output if missed.
"""
from __future__ import annotations

import json
import re

from app.context import RunContext
from app.db import insert
from app.layers.layer1_linter import MEDICAL

MATERIALS = [
    ("european beechwood", "European beechwood"), ("beechwood", "beechwood"), ("beech wood", "beechwood"),
    ("walnut", "walnut"), ("maple", "maple"), ("cherry wood", "cherry wood"),
    ("food-grade silicone", "food-grade silicone"), ("food grade silicone", "food-grade silicone"),
    ("silicone", "silicone"), ("organic cotton", "organic cotton"), ("cotton", "cotton"),
    ("natural rubber", "natural rubber"), ("bamboo", "bamboo"),
]
CERTS = [
    (r"ASTM\s*F[-\s]?963", "ASTM F963"), (r"\bCPSIA\b", "CPSIA"), (r"\bEN\s?71\b", "EN71"),
    (r"BPA[-\s]free", "BPA free"), (r"phthalate[-\s]free", "phthalate free"), (r"lead[-\s]free", "lead free"),
    (r"PVC[-\s]free|free from[^.]*PVC", "PVC free"),
]
SOUNDS = ["rattle", "crinkle", "bell", "chime", "squeak", "clack"]
TEXTURES = ["textured", "smooth", "bumpy", "ridged", "soft"]
COLORS = ["pink", "blue", "green", "yellow", "white", "grey", "gray", "purple", "orange", "red", "natural"]


def rule_extract(text: str, raw_attrs: dict | None = None) -> dict:
    low = text.lower()
    mats, seen = [], set()
    for key, name in MATERIALS:
        if key in low and not any(name in s or s in name for s in seen):
            seen.add(name)
            mats.append({"name": name, "detail": None})
    certs = []
    for pat, std in CERTS:
        m = re.search(pat, text, re.I)
        if m:
            a, b = max(0, m.start() - 30), min(len(text), m.end() + 30)
            certs.append({"standard": std, "evidence": text[a:b].strip()})
    raw_dims = re.findall(r"\d+(?:\.\d+)?\s*(?:inch(?:es)?|in\b|cm|mm|oz|g\b|grams?|lbs?)", text, re.I)
    dims: dict = {"length_cm": None, "width_cm": None, "diameter_cm": None, "weight_g": None, "raw": raw_dims}
    if m := re.search(r"(\d+(?:\.\d+)?)\s*cm", text):
        dims["diameter_cm"] = float(m.group(1))
    elif m := re.search(r"(\d+(?:\.\d+)?)\s*inch", text, re.I):
        dims["diameter_cm"] = round(float(m.group(1)) * 2.54, 1)
    if m := re.search(r"(\d+(?:\.\d+)?)\s*(?:g\b|grams?)", text, re.I):
        dims["weight_g"] = float(m.group(1))
    elif m := re.search(r"(\d+(?:\.\d+)?)\s*oz", text, re.I):
        dims["weight_g"] = round(float(m.group(1)) * 28.35, 1)
    age = {"min_months": None, "max_months": None, "raw": None}
    # Ranges first ("0-12 months", "0–12 months", "3 to 12 months"), so "12 months" is never read as a minimum.
    ranges = [(int(a), int(b), m.group(0)) for m in re.finditer(
        r"(\d{1,2})\s*(?:-|–|—|to)\s*(\d{1,2})\s*months?", text, re.I) for a, b in [m.groups()]]
    mins: list[tuple[int, str]] = []
    for m in re.finditer(r"(?:(?:from|ages?)\s+(\d{1,2})\s*months?)|(?:(\d{1,2})\s*(?:\+|plus)\s*months?)|"
                         r"(?:(\d{1,2})\s*months?\s*(?:\+|and up|or older))", text, re.I):
        v = next(g for g in m.groups() if g)
        mins.append((int(v), m.group(0).strip()))
    if ranges or mins:
        from app.layers.layer1_linter import age_minimums
        chain_mins = age_minimums(text)
        lo = min(chain_mins) if chain_mins else min([r[0] for r in ranges] + [x[0] for x in mins])
        hi = max([r[1] for r in ranges], default=None)
        raw = " | ".join([r[2] for r in ranges] + [x[1] for x in mins])
        # several different minimums in one listing is a compliance problem worth surfacing
        conflict = len(chain_mins) > 1
        age = {"min_months": lo, "max_months": hi, "raw": raw[:200], "conflicting_age_statements": conflict}
    if age["min_months"] is None and raw_attrs and raw_attrs.get("manufacturer_min_age_months") is not None:
        age["min_months"] = int(raw_attrs["manufacturer_min_age_months"])
    claims = []
    for sent in re.split(r"(?<=[.!:;])\s+|\n", text):
        s = sent.strip()
        if not s or len(s) > 220:
            continue
        if MEDICAL.search(s) or re.search(r"\b(develop|engage|massage|grip|hold|coordination)\w*", s, re.I):
            claims.append({"claim": s, "is_medical": bool(MEDICAL.search(s))})
    acoustic = {"sound": next((f"{w} sound" for w in SOUNDS if w in low), None),
                "textures": [t for t in TEXTURES if t in low],
                "colors": [c for c in COLORS if re.search(rf"\b{c}\b", low)]}
    if raw_attrs and raw_attrs.get("color"):
        c = str(raw_attrs["color"]).lower()
        if c not in acoustic["colors"]:
            acoustic["colors"].append(c)
    return {"materials": mats, "dimensions_weight": dims, "age_guidance": age, "safety_certs": certs,
            "functional_claims": claims[:12], "acoustic_sensory": acoustic}


def _merge(llm: dict, rules: dict) -> dict:
    out = dict(llm)
    have = {m["name"].lower() for m in out.get("materials", [])}
    out["materials"] = out.get("materials", []) + [m for m in rules["materials"] if m["name"].lower() not in have]
    have = {c["standard"].lower() for c in out.get("safety_certs", [])}
    out["safety_certs"] = out.get("safety_certs", []) + [c for c in rules["safety_certs"] if c["standard"].lower() not in have]
    rule_age = rules["age_guidance"]
    llm_age = out.get("age_guidance") or {}
    if llm_age.get("min_months") is None and rule_age["min_months"] is not None:
        out["age_guidance"] = rule_age
    elif rule_age.get("conflicting_age_statements"):
        out["age_guidance"] = {**llm_age, "conflicting_age_statements": True, "all_age_statements": rule_age["raw"]}
    return out


def facts_from_raw(raw: dict | None, marketplace_id: str) -> dict:
    """Catalog facts from the Listings/Catalog attributes kept on the snapshot (same parser as the free tier)."""
    from app.layers.catalog import parse_catalog_item
    attrs = {k: v for k, v in (raw or {}).items() if isinstance(v, list)}
    return parse_catalog_item({"attributes": attrs}, marketplace_id)["facts"] if attrs else {}


async def run_layer1c(ctx: RunContext) -> None:
    from app.analysis import catalog_crosschecks, extract_entities
    facts = facts_from_raw(ctx.pdp.get("raw_attributes"), ctx.settings.MARKETPLACE_ID)
    ents = await extract_entities(ctx.llm, ctx.settings, ctx.pdp, facts or None)
    checks = catalog_crosschecks(ctx.pdp, facts or None, ents)
    async with ctx.engine.begin() as conn:
        await insert(conn, "extracted_entities", {
            "run_id": ctx.run_id, "snapshot_id": ctx.snapshot_id, "asin_id": ctx.asin_id,
            "materials": ents.get("materials", []), "dimensions_weight": ents.get("dimensions_weight", {}),
            "age_guidance": ents.get("age_guidance", {}), "safety_certs": ents.get("safety_certs", []),
            "functional_claims": ents.get("functional_claims", []), "acoustic_sensory": ents.get("acoustic_sensory", {}),
            "excluded_materials": ents.get("excluded_materials", []), "catalog_conflicts": checks})
    ctx.entities, ctx.facts, ctx.crosschecks = ents, facts, checks
    ctx.bump("extracted_entities", 1)
