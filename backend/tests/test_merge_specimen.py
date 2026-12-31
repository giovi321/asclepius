"""Auto-merge must not propose merging lab tests of different specimens (#177)."""

import json

import aiosqlite
import pytest

from asclepius.normalization.auto_merge import _resolve_with_knowledge_base, suggest_merges
from asclepius.normalization.knowledge_base import get_knowledge_base, stated_specimen


def _entries(*names):
    return [
        {"id": i, "canonical_display": display, "aliases": list(aliases)}
        for i, (display, *aliases) in enumerate(names, start=1)
    ]


def _proposals(*names, table="norm_lab_tests"):
    return _resolve_with_knowledge_base(_entries(*names), table)[0]


@pytest.mark.parametrize(
    "urine, blood",
    [
        (("pH (urine)",), ("pH, Blood", "pH")),
        (("Albumin (urine)",), ("Albumin",)),
        (("Calcium (urine)",), ("Calcium",)),
        # The specimen is in the display name only; the alias is the plain name.
        (("Calcium (urine)", "Calcium"), ("Calcium",)),
        (("Calcium, Urine", "Calcium"), ("Calcium",)),
        (("U-Calcium", "Calcium"), ("Calcium",)),
        (("Calcium (U)",), ("Calcium",)),
        (("Calcio (urine)", "Calcio"), ("Calcio",)),
        (("Red Blood Cells (urine)", "RBC"), ("RBC",)),
        # A urine alias must not pull a blood entry over to the urine code.
        (("pH, Blood", "pH (urine)"), ("pH, Urine", "Urine pH", "pH Urine")),
    ],
)
def test_different_specimens_are_not_merged(urine, blood):
    assert _proposals(urine, blood) == []


def test_specimen_in_parentheses_matches_that_specimen():
    kb = get_knowledge_base("lab_tests")
    assert kb.resolve("pH (urine)") == "2756-5"
    assert kb.resolve("pH") == "2744-1"

    (proposal,) = _proposals(("pH (urine)",), ("pH, Urine", "pH Urine"), ("pH, Blood", "pH"))
    assert (proposal["target_id"], proposal["source_ids"]) == (1, [2])


def test_other_parentheses_are_still_ignored():
    kb = get_knowledge_base("lab_tests")
    assert kb.resolve("Triglycerides") is not None
    assert kb.resolve("Triglycerides (TG)") == kb.resolve("Triglycerides")
    assert len(_proposals(("Calcium (Ca)",), ("Calcium",))) == 1
    assert len(_proposals(("Calcium (serum)", "Calcium"), ("Calcium",))) == 1


def test_specimen_rule_is_for_lab_tests_only():
    kb = get_knowledge_base("medications")
    assert kb.resolve("Amoxicillin (urine)") == kb.resolve("Amoxicillin") == "J01CA04"


@pytest.mark.parametrize(
    "name, specimen",
    [
        ("pH", None),
        ("pH (urine)", "urine"),
        ("Proteinuria", "urine"),
        ("Calcio urinario", "urine"),
        ("Urea", None),
        ("Glucose, Serum", "blood"),
        ("Blood, Urine", "urine"),
        ("Glucose (CSF)", "csf"),
        ("Glucose [Mass/volume] in Cerebral spinal fluid", "csf"),
    ],
)
def test_stated_specimen(name, specimen):
    assert stated_specimen(name) == specimen


class _FakeLLM:
    def __init__(self, target_id, source_ids):
        self.proposal = {"target_id": target_id, "source_ids": source_ids, "reason": "same"}

    async def chat(self, *args, **kwargs):
        return json.dumps({"proposals": [self.proposal]})


async def _suggest(names, target_id, source_ids):
    async with aiosqlite.connect(":memory:") as db:
        db.row_factory = aiosqlite.Row
        await db.executescript(
            "CREATE TABLE norm_lab_tests (id INTEGER PRIMARY KEY, canonical_code, canonical_display, unit_preferred);"
            "CREATE TABLE lab_results (id INTEGER PRIMARY KEY, norm_lab_test_id, unit);"
            "CREATE TABLE norm_lab_test_aliases (id INTEGER PRIMARY KEY, norm_lab_test_id, alias, language);"
        )
        await db.executemany(
            "INSERT INTO norm_lab_tests VALUES (?, ?, ?, NULL)",
            [(i, f"code-{i}", n) for i, n in enumerate(names, start=1)],
        )
        result = await suggest_merges(
            db,
            _FakeLLM(target_id, source_ids),
            "norm_lab_tests",
            "norm_lab_test_aliases",
            "norm_lab_test_id",
            "lab tests",
        )
    return [(p["target_id"], p["source_ids"]) for p in result["proposals"]]


@pytest.mark.asyncio
async def test_llm_proposals_across_specimens_are_dropped():
    names = ["Zzz (urine)", "Zzz, Blood", "Zzz", "Zzz urinario"]
    assert await _suggest(names, 1, [2]) == []
    assert await _suggest(names, 1, [2, 4]) == [(1, [4])]
    # No specimen stated on the target: the sources must still agree.
    assert await _suggest(names, 3, [1, 2, 4]) == [(3, [1, 4])]
