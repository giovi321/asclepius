"""Auto-merge must not mix percentages with counts or concentrations (#180)."""

import json

import aiosqlite
import pytest

from asclepius.normalization.auto_merge import _resolve_with_knowledge_base, suggest_merges
from asclepius.normalization.knowledge_base import (
    AMOUNT,
    PERCENTAGE,
    stated_quantity,
    unit_quantity,
)


@pytest.mark.parametrize(
    "unit, quantity",
    [
        ("%", PERCENTAGE),
        ("% NGSP", PERCENTAGE),
        ("/100 leukocytes", PERCENTAGE),
        ("10^3 cells/mL", AMOUNT),
        ("10^9/L", AMOUNT),
        ("10³/µL", AMOUNT),
        ("10³/μL", AMOUNT),
        ("mila/<math>\\mu</math>L", AMOUNT),
        ("/mm3", AMOUNT),
        ("g/dL", AMOUNT),
        ("mg%", AMOUNT),
        ("mg/100 ml", AMOUNT),
        # Ratios are used next to "%" for the same test (HbA1c, hematocrit).
        ("mmol/mol", None),
        ("L/L", None),
        ("mg/g", None),
        ("% g/L", None),
        ("fL", None),
        ("", None),
        (None, None),
    ],
)
def test_unit_quantity(unit, quantity):
    assert unit_quantity(unit) == quantity


@pytest.mark.parametrize(
    "name, quantity",
    [
        ("Eosinophils (%)", PERCENTAGE),
        ("Eosinophils, absolute (10^3 cells/mL)", AMOUNT),
        ("Linfociti assoluti", AMOUNT),
        ("Lymphozyten abs.", AMOUNT),
        ("Lymphocytes #", AMOUNT),
        ("percent lymphocytes", PERCENTAGE),
        ("Lymphocytes/Leukocytes in Blood by Automated count", None),
        ("Lymphocytes % and absolute", None),
        ("Lymphocytes", None),
    ],
)
def test_stated_quantity(name, quantity):
    assert stated_quantity(name) == quantity


def _groups(names, units=None):
    entries = [
        {"id": i, "canonical_display": n, "aliases": []} for i, n in enumerate(names, start=1)
    ]
    lab_units = {
        i: {"unit_preferred": None, "units_observed": u} for i, u in (units or {}).items()
    }
    proposals, _ = _resolve_with_knowledge_base(entries, "norm_lab_tests", lab_units)
    return [[p["target_id"], *p["source_ids"]] for p in proposals]


@pytest.mark.parametrize("name", ["Lymphocytes", "Monocytes", "Neutrofili", "Neutrophile"])
def test_lookup_keeps_percentage_and_count_apart(name):
    assert _groups([f"{name} (%)", f"{name} (absolute)"]) == []
    assert _groups([f"{name} (%)", name]) == []
    # Neither name says it; the units do.
    assert _groups([name, f"{name} (WBC)"], {1: ["%"], 2: ["10^9/L"]}) == []


def test_lookup_still_merges_the_same_quantity():
    assert _groups(["Lymphocytes", "Lymphocytes (absolute)"]) == [[1, 2]]
    units = {1: ["10^9/L"], 2: ["10³/µL", "G/L"]}
    assert _groups(["Lymphocytes", "Linfociti"], units) == [[1, 2]]
    # HbA1c is reported in both; units of both kinds under one test are unknown.
    units = {1: ["%"], 2: ["mmol/mol"], 3: ["%", "g/L"]}
    names = ["Hemoglobin A1c", "Hemoglobin A1c (IFCC)", "Hemoglobin A1c (HbA1c)"]
    assert _groups(names, units) == [[1, 2, 3]]


class _FakeLLM:
    def __init__(self, *proposals):
        self.proposals = [
            {"target_id": t, "source_ids": s, "reason": "same"} for t, s in proposals
        ]
        self.prompt = ""

    async def chat(self, messages, **kwargs):
        self.prompt = messages[0]["content"]
        return json.dumps({"proposals": self.proposals})


async def _suggest(llm, tests):
    async with aiosqlite.connect(":memory:") as db:
        db.row_factory = aiosqlite.Row
        await db.executescript(
            "CREATE TABLE norm_lab_tests (id INTEGER PRIMARY KEY, canonical_code, canonical_display, unit_preferred);"
            "CREATE TABLE norm_lab_test_aliases (id INTEGER PRIMARY KEY, norm_lab_test_id, alias, language);"
            "CREATE TABLE lab_results (id INTEGER PRIMARY KEY, norm_lab_test_id, unit, value);"
        )
        for i, (name, preferred, observed) in enumerate(tests, start=1):
            await db.execute(
                "INSERT INTO norm_lab_tests VALUES (?, ?, ?, ?)", (i, f"code-{i}", name, preferred)
            )
            await db.executemany(
                "INSERT INTO lab_results (norm_lab_test_id, unit, value) VALUES (?, ?, 98765)",
                [(i, u) for u in observed],
            )
        result = await suggest_merges(
            db, llm, "norm_lab_tests", "norm_lab_test_aliases", "norm_lab_test_id", "lab tests"
        )
    return [(p["target_id"], p["source_ids"]) for p in result["proposals"]]


@pytest.mark.asyncio
async def test_llm_gets_units_and_mixed_proposals_are_dropped():
    tests = [
        ("Zzz one", None, ["%", "%"]),
        ("Zzz two", None, ["10^3 cells/mL", "10³/mL"]),
        ("Zzz three", "10^9/L", []),
        ("Zzz four", None, []),
    ]
    llm = _FakeLLM((1, [2]))
    assert await _suggest(llm, tests) == []
    assert '"units_observed": ["%"]' in llm.prompt
    assert '"unit_preferred": "10^9/L"' in llm.prompt
    assert "98765" not in llm.prompt

    assert await _suggest(_FakeLLM((2, [1, 3])), tests) == [(2, [3])]
    assert await _suggest(_FakeLLM((4, [2])), tests) == [(4, [2])]
