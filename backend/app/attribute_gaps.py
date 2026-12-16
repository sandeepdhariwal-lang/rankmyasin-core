"""Intent-to-attribute gap check.

Buyer intents come from real search queries (Search Query Performance), not guesses. Each intent
is mapped to the structured attributes Amazon defines for the listing's product type (Product Type
Definitions schema). For every intent we check:

  fit         does the product actually match the intent (material, age)? A mismatch means: don't
              chase it, the listing should not claim it.
  filled      is each mapped attribute filled on the listing?
  standard    are the values Amazon's own enumerated values? Free text in an enumerated field may
              not count for Amazon's search filters.
  in_text     does the title/bullets say it in words the buyer used?

Gaps are ranked by the weekly search volume of the queries that carry the intent.
Deterministic and offline: no LLM, no Amazon calls. Inputs are JSON already pulled via SP-API.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

# --- intent lexicon -------------------------------------------------------------------------------
# (intent, query pattern, attributes that answer it, words a listing would use)
INTENTS: list[tuple[str, str, list[str], list[str]]] = [
    ("wood material", r"\bwood(en)?\b|\bwoid\b|\bbeech\b|\bolive\b|\bwalnut\b|\bmaple\b",
     ["material", "material_composition"], ["wood", "beech", "walnut"]),
    ("natural / organic", r"\bnatur?al\b|\bnatrual\b|\borganic\b|\beco\b|\buntreated\b",
     ["material_type_free", "material_composition", "special_feature"], ["natural", "unfinished", "untreated"]),
    ("non-toxic / safe", r"\bnon ?toxic\b|\bnontoxic\b|\bsafe\b|\bbpa\b|\bchemical",
     ["material_type_free", "compliance_media", "cpsia_cautionary_statement"], ["non-toxic", "tested", "astm", "cpsia"]),
    ("plastic free", r"\bplastic[- ]free\b|\bno plastic\b",
     ["material_type_free"], ["plastic-free", "no plastic", "plastic free"]),
    ("teething relief", r"\bteeth|\bteether|\bteething|\bsoother\b|\bchew",
     ["item_type_keyword", "special_feature"], ["teether", "teething", "chew"]),
    ("rattle / sound", r"\brattle\b",
     ["special_feature"], ["rattle"]),
    ("grasping / motor skills", r"\bgrasp|\bgrip\b",
     ["special_feature"], ["grasp", "hold"]),
    ("Montessori / Waldorf", r"\bmontessori\b|\bwaldorf\b",
     ["special_feature", "subject_keyword"], ["montessori", "waldorf"]),
    ("gift / occasion", r"\bgift|\bstocking stuffer|\bshower\b|\bbirthday\b",
     ["special_feature"], ["gift"]),
    ("baby / infant audience", r"\binfant|\bbaby\b|\bbabies\b",
     ["target_audience_keyword", "manufacturer_minimum_age", "age_range_description"], ["baby", "babies", "infant"]),
    ("brand", r"\bhippo",
     ["brand"], ["hippo"]),
]
# materials a query can ask for that the product may not be
OTHER_MATERIALS = {"rubber": r"\brubber\b", "leather": r"\bleather\b", "silicone": r"\bsilicone\b",
                   "bamboo": r"\bbamboo\b", "crochet": r"\bcrochet\b"}
AGE_RE = re.compile(r"(\d+)\s*(?:-|to)\s*(\d+)\s*(?:m\b|mo|month)|(\d+)\s*(?:m\b|mo|month)")


@dataclass
class Query:
    text: str
    volume: int
    impressions: int = 0
    purchases: int = 0


@dataclass
class IntentRow:
    intent: str
    volume: int = 0
    queries: list[str] = field(default_factory=list)
    fit: str = "fits"
    attributes: dict = field(default_factory=dict)      # name -> {"filled", "values", "nonstandard"}
    in_text: bool = False
    issues: list[str] = field(default_factory=list)
    action: str = ""


def _values(attr_list) -> list:
    out = []
    for v in attr_list or []:
        if isinstance(v, dict):
            out.append(v.get("value", v.get("decimal_value", v)))
    return out


def _enum(schema_props: dict, name: str) -> list[str] | None:
    """Amazon's enumerated values for an attribute's value, if it has any."""
    p = ((schema_props.get(name) or {}).get("items") or {}).get("properties", {}).get("value") or {}
    if p.get("enum"):
        return list(p["enum"])
    for alt in p.get("anyOf") or []:
        if alt.get("enum"):
            return list(alt["enum"])
    return None


def query_age(q: str) -> tuple[float, float] | None:
    if re.search(r"\bnewborn", q):
        return (0, 3)
    m = AGE_RE.search(q)
    if not m:
        return None
    if m.group(1):
        return (float(m.group(1)), float(m.group(2)))
    n = float(m.group(3))
    return (n, n)


def attribute_report(schema_props: dict, attrs: dict, names: list[str]) -> dict:
    out = {}
    for n in names:
        if n not in schema_props and n not in attrs:
            continue
        vals = _values(attrs.get(n))
        enum = _enum(schema_props, n)
        nonstd = [v for v in vals if enum and isinstance(v, str) and v not in enum]
        out[n] = {"filled": bool(vals), "values": vals, "nonstandard": nonstd}
    return out


def analyse(queries: list[Query], schema_props: dict, attrs: dict, text: str) -> dict:
    text_l = (text or "").lower()
    mats = " ".join(str(v).lower() for v in _values(attrs.get("material")))
    pmin = (_values(attrs.get("manufacturer_minimum_age")) or [None])[0]
    pmax = (_values(attrs.get("manufacturer_maximum_age")) or [None])[0]
    rows: dict[str, IntentRow] = {}
    mismatch: dict[str, IntentRow] = {}
    age_rows: dict[str, IntentRow] = {}

    for q in queries:
        t = q.text.lower()
        for name, pat, attr_names, words in INTENTS:
            if re.search(pat, t):
                r = rows.setdefault(name, IntentRow(name, attributes=attribute_report(schema_props, attrs, attr_names),
                                                    in_text=any(w in text_l for w in words)))
                r.volume += q.volume
                r.queries.append(q.text)
        for mat, pat in OTHER_MATERIALS.items():
            if re.search(pat, t) and mat not in mats:
                r = mismatch.setdefault(mat, IntentRow(f"{mat} material", fit="not your product"))
                r.volume += q.volume
                r.queries.append(q.text)
        age = query_age(t)
        if age and pmin is not None:
            lo, hi = age
            label = f"age {int(lo)}-{int(hi)} months" if lo != hi else f"age {int(lo)} months"
            if re.search(r"\bnewborn", t):
                label = "newborn (0-3 months)"
            if hi < float(pmin) or (pmax is not None and lo > float(pmax)):
                fit = "not your product"
            elif lo < float(pmin):
                fit = "partly: starts before your minimum age"
            else:
                fit = "fits"
            r = age_rows.setdefault(label, IntentRow(label, fit=fit, attributes=attribute_report(
                schema_props, attrs, ["manufacturer_minimum_age", "manufacturer_maximum_age", "age_range_description"]),
                in_text=bool(re.search(r"\d+\s*(?:-|–|to)\s*\d+\s*months|from \d+ months", text_l))))
            r.volume += q.volume
            r.queries.append(q.text)

    nb = age_rows.get("newborn (0-3 months)")
    if nb and pmin and float(pmin) > 0:
        nb.issues.append(f"below your {int(float(pmin))}-month minimum age: don't claim newborn; "
                         "win these buyers with gift wording instead")

    for r in list(rows.values()) + list(age_rows.values()):
        if r.fit == "not your product":
            r.action = "skip: the listing should not claim this"
            continue
        for n, a in r.attributes.items():
            if not a["filled"]:
                r.issues.append(f"{n} is empty")
            if a["nonstandard"]:
                r.issues.append(f"{n} has non-standard values {a['nonstandard']} (filters may not match)")
        if not r.in_text and r.attributes:
            r.issues.append("the title and bullets don't use the buyer's words")
        r.action = "fix" if r.issues else "ok"
    for r in mismatch.values():
        r.action = "skip: the listing should not claim this"

    ranked = sorted(list(rows.values()) + list(age_rows.values()) + list(mismatch.values()),
                    key=lambda r: (r.action != "fix", -r.volume))
    return {"intents": ranked, "total_volume": sum(q.volume for q in queries),
            "hygiene": hygiene(schema_props, attrs)}


def hygiene(schema_props: dict, attrs: dict) -> list[dict]:
    """Every filled attribute whose values aren't Amazon's enumerated values."""
    out = []
    for n in attrs:
        enum = _enum(schema_props, n)
        if not enum:
            continue
        bad = [v for v in _values(attrs[n]) if isinstance(v, str) and v not in enum]
        if bad:
            out.append({"attribute": n, "nonstandard": bad, "allowed_examples": enum[:25]})
    return out
