"""Early checks on a drafted listing edit, before Amazon's VALIDATION_PREVIEW.

They answer "would Amazon reject or ignore this?" from three sources, so nothing is guessed:

  schema    Amazon's own product type schema (app/schema_cache.py): attributes that don't exist for the
            product type, lengths, byte limits, counts, required parts, fixed value lists, conditional rules
  rejected  phrases Amazon has already rejected on this account, e.g. "Baby Shower Gift" (code 100473)
  policy    our own listing linter (layer1_linter), only for problems the draft newly introduces

Severity copies what Amazon does: "error" means Amazon rejects the attribute, "warning" means it accepts the
edit but ignores the value, or that the finding is ours. These checks advise and never block: Amazon's
preview stays the gate, and compare_with_amazon() records where the two disagree.

Pure functions: the caller loads the schema, the live attributes and the phrases.
"""
from __future__ import annotations

import re
from collections import Counter
from dataclasses import asdict, dataclass

from jsonschema import Draft201909Validator
from jsonschema.exceptions import ValidationError
from jsonschema.validators import extend

from app.attribute_gaps import _enum
from app.layers.layer1_linter import HIGHLIGHTS_MAX_CHARS, TITLE_MAX_CHARS, lint_pdp
from app.listing_push import FIELDS, _norm

TITLE_ATTR, HIGHLIGHTS_ATTR = "item_name", "title_differentiation"
FIELD_BY_ATTR = {attr: name for name, (attr, _) in FIELDS.items()}
PROHIBITED_CODE = "100473"
PROHIBITED_RE = re.compile(r"prohibited phrases?\s*\[([^\]]+)\]", re.I)


@dataclass
class Finding:
    severity: str  # error | warning
    code: str
    attribute: str | None  # Amazon's name
    field: str | None  # our name, where it differs
    message: str
    source: str  # schema | rejected | policy
    evidence: str | None = None


def _finding(severity: str, code: str, attr: str | None, message: str, source: str,
             evidence: str | None = None) -> Finding:
    return Finding(severity, code, attr, FIELD_BY_ATTR.get(attr or "", attr), message, source, evidence)


# --- Amazon's custom schema keywords (meta-schema v1), which plain JSON Schema validators skip --------------
def _max_utf8(validator, limit, instance, schema):
    if isinstance(instance, str) and len(instance.encode()) > limit:
        yield ValidationError(f"is {len(instance.encode())} bytes; the limit is {limit}")


def _min_utf8(validator, limit, instance, schema):
    if isinstance(instance, str) and len(instance.encode()) < limit:
        yield ValidationError(f"is {len(instance.encode())} bytes; the minimum is {limit}")


def _max_unique(validator, limit, instance, schema):
    """At most `limit` values for each combination of the selectors (marketplace, language)."""
    if not isinstance(instance, list):
        return
    selectors = schema.get("selectors") or []
    groups = Counter(tuple(str(v.get(k)) for k in selectors) for v in instance if isinstance(v, dict))
    if groups and max(groups.values()) > limit:
        yield ValidationError(f"has {max(groups.values())} values; the limit is {limit}")


AmazonValidator = extend(Draft201909Validator, {
    "maxUtf8ByteLength": _max_utf8, "minUtf8ByteLength": _min_utf8, "maxUniqueItems": _max_unique})


def _describe(e: ValidationError) -> str:
    where = ".".join(str(p) for p in list(e.absolute_path)[1:] if not isinstance(p, int) and p != "value")
    prefix = f"{where} " if where else ""
    v, limit = e.instance, e.validator_value
    if e.validator == "maxLength":
        return f"{prefix}is {len(v)} characters; the limit is {limit}"
    if e.validator == "minLength":
        return f"{prefix}is {len(v)} characters; the minimum is {limit}"
    if e.validator == "enum":
        return f"{prefix}{v!r} is not one of Amazon's allowed values: {', '.join(map(str, limit[:15]))}"
    if e.validator == "required":
        return f"{prefix}{e.message}"
    return f"{prefix}{e.message}"[:300]


def _errors(schema: dict, listing: dict) -> list[ValidationError]:
    # Attributes the product type doesn't have are reported separately, as Amazon does (a warning).
    return [e for e in AmazonValidator(schema).iter_errors(listing)
            if not (e.validator == "additionalProperties" and not e.absolute_path)]


def _key(e: ValidationError) -> tuple:
    return tuple(e.absolute_path), tuple(e.absolute_schema_path), e.message


def patched_attributes(patches: list[dict]) -> dict[str, list]:
    return {p["path"].rsplit("/", 1)[-1]: p["value"] for p in patches}


def schema_findings(schema: dict, changed: dict[str, list], live_attrs: dict | None) -> list[Finding]:
    """changed: the drafted attributes in Amazon's shape. live_attrs: everything on the listing now, or None
    when it isn't known, in which case only the drafted attributes are checked and not the conditional rules."""
    props = schema.get("properties") or {}
    out = [_finding("warning", "NOT_APPLICABLE", a, f"'{a}' is not an attribute of this product type, so Amazon "
                    "ignores it; leave it out", "schema") for a in changed if a not in props]
    known = {a: v for a, v in changed.items() if a in props}

    if live_attrs is None:
        only = {"$defs": schema.get("$defs") or {}, "properties": {a: props[a] for a in known}}
        errors, before = _errors(only, known), set()
    else:
        errors = _errors(schema, {**live_attrs, **known})
        before = {_key(e) for e in _errors(schema, live_attrs)}
    seen = set()
    for e in errors:
        attr = str(e.absolute_path[0]) if e.absolute_path else None
        if attr not in known and _key(e) in before:
            continue  # already a problem on the live listing, and this draft doesn't touch it
        message = _describe(e)
        if (attr, message) not in seen:
            seen.add((attr, message))
            out.append(_finding("error", f"SCHEMA_{str(e.validator).upper()}", attr, message, "schema"))

    for a, values in known.items():
        if a in FIELD_BY_ATTR:
            continue  # free text by design
        enum = _enum(props, a) or []
        other = [v["value"] for v in values if isinstance(v, dict) and isinstance(v.get("value"), str)
                 and v["value"] not in enum]
        if enum and other:
            out.append(_finding("warning", "NON_STANDARD_VALUE", a, "Amazon accepts this but it isn't one of its "
                                "standard values, so search filters may not match it", "schema", ", ".join(other)))
    return out


# --- phrases Amazon has already rejected ----------------------------------------------------------------------
def rejected_phrases(issues: list[dict] | None) -> list[dict]:
    """The phrases named in Amazon's issues, one row per attribute and phrase."""
    out = []
    for i in issues or []:
        m = PROHIBITED_RE.search(i.get("message") or "")
        if str(i.get("code")) != PROHIBITED_CODE or not m:
            continue
        for attr in i.get("attributeNames") or []:
            out += [{"attribute": attr, "phrase": p.strip().lower(), "code": PROHIBITED_CODE,
                     "message": i["message"]} for p in m.group(1).split(",") if p.strip()]
    return out


def phrase_findings(changed: dict[str, list], phrases: list[dict]) -> list[Finding]:
    """A phrase counts only on the attribute Amazon rejected it on: the same words can be fine elsewhere."""
    out = []
    for p in phrases:
        words = r"\s+".join(re.escape(w) for w in _norm(p["phrase"]).split())
        texts = [_norm(str(v.get("value") or "")) for v in changed.get(p["attribute"]) or [] if isinstance(v, dict)]
        m = next((m for t in texts if (m := re.search(rf"(?<!\w){words}(?!\w)", t, re.I))), None)
        if m:
            out.append(_finding("error", "REJECTED_PHRASE", p["attribute"], f"Amazon has rejected \"{m.group(0)}\" in "
                                f"this field before (code {p['code']}); remove it", "rejected", m.group(0)))
    return out


# --- rules across fields, and our own policy linter -----------------------------------------------------------
def _after(proposed: dict, current: dict) -> dict:
    return {**current, **proposed}


def cross_field_findings(proposed: dict, current: dict) -> list[Finding]:
    """Amazon's error 100476: Item Highlights are suppressed while the title is over 75 characters."""
    after = _after(proposed, current)
    title = after.get("title") or ""
    if len(title) > TITLE_MAX_CHARS and after.get("item_highlights") and {"title", "item_highlights"} & set(proposed):
        return [_finding("error", "HIGHLIGHTS_NEED_SHORT_TITLE", HIGHLIGHTS_ATTR, f"the title is {len(title)} "
                         f"characters; Amazon suppresses Item Highlights while it is over {TITLE_MAX_CHARS} "
                         "(code 100476)", "schema")]
    if len(after.get("item_highlights") or "") > HIGHLIGHTS_MAX_CHARS and "item_highlights" in proposed:
        return [_finding("error", "HIGHLIGHTS_LENGTH", HIGHLIGHTS_ATTR, f"is {len(after['item_highlights'])} "
                         f"characters; the limit is {HIGHLIGHTS_MAX_CHARS}", "schema")]
    return []


def policy_findings(proposed: dict, current: dict) -> list[Finding]:
    """Linter rules the live listing passes and the draft would fail."""
    if not proposed:
        return []
    failing = {r.rule_code for r in lint_pdp(current) if not r.passed}
    return [Finding("warning", r.rule_code, None, r.field_name, r.message, "policy", r.evidence)
            for r in lint_pdp(_after(proposed, current)) if not r.passed and r.rule_code not in failing]


def check_draft(*, proposed: dict, current: dict, patches: list[dict], live_attrs: dict | None,
                schema: dict | None, phrases: list[dict], policy: bool = True) -> list[dict]:
    """All early checks for one draft, errors first. proposed/current use our field names; patches are what
    would be sent to Amazon. schema=None skips the schema checks (the caller says so in its answer)."""
    changed = patched_attributes(patches)
    out = phrase_findings(changed, phrases) + cross_field_findings(proposed, current)
    if schema:
        covered = {(f.attribute, f.message) for f in out}
        out += [f for f in schema_findings(schema, changed, live_attrs) if (f.attribute, f.message) not in covered]
    if policy:
        out += policy_findings(proposed, current)
    return [asdict(f) for f in sorted(out, key=lambda f: f.severity != "error")]


def compare_with_amazon(findings: list[dict], issues: list[dict] | None) -> dict:
    """Where the early checks and Amazon's preview disagree, per attribute. Our policy warnings and the
    standard-value hints are left out: Amazon never reports those."""
    ours = {f["attribute"] for f in findings if f["severity"] == "error" or f["code"] == "NOT_APPLICABLE"}
    amazon: dict[str | None, str] = {}
    for i in issues or []:
        for a in i.get("attributeNames") or [None]:
            amazon[a] = str(i.get("code"))
    return {"missed": [{"attribute": a, "code": c} for a, c in amazon.items() if a not in ours],
            "not_reported_by_amazon": sorted(str(a) for a in ours - set(amazon))}
