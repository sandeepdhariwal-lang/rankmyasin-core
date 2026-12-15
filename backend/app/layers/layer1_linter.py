"""Layer 1B: deterministic 19-rule listing linter (no LLM).

Every rule writes one row per run (passed true/false), so a clean listing still
leaves an auditable 19-row record. Rules target Amazon US listing policy and
baby/toy compliance (medical claims, age grading, choking warnings).
"""
from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass
from typing import Callable

from app.context import RunContext
from app.db import insert

STOPWORDS = set("""a an and are as at be by for from has have in is it its of on or so the to with your you
our this that these those up out into over per can will baby babies""".split())

TITLE_MAX_CHARS, HIGHLIGHTS_MAX_CHARS = 75, 125
_RANGE = r"\d{1,2}\s*(?:-|–|—|to)\s*\d{1,2}"
AGE_CHAIN = re.compile(rf"((?:{_RANGE}(?:\s*(?:,|/|&|and|or)?\s*))+)\s*months?", re.I)
AGE_MIN = re.compile(r"(?:from|ages?)\s+(\d{1,2})\s*months?|(\d{1,2})\s*(?:\+|plus)\s*months?|"
                     r"(\d{1,2})\s*months?\s*(?:and up|or older)|\bover\s+(\d{1,2})\s*months?", re.I)


def age_minimums(text: str) -> set[int]:
    """Minimum ages (months) stated in text. A chain like '0-6, 6-12 months' is one statement (min 0)."""
    mins: set[int] = set()
    for m in AGE_CHAIN.finditer(text or ""):
        mins.add(min(int(a) for a in re.findall(r"(\d{1,2})\s*(?:-|–|—|to)", m.group(1))))
    for m in AGE_MIN.finditer(text or ""):
        mins.add(int(next(g for g in m.groups() if g)))
    return mins
RESTRICTED_TITLE_CHARS = set("!$?_{}^¬¦~#<>*")
PROMO = re.compile(r"\b(best[\s-]?sell(?:er|ing)|#\s?1|number one|free shipping|on sale|sale|discount|"
                   r"limited time|hot item|top rated|best\b(?:\s+\w+){0,3}?\s+(?:gift|choice|quality|toy)s?|guarantee[d]?|cheap)\b", re.I)
MEDICAL = re.compile(r"\b(sooth(?:e|es|ing)\s+(?:sore\s+)?gums?|reliev(?:e|es|ing)|relief|pain|heal(?:s|ing)?|"
                     r"cure[sd]?|treat(?:s|ment)?|prevent(?:s|ion)?|anti[-\s]?(?:bacterial|microbial|inflammatory)|"
                     r"antibacterial|antimicrobial|fda[-\s]approved|medical[-\s]grade|colic|therapeutic|"
                     r"immune|reduce[sd]? fever|amber)\b", re.I)
ABSOLUTE_SAFETY = re.compile(r"\b(100\s?% safe|completely safe|totally safe|perfectly safe|choke[-\s]?proof|"
                             r"unbreakable|indestructible|non[-\s]?toxic|chemical[-\s]?free|safest)\b", re.I)
AGE = re.compile(r"\b(\d{1,2}\s*(?:\+|plus)?\s*(?:-\s*\d{1,2}\s*)?(?:months?|mos?|years?|yrs?)\s*(?:\+|and up|old)?|"
                 r"ages?\s*\d|newborns?|infants?|toddlers?)\b", re.I)
SMALL_PARTS = re.compile(r"\b(small parts|small balls?|marbles?|detachable|removable beads?)\b", re.I)
CHOKING = re.compile(r"choking hazard", re.I)
EMOJI = re.compile("[\U0001F300-\U0001FAFF☀-➿⭐✅❌✔✖®™]")
HTML_URL = re.compile(r"(<[a-z/][^>]*>|https?://|www\.|\b[\w.+-]+@[\w-]+\.[a-z]{2,}\b|\(\d{3}\)\s?\d{3}-\d{4})", re.I)
ASIN_RE = re.compile(r"\bB0[A-Z0-9]{8}\b")
COMPETITOR_BRANDS = ["sophie", "sophie la girafe", "fisher-price", "fisher price", "munchkin", "nuby", "comotomo",
                     "itzy ritzy", "nookums", "dr. brown", "dr brown", "mam ", "philips avent", "tommee tippee",
                     "bright starts", "baby banana", "loulou lollipop", "haakaa", "frida"]


@dataclass
class RuleResult:
    rule_code: str
    severity: str  # error | warning | info
    field_name: str
    passed: bool
    message: str
    evidence: str | None = None


def _words(s: str) -> list[str]:
    return re.findall(r"[a-z0-9]+(?:-[a-z0-9]+)?", s.lower())


def _first(pattern: re.Pattern, s: str, pad: int = 40) -> str | None:
    m = pattern.search(s or "")
    if not m:
        return None
    a, b = max(0, m.start() - pad), min(len(s), m.end() + pad)
    return s[a:b]


def _own_brand(pdp: dict) -> str:
    """The listing's own brand (lowercase): a brand naming itself is not a competitor mention."""
    b = pdp.get("brand")
    if not b:
        vals = (pdp.get("raw_attributes") or {}).get("brand") or []
        b = next((v.get("value") for v in vals if isinstance(v, dict) and v.get("value")), None)
    return str(b or "").strip().lower()


def lint_pdp(pdp: dict) -> list[RuleResult]:
    title = pdp.get("title") or ""
    bullets: list[str] = list(pdp.get("bullets") or [])
    desc = pdp.get("description") or ""
    backend = pdp.get("backend_keywords") or ""
    aplus = pdp.get("a_plus_text") or ""
    highlights = pdp.get("item_highlights")
    visible = "\n".join([title, highlights or "", *bullets, desc, aplus])
    everything = visible + "\n" + backend
    res: list[RuleResult] = []
    add = lambda *a: res.append(RuleResult(*a))  # noqa: E731

    # R01 title length: 75 chars incl. spaces for all non-media categories since 27 Jul 2026
    add("R01_TITLE_LENGTH", "error", "title", len(title) <= TITLE_MAX_CHARS,
        f"Title is {len(title)} characters (max {TITLE_MAX_CHARS} since 27 Jul 2026; longer titles are rejected "
        "on edit and Item Highlights stay unavailable).", title[TITLE_MAX_CHARS:] if len(title) > TITLE_MAX_CHARS else None)
    # R02 restricted characters in title
    bad = sorted({c for c in title if c in RESTRICTED_TITLE_CHARS})
    add("R02_TITLE_SPECIAL_CHARS", "error", "title", not bad,
        "Title contains restricted characters: " + " ".join(bad) if bad else "No restricted characters.", "".join(bad) or None)
    # R03 same word more than twice in title (prepositions/articles excepted)
    tc = Counter(w for w in _words(title) if w not in STOPWORDS)
    rep = [w for w, c in tc.items() if c > 2]
    add("R03_TITLE_WORD_REPEAT", "error", "title", not rep,
        f"Words used more than twice in title: {', '.join(rep)}" if rep else "No word repeated more than twice.",
        ", ".join(rep) or None)
    # R04 ALL-CAPS words in title (acronyms <=4 chars allowed)
    caps = [w for w in re.findall(r"\b[A-Z]{5,}\b", title)]
    add("R04_TITLE_ALL_CAPS", "warning", "title", not caps,
        f"All-caps words in title: {', '.join(caps)}" if caps else "No all-caps words.", ", ".join(caps) or None)
    # R05 promotional language anywhere visible
    ev = _first(PROMO, visible)
    add("R05_PROMOTIONAL_CLAIM", "error", "title+bullets", ev is None,
        "Promotional / subjective claim found (not allowed in listing copy)." if ev else "No promotional claims.", ev)
    # R06 bullet count
    add("R06_BULLET_COUNT", "warning", "bullets", len(bullets) >= 5,
        f"{len(bullets)} bullets (5 recommended).", None)
    # R07 bullet length 10..255
    long_b = [i + 1 for i, b in enumerate(bullets) if len(b) > 255 or len(b) < 10]
    add("R07_BULLET_LENGTH", "warning", "bullets", not long_b,
        f"Bullets outside 10-255 characters: {long_b}" if long_b else "All bullets 10-255 characters.",
        bullets[long_b[0] - 1][:120] if long_b else None)
    # R08 emoji / symbols in bullets
    ev = _first(EMOJI, "\n".join([title, *bullets]), 10)
    add("R08_EMOJI_SYMBOLS", "error", "title+bullets", ev is None,
        "Emoji or trademark symbols found." if ev else "No emoji or symbols.", ev)
    # R09 description length
    add("R09_DESCRIPTION_LENGTH", "warning", "description", 0 < len(desc) <= 2000,
        f"Description is {len(desc)} characters (1-2000).", None)
    # R10 backend search terms byte limit (< 250 bytes)
    nb = len(backend.encode("utf-8"))
    add("R10_BACKEND_BYTES", "error", "backend_keywords", nb < 250,
        f"Backend search terms are {nb} bytes (must be under 250).", backend[240:] if nb >= 250 else None)
    # R11 backend redundancy: terms already visible, punctuation, ASINs
    vis_words = set(_words(visible))
    bw = [w for w in _words(backend) if w not in STOPWORDS]
    redundant = sorted({w for w in bw if w in vis_words})
    share = len(redundant) / max(1, len(set(bw)))
    add("R11_BACKEND_REDUNDANT", "info", "backend_keywords", share <= 0.35 and not ASIN_RE.search(backend),
        f"{share:.0%} of backend terms already appear in visible copy; wasted bytes.", ", ".join(redundant[:12]) or None)
    # R12 medical / therapeutic claims
    ev = _first(MEDICAL, visible)
    add("R12_MEDICAL_CLAIM", "error", "title+bullets", ev is None,
        "Medical or therapeutic claim (e.g. pain relief, soothing gums) is restricted for teethers/toys." if ev
        else "No medical claims.", ev)
    # R13 absolute safety claims
    ev = _first(ABSOLUTE_SAFETY, visible)
    add("R13_ABSOLUTE_SAFETY", "error", "title+bullets", ev is None,
        "Absolute safety claim found; state the tested standard instead." if ev else "No absolute safety claims.", ev)
    # R14 age grade present in title or first bullets, and not contradictory anywhere
    has_age = bool(AGE.search(title) or AGE.search(" ".join(bullets[:3])))
    starts = age_minimums(visible)
    conflict = len(starts) > 1
    add("R14_AGE_GRADE", "error", "title+bullets", has_age and not conflict,
        (f"Conflicting minimum ages in listing: {sorted(starts)} months. Use one age grade everywhere."
         if conflict else "Age grade found in title/top bullets." if has_age
         else "No age grade in title or first 3 bullets."),
        ", ".join(f"{a} months" for a in sorted(starts)) or None)
    # R15 small parts -> CPSC choking hazard warning required
    sp = _first(SMALL_PARTS, everything)
    ok = (sp is None) or bool(CHOKING.search(everything))
    add("R15_CHOKING_WARNING", "error", "description", ok,
        "Mentions small parts without a CHOKING HAZARD warning." if not ok else "Choking warning rule satisfied.", sp)
    # R16 keyword stuffing: any content word > 4% of visible words, or repeated >= 5 times in title+bullets
    tb = [w for w in _words(title + " " + " ".join(bullets)) if w not in STOPWORDS and len(w) > 2]
    cnt = Counter(tb)
    total = max(1, len(tb))
    stuffed = [f"{w}x{c}" for w, c in cnt.most_common(5) if c >= 5 or (c / total > 0.04 and c >= 4)]
    add("R16_KEYWORD_STUFFING", "warning", "title+bullets", not stuffed,
        f"Possible keyword stuffing: {', '.join(stuffed)}" if stuffed else "No keyword stuffing detected.",
        ", ".join(stuffed) or None)
    # R17 competitor brand names (visible or backend)
    low = everything.lower()
    own = _own_brand(pdp)
    comp = [b.strip() for b in COMPETITOR_BRANDS if b in low and not (own and (b in own or own in b))]
    add("R17_COMPETITOR_BRAND", "error", "all", not comp,
        f"Other brand names found: {', '.join(comp)}" if comp else "No competitor brand names.", ", ".join(comp) or None)
    # R18 HTML, URLs, emails, phone numbers
    ev = _first(HTML_URL, everything, 20)
    add("R18_HTML_URL_CONTACT", "error", "all", ev is None,
        "HTML, URL or contact details found." if ev else "No HTML, URLs or contact details.", ev)

    # R19 Item Highlights: max 125 chars; only usable when the title is within 75
    if highlights is None:
        add("R19_ITEM_HIGHLIGHTS", "info", "item_highlights", True,
            "Item Highlights not available in this data source; check Seller Central.", None)
    else:
        ok = len(highlights) <= HIGHLIGHTS_MAX_CHARS and len(title) <= TITLE_MAX_CHARS
        add("R19_ITEM_HIGHLIGHTS", "error", "item_highlights", ok,
            f"Item Highlights are {len(highlights)} characters (max {HIGHLIGHTS_MAX_CHARS})" +
            ("" if len(title) <= TITLE_MAX_CHARS else "; the title is over 75, so Amazon won't show them") + ".",
            highlights[HIGHLIGHTS_MAX_CHARS:] if len(highlights) > HIGHLIGHTS_MAX_CHARS else None)

    assert len(res) == 19
    return res


async def run_layer1b(ctx: RunContext) -> None:
    results = lint_pdp(ctx.pdp)
    async with ctx.engine.begin() as conn:
        for r in results:
            await insert(conn, "lexical_lint_results", {
                "run_id": ctx.run_id, "snapshot_id": ctx.snapshot_id, "rule_code": r.rule_code,
                "severity": r.severity, "field_name": r.field_name, "passed": r.passed,
                "message": r.message, "evidence_snippet": r.evidence})
    ctx.lint = [r.__dict__ for r in results]
    ctx.bump("lexical_lint_results", len(results))
