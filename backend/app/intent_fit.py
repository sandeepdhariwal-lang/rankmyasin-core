"""Owner-scale fit: would this shopper choose this product? E (exact), S (substitute or broad), N (not relevant).

ESCI (Layer 3A) follows Amazon's definition and stays unchanged. This layer adds the checks a brand owner makes
on top of it, and every rule reads only the query's intent facets and the listing, never a list of queries:

  1. a different product (the head noun of what the shopper wants is not this product's kind) -> N
  2. a complement (an accessory used with the product) -> N
  3. another brand named in the query -> N; our own brand -> E
  4. another material -> N
  5. a claim the listing contradicts ("no freezing needed" vs "freezer", origin IN vs "made in usa") -> N
  6. a broad or gift search (toys, gifts, essentials) -> S
  7. otherwise the ESCI label (E, S; I -> N)
"""
from __future__ import annotations

import re

from app.layers.layer3_semantics import MATERIAL_QUALIFIERS, _conflicts, negated_in_text

# Head nouns that name a broad shelf rather than a product.
BROAD_HEADS = {"toy", "toys", "gift", "gifts", "essentials", "stuffers", "stuffer", "needs", "stuff", "baby",
               "items", "products", "must", "haves"}
CORE_HEADS = {"teether", "teethers", "teething", "rattle", "rattles", "chew", "chews", "chewer", "ring", "rings"}
ORIGIN_WORDS = {"usa": "US", "us": "US", "america": "US", "american": "US", "india": "IN", "china": "CN",
                "germany": "DE", "uk": "GB", "europe": "EU"}


def _words(product_type: str | None) -> list[str]:
    return re.findall(r"[a-z]+", (product_type or "").lower())


def _norm_brand(s: str | None) -> str:
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def _claim_root(claim: str) -> str | None:
    words = [w for w in re.findall(r"[a-z]+", claim.lower())
             if w not in MATERIAL_QUALIFIERS and w not in {"safe", "made", "in", "proof", "friendly", "for"}]
    return words[0][:5] if words else None


def intent_fit(intent: dict, esci: str, ents: dict, pdp_low: str, own_brand: str | None = None,
               country_of_origin: str | None = None) -> tuple[str, str]:
    """Returns (fit, reason)."""
    words = _words(intent.get("product_type"))
    head = words[-1] if words else None
    has_core = bool(set(words) & CORE_HEADS)
    if intent.get("complement_of"):
        return "N", f"accessory used with a {intent['complement_of']}"
    # "teething necklace", "teething tablets": the head noun is another product, whatever comes before it.
    if head and head not in CORE_HEADS and head not in BROAD_HEADS:
        return "N", f"different product: {intent.get('product_type')}"
    brand = _norm_brand(intent.get("brand"))
    if brand:
        if own_brand and (brand in _norm_brand(own_brand) or _norm_brand(own_brand) in brand):
            return "E", "own brand"
        return "N", f"another brand: {intent.get('brand')}"
    if any(c.startswith("material:") for c in _conflicts(intent, ents, pdp_low)):
        return "N", "another material"
    for claim in intent.get("claims") or []:
        cw = set(re.findall(r"[a-z]+", claim.lower()))
        wanted = {ORIGIN_WORDS[w] for w in cw if w in ORIGIN_WORDS}
        if wanted and country_of_origin and country_of_origin.upper() not in wanted:
            return "N", f"claim '{claim}' contradicts country of origin {country_of_origin}"
        if wanted or cw & {"free", "non", "no", "without"}:
            continue  # origin handled above; "lead free" style claims are never contradicted by "lead free"
        root = _claim_root(claim)
        if root and negated_in_text(root, pdp_low):
            return "N", f"claim '{claim}' contradicts the listing"
    if (head in BROAD_HEADS and not has_core) or intent.get("is_gift"):
        return "S", "broad or gift search"
    return {"E": "E", "S": "S", "C": "N", "I": "N"}[esci], f"ESCI {esci}"
