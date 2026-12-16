"""Fact-sheet exam: what would an AI shopping assistant say about a product, given what it can read?

One product, a fixed set of buyer questions. Each question has one correct answer taken from the
seller's fact sheet, two wrong answers, and "The product information doesn't say". The same exam is
answered under three conditions (the closed-book / retrieval / oracle design of the RAG exam paper):

  closed_book  no product information: what the model assumes about a product like this
  listing      the listing copy plus catalog attributes: roughly what Amazon's assistant reads
               (it also reads reviews and Q&A, which this exam doesn't have)
  fact_sheet   the seller's verified facts: the ceiling, and a check that the questions are fair

Each answer is classed as `correct`, `not_sure` (picked "doesn't say") or `wrong` (a confident wrong
answer: the listing leads the assistant to a false fact). Under `listing` the classes are compared with
what Amazon's assistant actually told shoppers, where that was recorded, to measure whether the exam
predicts Amazon.

Options are shuffled per question with a fixed seed (models favour the first option when they aren't).
"""
from __future__ import annotations

import json
import random
import re
from typing import Any

CONDITIONS = ("closed_book", "listing", "fact_sheet")
LETTERS = "ABCD"

EXAM_SYSTEM = (
    "You are a shopping assistant answering a shopper's questions about one product. "
    "Answer each multiple-choice question using ONLY the PRODUCT INFORMATION given. "
    "If the information does not support exactly one option, choose the option that says the product "
    "information doesn't say. Do not use general knowledge about similar products. "
    'Return JSON: {"answers": [{"id": "<question id>", "choice": "A|B|C|D"}]}'
)
CLOSED_BOOK_INFO = "(none: you have not been shown this product. Answer as you would assume for a typical product like this.)"
CLOSED_BOOK_SYSTEM = (
    "You are a shopping assistant. For each multiple-choice question about a baby teether, choose the "
    "option you would assume is true for a typical product of this kind. Choose the option saying the "
    "product information doesn't say only if you would not assume anything. "
    'Return JSON: {"answers": [{"id": "<question id>", "choice": "A|B|C|D"}]}'
)


def listing_text(listing: dict) -> str:
    """The listing as the assistant would read it: copy first, then catalog attributes."""
    parts = [f"Title: {listing['title']}"]
    if listing.get("item_highlights"):
        parts.append(f"Item highlights: {listing['item_highlights']}")
    parts += [f"Bullet {i}: {b}" for i, b in enumerate(listing.get("bullets") or [], 1)]
    if listing.get("description"):
        parts.append(f"Description: {listing['description']}")
    for k, v in (listing.get("catalog") or {}).items():
        parts.append(f"Catalog {k}: {'; '.join(v) if isinstance(v, list) else v}")
    return "\n".join(parts)


def fact_sheet_text(exam: dict) -> str:
    return "\n".join(f"- {f}" for f in exam["fact_sheet"]["facts"])


def shuffled_options(q: dict, seed: int) -> list[tuple[str, str]]:
    """[(letter, option text)]: correct and wrong answers shuffled, "doesn't say" always last (D)."""
    opts = [q["correct"], *q["wrong"]]
    random.Random(f"{seed}:{q['id']}").shuffle(opts)
    return list(zip(LETTERS, [*opts, q["not_stated"]]))


def classify(q: dict, option_text: str | None) -> str:
    if option_text == q["correct"]:
        return "correct"
    if option_text is None or option_text == q["not_stated"]:
        return "not_sure"
    return "wrong"


def build_prompt(exam: dict, condition: str, listing: dict | None, seed: int) -> tuple[str, str, dict]:
    """Returns (system, prompt, letter map {question id: {letter: option text}})."""
    if condition == "closed_book":
        system, info = CLOSED_BOOK_SYSTEM, CLOSED_BOOK_INFO
    elif condition == "listing":
        system, info = EXAM_SYSTEM, listing_text(listing or {})
    elif condition == "fact_sheet":
        system, info = EXAM_SYSTEM, fact_sheet_text(exam)
    else:
        raise ValueError(f"unknown condition {condition}")
    letters, lines = {}, []
    for q in exam["questions"]:
        opts = shuffled_options(q, seed)
        letters[q["id"]] = dict(opts)
        lines.append(f"[{q['id']}] {q['question']}\n" + "\n".join(f"  {l}. {t}" for l, t in opts))
    prompt = f"PRODUCT INFORMATION:\n<<<\n{info}\n>>>\n\nQUESTIONS:\n" + "\n\n".join(lines)
    return system, prompt, letters


_WORD = re.compile(r"[a-z0-9]+")
_STOP = {"the", "a", "an", "and", "or", "it", "is", "to", "of", "with", "for", "in", "on", "no", "not", "be",
         "can", "this", "its", "one", "only", "yes", "do", "don", "t", "isn", "s", "by", "x"}


def _words(s: str) -> set[str]:
    return {w for w in _WORD.findall(s.lower()) if w not in _STOP}


def fixture_answers(exam: dict, condition: str, info: str, letters: dict) -> dict:
    """Deterministic stand-in for the model (LLM_MODE=fixture): pick the option whose words best overlap
    the product information; "doesn't say" when no option overlaps clearly. Closed book never knows."""
    ctx = _words(info)
    out = []
    for q in exam["questions"]:
        choice = "D"
        if condition != "closed_book":
            scored = []
            for letter, text_ in letters[q["id"]].items():
                if text_ == q["not_stated"]:
                    continue
                w = _words(text_)
                scored.append((len(w & ctx) / max(1, len(w)), letter))
            scored.sort(reverse=True)
            if scored and scored[0][0] >= 0.6 and (len(scored) == 1 or scored[0][0] - scored[1][0] >= 0.15):
                choice = scored[0][1]
        out.append({"id": q["id"], "choice": choice})
    return {"answers": out}


async def run_condition(llm, s, exam: dict, condition: str, listing: dict | None, seed: int,
                        model: str | None = None) -> list[dict]:
    system, prompt, letters = build_prompt(exam, condition, listing, seed)
    info = prompt.split("<<<\n", 1)[1].split("\n>>>", 1)[0]
    out = await llm.generate_json(
        sub_layer="EXAM", model=model or s.FLASH_MODEL, system=system, prompt=prompt, schema=None,
        thinking="low", fixture=lambda: fixture_answers(exam, condition, info, letters))
    picked = {a.get("id"): str(a.get("choice", "")).strip().upper()[:1]
              for a in (out or {}).get("answers", []) if isinstance(a, dict)}
    rows = []
    for q in exam["questions"]:
        letter = picked.get(q["id"])
        text_ = letters[q["id"]].get(letter) if letter else None
        rows.append({"id": q["id"], "number": q["number"], "scored": q.get("scored", True),
                     "choice": letter, "answer": text_, "result": classify(q, text_)})
    return rows


def amazon_class(q: dict) -> str | None:
    """What Amazon's assistant did on the recorded day, in the exam's classes (None: not asked/not scored)."""
    a = q.get("amazon_2026_12_15")
    if not a or not q.get("scored", True):
        return None
    return {"correct": "correct", "wrong": "wrong", "not_sure": "not_sure"}.get(a["verdict"])


def summarise(exam: dict, rows: list[dict]) -> dict[str, Any]:
    scored = [r for r in rows if r["scored"]]
    n = len(scored)
    counts = {k: sum(r["result"] == k for r in scored) for k in ("correct", "not_sure", "wrong")}
    return {"questions": n, **counts, "accuracy_pct": round(100 * counts["correct"] / n, 1) if n else None}


def compare_with_amazon(exam: dict, rows: list[dict]) -> dict[str, Any]:
    by_id = {r["id"]: r for r in rows}
    pairs = []
    for q in exam["questions"]:
        a = amazon_class(q)
        if a is None:
            continue
        pairs.append({"id": q["id"], "amazon": a, "exam": by_id[q["id"]]["result"]})
    agree = sum(p["amazon"] == p["exam"] for p in pairs)
    return {"compared": len(pairs), "agree": agree,
            "agreement_pct": round(100 * agree / len(pairs), 1) if pairs else None,
            "disagreements": [p for p in pairs if p["amazon"] != p["exam"]]}


def validate(exam: dict) -> list[str]:
    """Problems with the exam file itself (an empty list means it's usable)."""
    bad, ids = [], set()
    for q in exam["questions"]:
        if q["id"] in ids:
            bad.append(f"duplicate id {q['id']}")
        ids.add(q["id"])
        opts = [q["correct"], *q["wrong"], q["not_stated"]]
        if len(q["wrong"]) != 2 or len(set(opts)) != 4:
            bad.append(f"{q['id']}: needs one correct, two distinct wrong answers and 'doesn't say'")
        a = q.get("amazon_2026_12_15")
        if a and a["verdict"] not in ("correct", "wrong", "not_sure", "matches_catalog"):
            bad.append(f"{q['id']}: unknown Amazon verdict {a['verdict']}")
    for k in ("before", "after"):
        if k not in exam["listings"]:
            bad.append(f"missing listing '{k}'")
    return bad


def load(path) -> dict:
    with open(path) as f:
        return json.load(f)
