"""The Flower fact-sheet exam: the exam file, the option shuffle, the classes and the Amazon comparison."""
import asyncio
import os

os.environ.setdefault("DATABASE_URL", "postgresql://u:p@localhost:5432/db")

from app import exam as E
from scripts.flower_exam import EXAM, majority

X = E.load(EXAM)


def test_exam_file_is_valid():
    assert E.validate(X) == []
    assert X["asin"] == "B0DH4KZMP5"
    assert len(X["questions"]) == 17
    assert [q["number"] for q in X["questions"]] == list(range(1, 18))


def test_disputed_question_is_not_scored():
    q = {q["id"]: q for q in X["questions"]}["wood_care"]
    assert q["scored"] is False and "DISPUTED" in q["note"]
    assert E.amazon_class(q) is None


def test_shuffle_is_fixed_per_seed_and_keeps_doesnt_say_last():
    q = X["questions"][0]
    a, b = E.shuffled_options(q, 0), E.shuffled_options(q, 0)
    assert a == b
    assert a[-1] == ("D", q["not_stated"])
    orders = {tuple(t for _, t in E.shuffled_options(q, s)) for s in range(12)}
    assert len(orders) > 1, "different seeds must give different orders"


def test_classes():
    q = X["questions"][0]
    assert E.classify(q, q["correct"]) == "correct"
    assert E.classify(q, q["wrong"][0]) == "wrong"
    assert E.classify(q, q["not_stated"]) == "not_sure"
    assert E.classify(q, None) == "not_sure"


def test_prompts_carry_only_their_condition():
    _, p, _ = E.build_prompt(X, "closed_book", X["listings"]["before"], 0)
    assert "beechwood" not in p.split("QUESTIONS:")[0].lower()
    _, p, _ = E.build_prompt(X, "listing", X["listings"]["before"], 0)
    assert "0 to 12 months" in p and "Avoid Harsh Cleaners" in p
    _, p, _ = E.build_prompt(X, "fact_sheet", None, 0)
    assert "wooden pocket" in p and "Bullet 1" not in p


def test_after_listing_states_the_seller_facts():
    after = E.listing_text(X["listings"]["after"])
    for words in ("3–12 months", "wooden pocket", "pacifier clip", "recyclable paper", "No freezing needed"):
        assert words in after
    assert "0–12" not in after and "Newborn" not in after


class _Ledger:
    total_cost, calls = 0.0, 0


class _LLM:
    """Answers every question with the option text given by `pick(question)`."""
    def __init__(self, pick):
        self.pick, self.ledger = pick, _Ledger()

    async def generate_json(self, *, prompt, **kw):
        out = []
        for q in X["questions"]:
            want = self.pick(q)
            block = prompt.split(f"[{q['id']}]", 1)[1].split("\n\n", 1)[0]
            letter = next(l for l in "ABCD" if f"  {l}. {want}" in block)
            out.append({"id": q["id"], "choice": letter})
        return {"answers": out}


class _S:
    FLASH_MODEL = "test-model"


def test_run_condition_maps_letters_back_to_answers():
    rows = asyncio.run(E.run_condition(_LLM(lambda q: q["correct"]), _S, X, "fact_sheet", None, seed=3))
    assert all(r["result"] == "correct" for r in rows)
    assert E.summarise(X, rows)["accuracy_pct"] == 100.0


def test_comparison_with_amazon():
    # an exam that says exactly what Amazon said agrees on every recorded question
    def amazon_like(q):
        c = E.amazon_class(q)
        return {"correct": q["correct"], "wrong": q["wrong"][0], "not_sure": q["not_stated"]}.get(c, q["correct"])
    rows = asyncio.run(E.run_condition(_LLM(amazon_like), _S, X, "listing", X["listings"]["before"], seed=0))
    vs = E.compare_with_amazon(X, rows)
    assert vs["compared"] == 13 and vs["agreement_pct"] == 100.0
    rows = asyncio.run(E.run_condition(_LLM(lambda q: q["not_stated"]), _S, X, "listing",
                                       X["listings"]["before"], seed=0))
    vs = E.compare_with_amazon(X, rows)
    assert vs["agree"] == sum(E.amazon_class(q) == "not_sure" for q in X["questions"])


def test_unparseable_answers_count_as_not_sure():
    class Broken(_LLM):
        async def generate_json(self, **kw):
            return {"answers": [{"id": "age_range", "choice": "Z"}]}
    rows = asyncio.run(E.run_condition(Broken(None), _S, X, "listing", X["listings"]["before"], seed=0))
    assert {r["result"] for r in rows} == {"not_sure"}


def test_majority_across_repeats():
    r = lambda res: [{"id": "a", "number": 1, "scored": True, "choice": "A", "answer": "x", "result": res}]
    m = majority([r("correct"), r("wrong"), r("correct")])
    assert m[0]["result"] == "correct" and m[0]["agreement"] == "2/3"
