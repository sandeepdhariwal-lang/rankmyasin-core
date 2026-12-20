"""Owner-scale fit: would this shopper choose this product? E (exact), S (substitute or broad), N (not relevant).

ESCI (Layer 3A) follows Amazon's definition and stays unchanged. This layer adds the checks a brand owner makes
on top of it, and every rule reads only the query's intent facets and the listing, never a list of queries:

  1. a different product (the head noun of what the shopper wants is not this product's kind) -> N
  2. a complement (an accessory used with the product) -> N
  3. another brand named in the query -> N; our own brand -> E
  4. another material -> N
  5. a claim the listing contradicts ("no freezing needed" vs "freezer", origin IN vs "made in usa") -> N
  6. a claim neither the listing nor the fact sheet supports ("organic", "no drop") -> S
  7. another wood (maple vs beech), or a baby-mouth object in our material (wooden pacifier) -> S
  7b. a rattle search (our second function), or a plain toy search with no material, age or claim
      ("teething toys", "baby chew toys") -> S
  8. a broad or gift search (toys, gifts, essentials) -> S
  9. otherwise the ESCI label (E, S; I -> N)
"""
from __future__ import annotations

import re

from app.layers.layer3_semantics import (MATERIAL_QUALIFIERS, WOOD_SPECIES, WOOD_WORDS, _conflicts,
                                         material_roots, negated_in_text)

# Head nouns that name a broad shelf rather than a product.
BROAD_HEADS = {"toy", "toys", "gift", "gifts", "essentials", "stuffers", "stuffer", "needs", "stuff", "baby",
               "items", "products", "must", "haves"}
CORE_HEADS = {"teether", "teethers", "teething", "rattle", "rattles", "chew", "chews", "chewer", "ring", "rings"}
# Things a baby puts in its mouth. In our material they are a substitute (owner rule, 19 Dec 2026).
MOUTH_OBJECTS = {"pacifier", "pacifiers", "paci", "spoon", "spoons", "soother", "soothers", "dummy", "binky"}
# Quality words that need no proof on their own; "organic" is a certification, so it is a claim.
GENERIC_QUALITY = (MATERIAL_QUALIFIERS - {"organic"}) | {"safe", "made", "in", "proof", "friendly", "for", "the",
                                                         "a", "and", "with", "baby", "babies"}
# Flower is a teether first and a rattle second, so a rattle search is a substitute (owner, 20 Dec 2026).
SECOND_FUNCTION_HEADS = {"rattle", "rattles"}
# "teething toys", "baby chew toys": a plain toy shelf with no material, age or claim is a substitute.
PLAIN_TOY_WORDS = {"teething", "chew", "baby", "toy", "toys"}
AGE_RE = re.compile(r"\d|month|newborn|infant|toddler")
ORIGIN_WORDS = {"usa": "US", "us": "US", "america": "US", "american": "US", "india": "IN", "china": "CN",
                "germany": "DE", "uk": "GB", "europe": "EU"}


def _words(product_type: str | None) -> list[str]:
    return re.findall(r"[a-z]+", (product_type or "").lower())


def _norm_brand(s: str | None) -> str:
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def _claim_root(claim: str) -> str | None:
    words = [w for w in re.findall(r"[a-z]+", claim.lower()) if w not in GENERIC_QUALITY and w != "no"]
    return words[0][:5] if words else None


def _is_wood(material: str) -> bool:
    roots = material_roots(material)
    return bool(roots) and all(r in WOOD_WORDS or r in WOOD_SPECIES for r in roots)


def intent_fit(intent: dict, esci: str, ents: dict, pdp_low: str, own_brand: str | None = None,
               country_of_origin: str | None = None, facts_low: str = "") -> tuple[str, str]:
    """Returns (fit, reason). facts_low: the seller's confirmed fact sheet, lower-cased, so a claim the
    product truly has (e.g. lead free) counts even before the listing says it."""
    words = _words(intent.get("product_type"))
    head = words[-1] if words else None
    has_core = bool(set(words) & CORE_HEADS)
    if intent.get("complement_of"):
        return "N", f"accessory used with a {intent['complement_of']}"
    material_conflict = any(c.startswith("material:") for c in _conflicts(intent, ents, pdp_low))
    # "teething necklace", "teething tablets": the head noun is another product, whatever comes before it.
    if head and head not in CORE_HEADS and head not in BROAD_HEADS:
        if head in MOUTH_OBJECTS and not material_conflict and _is_wood(intent.get("material") or ""):
            return "S", f"mouth object in our material: {intent.get('product_type')}"
        return "N", f"different product: {intent.get('product_type')}"
    brand = _norm_brand(intent.get("brand"))
    if brand:
        if own_brand and (brand in _norm_brand(own_brand) or _norm_brand(own_brand) in brand):
            return "E", "own brand"
        return "N", f"another brand: {intent.get('brand')}"
    if material_conflict:
        if _is_wood(intent.get("material") or "") and re.search(r"\bwood", pdp_low):
            return "S", f"another wood: {intent.get('material')}"
        return "N", "another material"
    unsupported = None
    for claim in intent.get("claims") or []:
        cw = set(re.findall(r"[a-z]+", claim.lower()))
        wanted = {ORIGIN_WORDS[w] for w in cw if w in ORIGIN_WORDS}
        if wanted and country_of_origin and country_of_origin.upper() not in wanted:
            return "N", f"claim '{claim}' contradicts country of origin {country_of_origin}"
        if wanted:
            continue
        if cw & {"free", "non", "without"} or claim.lower().startswith("no "):
            # "lead free", "no paint": supported when the listing or fact sheet names it; never contradicted by it.
            root = _claim_root(claim)
            if root and root not in pdp_low and root not in facts_low:
                unsupported = claim
            continue
        root = _claim_root(claim)
        if not root:
            continue
        if negated_in_text(root, pdp_low):
            return "N", f"claim '{claim}' contradicts the listing"
        if root not in pdp_low and root not in facts_low:
            unsupported = claim
    if unsupported:
        return "S", f"claim '{unsupported}' is not on the listing or fact sheet"
    if head in SECOND_FUNCTION_HEADS and not set(words) & {"teether", "teethers", "teething"}:
        return "S", "rattle is this product's second function"
    if (head in {"toy", "toys"} and set(words) <= PLAIN_TOY_WORDS and not intent.get("material")
            and not intent.get("claims") and not intent.get("attributes")
            and not AGE_RE.search(f"{intent.get('query') or ''} {intent.get('audience') or ''}".lower())):
        return "S", "plain toy search with no material, age or claim"
    if (head in BROAD_HEADS and not has_core) or intent.get("is_gift"):
        return "S", "broad or gift search"
    return {"E": "E", "S": "S", "C": "N", "I": "N"}[esci], f"ESCI {esci}"
