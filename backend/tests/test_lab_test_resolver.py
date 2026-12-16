"""Distinct analytes must never share a canonical lab test."""

import asyncio

import aiosqlite

from asclepius.normalization.resolver import resolve_extraction


def _resolve(*rows):
    async def run():
        async with aiosqlite.connect(":memory:") as db:
            await db.executescript(
                """CREATE TABLE norm_lab_tests (id INTEGER PRIMARY KEY,
                     canonical_code TEXT UNIQUE, canonical_display TEXT);
                   CREATE TABLE norm_lab_test_aliases (id INTEGER PRIMARY KEY,
                     norm_lab_test_id INTEGER, alias TEXT UNIQUE, auto_mapped BOOLEAN);"""
            )
            labs = [{"test_name_original": n, "sample_type": s} for n, s in rows]
            await resolve_extraction(db, {"lab_results": labs})
            return [lab["norm_lab_test_id"] for lab in labs]

    return asyncio.run(run())


def test_similar_names_stay_separate():
    for a, b in [
        ("TRANSAMINASI (AST)", "TRANSAMINASI (ALT)"),
        ("COLESTEROLO HDL", "COLESTEROLO LDL"),
        ("COLESTEROLO", "COLESTEROLO HDL"),
        ("Alfa 1 globuline", "Alfa 2 globuline"),
        ("Emoglobina", "HGB conc. media (MCHC)"),
    ]:
        first, second = _resolve((a, "blood"), (b, "blood"))
        assert first != second, (a, b)


def test_prefix_case_and_marks_are_ignored():
    ids = _resolve(("GLUCOSIO", "blood"), ("S-Glucosio", "blood"), ("s - glucosio**", "blood"))
    assert len(set(ids)) == 1


def test_urine_is_separate_from_blood():
    blood, urine = _resolve(("Glucosio", "blood"), ("Glucosio", "urine"))
    assert blood != urine


def test_urine_prefix_without_sample_type():
    blood, prefixed, urine, both = _resolve(
        ("Glucosio", "blood"), ("U-Glucosio", None), ("Glucosio", "urine"), ("U-Glucosio", "urine")
    )
    assert blood != prefixed
    assert prefixed == urine == both


def test_glucose_curve_points_share_one_test():
    """The OGTT chart plots the rows of one test, so every point must land there."""
    ids = _resolve(
        ("P-Glucosio curva oraria Basale", "blood"),
        ("P-Glucosio curva oraria dopo 30'", "blood"),
        ("P-Glucosio curva oraria dopo 120'", "blood"),
        ("Glucose T+60", "blood"),
        ("Glicemia 90 min", "blood"),
    )
    assert len(set(ids)) == 1


def test_plain_glucose_is_not_a_curve_point():
    curve, fasting, hba1c, urine = _resolve(
        ("P-Glucosio curva oraria dopo 30'", "blood"),
        ("Glicemia a digiuno", "blood"),
        ("Emoglobina glicata (HbA1c)", "blood"),
        ("Glucosio 60'", "urine"),
    )
    assert len({curve, fasting, hba1c, urine}) == 4
