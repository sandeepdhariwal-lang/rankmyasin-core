"""Amazon's product type schemas, cached per product type and marketplace and compared weekly.

A schema is about 680 KB and Amazon changes it without notice, so it is stored once and a new row is added
only when it changes, with the differences and the listings they affect. Read-only on Amazon.

If the cache can't be read (for example before its migration is applied), callers still get Amazon's current
schema. If Amazon can't be reached, they get the stored one, marked stale.
"""
from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from app.db import fetch_all, fetch_one, insert
from app.draft_checks import check_draft, compare_with_amazon, rejected_phrases
from app.listing_push import product_type_definition

log = logging.getLogger(__name__)
MAX_AGE = timedelta(days=8)  # the weekly refresh plus a day
LIMIT_KEYS = ("maxLength", "minLength", "maxUtf8ByteLength", "minUtf8ByteLength", "maxUniqueItems", "minimum",
              "maximum", "type")
CHANGE_KINDS = ("removed", "added", "newly_required", "no_longer_required", "values_removed", "values_added",
                "limits_changed", "conditions_changed")


def schema_hash(schema: dict) -> str:
    return hashlib.sha256(json.dumps(schema, sort_keys=True).encode()).hexdigest()


# --- comparing two versions (pure) ----------------------------------------------------------------------------
def _facts(node: Any, path: str = "") -> dict[str, dict]:
    """path -> limits, fixed values and required parts, for every level of one attribute's schema."""
    if not isinstance(node, dict):
        return {}
    enum = node.get("enum") or next((x["enum"] for x in node.get("anyOf") or [] if x.get("enum")), None)
    out = {path: {"limits": {k: node[k] for k in LIMIT_KEYS if k in node},
                  "enum": set(map(str, enum or [])), "required": set(node.get("required") or [])}}
    for k, v in (node.get("properties") or {}).items():
        out |= _facts(v, f"{path}.{k}" if path else k)
    if isinstance(node.get("items"), dict):
        out |= _facts(node["items"], path + "[]")
    return out


def diff_schemas(old: dict, new: dict) -> dict:
    """What changed between two versions, limited to what can affect a listing. Empty when nothing did
    (wording, examples and titles are ignored)."""
    a, b = old.get("properties") or {}, new.get("properties") or {}
    ra, rb = set(old.get("required") or []), set(new.get("required") or [])
    out: dict[str, Any] = {"added": sorted(set(b) - set(a)), "removed": sorted(set(a) - set(b)),
                           "newly_required": sorted(rb - ra), "no_longer_required": sorted(ra - rb),
                           "values_added": {}, "values_removed": {}, "limits_changed": {}}
    for attr in sorted(set(a) & set(b)):
        fa, fb = _facts(a[attr]), _facts(b[attr])
        for p in sorted(set(fa) & set(fb)):
            x, y = fa[p], fb[p]
            where = f"{attr}.{p.replace('[]', '').strip('.')}".rstrip(".").removesuffix(".value")
            if y["enum"] - x["enum"]:
                out["values_added"][where] = sorted(y["enum"] - x["enum"])
            if x["enum"] - y["enum"]:
                out["values_removed"][where] = sorted(x["enum"] - y["enum"])
            moved = {k: [x["limits"].get(k), y["limits"].get(k)] for k in LIMIT_KEYS
                     if x["limits"].get(k) != y["limits"].get(k)}
            if x["required"] != y["required"]:
                moved["required_parts"] = [sorted(x["required"]), sorted(y["required"])]
            if moved:
                out["limits_changed"].setdefault(where, {}).update(moved)
    if json.dumps(old.get("allOf"), sort_keys=True) != json.dumps(new.get("allOf"), sort_keys=True):
        out["conditions_changed"] = True
    return {k: out[k] for k in CHANGE_KINDS if out.get(k)}


def affected(changes: dict, attrs: dict) -> list[str]:
    """What a schema change means for one live listing, in plain words. Empty when it isn't touched."""
    out = [f"'{a}' is filled, but Amazon removed it from this product type" for a in changes.get("removed", []) if attrs.get(a)]
    out += [f"'{a}' is now required and is empty" for a in changes.get("newly_required", []) if not attrs.get(a)]
    for where, values in (changes.get("values_removed") or {}).items():
        attr = where.split(".")[0]
        gone = {v["value"] for v in attrs.get(attr) or [] if isinstance(v, dict) and str(v.get("value")) in values}
        out += [f"'{attr}' uses {g!r}, which is no longer a standard value" for g in sorted(gone, key=str)]
    out += [f"the rules for '{w}' changed; check it before the next edit"
            for w in changes.get("limits_changed") or {} if attrs.get(w.split(".")[0])]
    return out


# --- cache ------------------------------------------------------------------------------------------------------
async def _current(conn, tenant_id, marketplace_id: str, product_type: str) -> dict | None:
    return await fetch_one(conn, """SELECT schema_id, schema_hash, schema, changes, last_checked_at
                                    FROM public.product_type_schemas
                                    WHERE tenant_id=:t AND marketplace_id=:m AND product_type=:p AND is_current""",
                           t=tenant_id, m=marketplace_id, p=product_type)


def _hits(changes: dict | None, listings: dict[str, dict] | None) -> list[dict]:
    return [{"asin": asin, "effects": e} for asin, attrs in (listings or {}).items()
            if changes and (e := affected(changes, attrs))]


async def refresh_schema(engine, tenant_id, pusher, product_type: str, listings: dict[str, dict] | None = None) -> dict:
    """Fetch Amazon's schema and store it if it changed. listings: ASIN -> live attributes, to say who is
    affected."""
    definition = await product_type_definition(pusher, product_type, "LISTING")
    schema = definition.get("schema")
    if not (schema or {}).get("properties"):
        raise LookupError(f"Amazon returned no schema for {product_type}")
    version = ((definition.get("meta") or {}).get("productTypeVersion") or {}).get("version")
    h = schema_hash(schema)
    async with engine.begin() as conn:
        # one refresh of a product type at a time, so two callers can't both store the same change
        await conn.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"),
                           {"k": f"schema:{tenant_id}:{pusher.marketplace_id}:{product_type}"})
        old = await _current(conn, tenant_id, pusher.marketplace_id, product_type)
        if old and old["schema_hash"] == h:
            await conn.execute(text("UPDATE public.product_type_schemas SET last_checked_at=now(), amazon_version=:v "
                                    "WHERE schema_id=:i"), {"i": old["schema_id"], "v": version})
            if listings is not None and old["changes"]:  # keep the last change's list to what is still true
                await conn.execute(text("UPDATE public.product_type_schemas SET affected=CAST(:a AS jsonb) "
                                        "WHERE schema_id=:i"),
                                   {"i": old["schema_id"], "a": json.dumps(_hits(old["changes"], listings))})
            return {"product_type": product_type, "status": "unchanged", "schema": schema}
        changes = diff_schemas(old["schema"], schema) if old else None
        hits = _hits(changes, listings)
        if old:
            await conn.execute(text("UPDATE public.product_type_schemas SET is_current=false WHERE schema_id=:i"),
                               {"i": old["schema_id"]})
        await insert(conn, "product_type_schemas", {
            "tenant_id": tenant_id, "marketplace_id": pusher.marketplace_id, "product_type": product_type,
            "amazon_version": version, "schema_hash": h, "schema": schema, "changes": changes, "affected": hits})
    return {"product_type": product_type, "status": "changed" if old else "first_copy", "schema": schema,
            "changes": changes, "affected": hits}


async def get_schema(engine, tenant_id, pusher, product_type: str) -> tuple[dict, str]:
    """(schema, where it came from: cache | amazon | stale_cache). Fetches when there is no recent copy."""
    row = None
    try:
        async with engine.begin() as conn:
            row = await _current(conn, tenant_id, pusher.marketplace_id, product_type)
        if row and datetime.now(timezone.utc) - row["last_checked_at"] < MAX_AGE:
            return row["schema"], "cache"
        return (await refresh_schema(engine, tenant_id, pusher, product_type))["schema"], "amazon"
    except SQLAlchemyError:
        log.exception("schema cache unavailable; reading %s from Amazon", product_type)
        definition = await product_type_definition(pusher, product_type, "LISTING")
        return definition.get("schema") or {}, "amazon"
    except Exception:
        if not row:
            raise
        log.exception("could not refresh the %s schema; using the stored copy", product_type)
        return row["schema"], "stale_cache"


async def cached_schema(engine, tenant_id, marketplace_id: str, product_type: str | None) -> dict | None:
    """The stored schema only, however old, and never a call to Amazon."""
    if not product_type:
        return None
    async with engine.begin() as conn:
        row = await _current(conn, tenant_id, marketplace_id, product_type)
    return row["schema"] if row else None


async def refresh_all(engine, tenant_id, pusher, asins: list[str]) -> dict:
    """The weekly check: every product type our own listings use. One failure doesn't stop the rest."""
    by_type: dict[str, dict[str, dict]] = {}
    failed = []
    for asin in asins:
        try:
            found = await pusher.find(asin)
            by_type.setdefault(found["product_type"], {})[asin] = found["attributes"]
        except Exception as e:
            log.exception("schema check: could not read the live listing %s", asin)
            failed.append({"asin": asin, "error": type(e).__name__})
    results = []
    for pt, listings in sorted((k, v) for k, v in by_type.items() if k):
        try:
            r = await refresh_schema(engine, tenant_id, pusher, pt, listings)
            results.append({k: v for k, v in r.items() if k != "schema"})
            if r["status"] == "changed":
                log.warning("Amazon changed the %s schema: %s; affected: %s", pt, r["changes"], r["affected"])
        except Exception as e:
            log.exception("schema check: could not refresh %s", pt)
            failed.append({"product_type": pt, "error": type(e).__name__})
    return {"product_types": results, "failed": failed}


async def schema_history(engine, tenant_id, limit: int = 50) -> list[dict]:
    """Stored versions, newest first, without the schemas themselves."""
    async with engine.begin() as conn:
        return await fetch_all(conn, """SELECT product_type, marketplace_id, amazon_version, is_current, first_seen_at,
                                          last_checked_at, changes, affected FROM public.product_type_schemas
                                        WHERE tenant_id=:t ORDER BY first_seen_at DESC LIMIT :n""", t=tenant_id, n=limit)


# --- rejected phrases ---------------------------------------------------------------------------------------------
async def load_phrases(engine, tenant_id, marketplace_id: str) -> list[dict]:
    async with engine.begin() as conn:
        return await fetch_all(conn, """SELECT attribute, phrase, code FROM public.amazon_rejected_phrases
                                        WHERE tenant_id=:t AND marketplace_id=:m""", t=tenant_id, m=marketplace_id)


async def remember_rejections(engine, tenant_id, marketplace_id: str, issues: list[dict] | None) -> None:
    """Keep the wording Amazon just rejected. Never raises: it runs beside a preview that already succeeded."""
    rows = rejected_phrases(issues)
    if not rows:
        return
    try:
        async with engine.begin() as conn:
            for r in rows:
                await insert(conn, "amazon_rejected_phrases",
                             {"tenant_id": tenant_id, "marketplace_id": marketplace_id, **r},
                             on_conflict="ON CONFLICT (tenant_id, marketplace_id, attribute, phrase) "
                                         "DO UPDATE SET last_seen_at=now(), message=EXCLUDED.message")
    except Exception:
        log.exception("could not store Amazon's rejected phrases")


# --- running the checks --------------------------------------------------------------------------------------------
async def early_checks(engine, tenant_id, pusher, found: dict, proposed: dict, patches: list[dict]) -> dict:
    """The early checks for a drafted edit of a live listing. Never raises, so it can't stop a preview: a part
    that couldn't run is named in not_checked."""
    schema, source, phrases, skipped = None, None, [], []
    try:
        schema, source = await get_schema(engine, tenant_id, pusher, found["product_type"])
    except Exception:
        log.exception("early checks: no schema for %s", found.get("product_type"))
    if not schema:
        skipped.append("schema")
    try:
        phrases = await load_phrases(engine, tenant_id, pusher.marketplace_id)
    except Exception:
        log.exception("early checks: could not load rejected phrases")
        skipped.append("rejected phrases")
    try:
        findings = check_draft(proposed=proposed, current=found["current"], patches=patches,
                               live_attrs=found["attributes"], schema=schema, phrases=phrases)
    except Exception:
        log.exception("early checks failed")
        findings, skipped = [], ["all"]
    return {"errors": sum(f["severity"] == "error" for f in findings), "findings": findings,
            "schema_source": source, "not_checked": skipped}


async def record_preview(engine, tenant_id, pusher, early: dict, issues: list[dict] | None) -> dict:
    """After Amazon's preview: learn any rejected phrase, and note where the early checks and Amazon differ."""
    await remember_rejections(engine, tenant_id, pusher.marketplace_id, issues)
    return {**early, "compared_with_amazon": compare_with_amazon(early["findings"], issues)}
