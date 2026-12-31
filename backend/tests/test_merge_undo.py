"""Undoing an applied merge (#186)."""

import aiosqlite
import pytest
import pytest_asyncio

from asclepius.normalization.routes import NORM_TABLES

BASE = "/api/normalization"
# Everything a merge may change. Compared before the merge and after the undo.
TABLES = (
    "norm_lab_tests",
    "norm_lab_test_aliases",
    "lab_results",
    "doctors",
    "doctor_aliases",
    "facilities",
    "facility_aliases",
    "documents",
    "encounters",
    "imaging_studies",
    "medical_events",
    "extraction_corrections",
)


@pytest_asyncio.fixture
async def raw(client, db_path):
    async with aiosqlite.connect(db_path) as db:
        await db.execute("PRAGMA foreign_keys=ON")
        yield db


async def _insert(db, table, **values):
    cursor = await db.execute(
        f"INSERT INTO {table} ({', '.join(values)}) VALUES ({', '.join('?' * len(values))})",
        tuple(values.values()),
    )
    await db.commit()
    return cursor.lastrowid


async def _one(db, sql, *params):
    row = await (await db.execute(sql, params)).fetchone()
    return row[0] if row else None


async def _state(db):
    return {
        t: await (await db.execute(f"SELECT * FROM {t} ORDER BY id")).fetchall() for t in TABLES
    }


async def _document(db, slug, **values):
    pid = await _one(db, "SELECT id FROM patients WHERE slug = ?", slug)
    if pid is None:
        pid = await _insert(db, "patients", slug=slug, display_name=slug)
    did = await _insert(
        db,
        "documents",
        patient_id=pid,
        file_path=f"{slug}/f.pdf",
        original_filename="f.pdf",
        status="done",
        **values,
    )
    return pid, did


async def _lab(db, code, display, *aliases, slug="undo-a", results=1):
    """A lab test with aliases and results. Returns (test id, result ids)."""
    test = await _insert(
        db, "norm_lab_tests", canonical_code=code, canonical_display=display, unit_preferred="%"
    )
    for a in aliases:
        await _insert(db, "norm_lab_test_aliases", norm_lab_test_id=test, alias=a, language="it")
    pid, did = await _document(db, slug)
    ids = [
        await _insert(
            db,
            "lab_results",
            document_id=did,
            patient_id=pid,
            test_name_original=display,
            value=1.0,
            norm_lab_test_id=test,
        )
        for _ in range(results)
    ]
    return test, ids


async def _merge(client, kind, sources, target=None, **body):
    if target is not None:
        body["target_id"] = target
    resp = await client.post(f"{BASE}/{kind}/merge-batch", json={"source_ids": sources, **body})
    assert resp.status_code == 200, resp.text
    return resp.json()["merge_id"]


async def _undo(client, kind, merge_id, status=200):
    resp = await client.post(f"{BASE}/{kind}/merges/{merge_id}/undo")
    assert resp.status_code == status, resp.text
    return resp.json()


@pytest.mark.asyncio
async def test_batch_merge_of_lab_tests_is_fully_restored(client, raw):
    a, _ = await _lab(raw, "zz-a", "Zz A", "za1", "za2", results=2)
    b, _ = await _lab(raw, "zz-b", "Zz B", "zb1")
    t, _ = await _lab(raw, "zz-t", "Zz T", "zt1")
    before = await _state(raw)

    merge_id = await _merge(client, "lab_tests", [a, b], t)
    assert await _one(raw, "SELECT COUNT(*) FROM lab_results WHERE norm_lab_test_id = ?", t) == 4

    (entry,) = (await client.get(f"{BASE}/lab_tests/merges")).json()
    assert entry["id"] == merge_id
    assert entry["created_by"] == "admin"
    assert entry["target_display"] == "Zz T"
    assert [s["canonical_display"] for s in entry["sources"]] == ["Zz A", "Zz B"]
    assert (entry["alias_count"], entry["record_count"]) == (3, 3)
    assert entry["blocked_reason"] is None and entry["undone_at"] is None

    report = await _undo(client, "lab_tests", merge_id)
    assert (report["aliases_restored"], report["records_restored"]) == (3, 3)
    assert report["skipped"] == [] and report["skipped_hidden"] == 0
    assert await _state(raw) == before

    (entry,) = (await client.get(f"{BASE}/lab_tests/merges")).json()
    assert entry["undone_at"] and entry["undone_by"] == "admin"
    assert "already undone" in (await _undo(client, "lab_tests", merge_id, 409))["detail"]


@pytest.mark.asyncio
async def test_later_changes_are_kept_and_reported(client, raw):
    a, (kept, moved, gone) = await _lab(raw, "zz-a", "Zz A", "za1", "za2", results=3)
    t, _ = await _lab(raw, "zz-t", "Zz T")
    other, _ = await _lab(raw, "zz-o", "Zz O")
    merge_id = await _merge(client, "lab_tests", [a], t)

    did = await _one(raw, "SELECT document_id FROM lab_results WHERE id = ?", moved)
    pid = await _one(raw, "SELECT patient_id FROM lab_results WHERE id = ?", moved)
    await raw.execute("UPDATE lab_results SET norm_lab_test_id = ? WHERE id = ?", (other, moved))
    await raw.execute("UPDATE lab_results SET value = 7 WHERE id = ?", (kept,))
    await raw.execute("DELETE FROM lab_results WHERE id = ?", (gone,))
    await raw.execute("DELETE FROM norm_lab_test_aliases WHERE alias = 'za2'")
    await raw.commit()
    new = await _insert(
        raw,
        "lab_results",
        document_id=did,
        patient_id=pid,
        test_name_original="new",
        norm_lab_test_id=t,
    )

    report = await _undo(client, "lab_tests", merge_id)
    assert (report["aliases_restored"], report["records_restored"]) == (1, 1)
    assert sorted((s["table"], s["reason"], s["document_id"]) for s in report["skipped"]) == [
        ("alias", "deleted", None),
        ("lab_results", "changed", did),
        ("lab_results", "deleted", None),
    ]
    link = "SELECT norm_lab_test_id FROM lab_results WHERE id = ?"
    assert await _one(raw, link, kept) == a
    assert await _one(raw, "SELECT value FROM lab_results WHERE id = ?", kept) == 7
    assert await _one(raw, link, moved) == other
    assert await _one(raw, link, new) == t


@pytest.mark.asyncio
async def test_doctor_merge_restores_child_rows_and_corrections(client, raw):
    src = await _insert(raw, "doctors", name="Dr A", slug="dr-a", canonical_display="Dr A")
    dst = await _insert(raw, "doctors", name="Dr T", slug="dr-t", canonical_display="Dr T")
    third = await _insert(raw, "doctors", name="Dr X", slug="dr-x", canonical_display="Dr X")
    pid, did = await _document(
        raw, "undo-a", doctor_id=src, raw_extraction='{"doctor": {"name": "Doc A"}}'
    )
    # The trigger on documents overwrites both, although only one is Dr A.
    for doctor in (src, third, None):
        await _insert(raw, "encounters", document_id=did, patient_id=pid, doctor_id=doctor)
    before = await _state(raw)

    merge_id = await _merge(client, "doctors", [src], dst)
    assert await _one(raw, "SELECT COUNT(*) FROM encounters WHERE doctor_id = ?", dst) == 3
    assert await _one(raw, "SELECT COUNT(*) FROM extraction_corrections") == 1
    assert await _one(raw, "SELECT COUNT(*) FROM doctor_aliases WHERE alias = 'Dr A'") == 1

    # A child row changed after the merge must survive the document's trigger.
    late = await _insert(raw, "encounters", document_id=did, patient_id=pid, doctor_id=third)
    await _undo(client, "doctors", merge_id)
    assert await _one(raw, "SELECT doctor_id FROM encounters WHERE id = ?", late) == third
    await raw.execute("DELETE FROM encounters WHERE id = ?", (late,))
    await raw.commit()
    assert await _state(raw) == before


@pytest.mark.asyncio
async def test_facility_merge_is_restored_on_doctors_too(client, raw):
    src = await _insert(raw, "facilities", name="Lab A", slug="lab-a", canonical_display="Lab A")
    dst = await _insert(raw, "facilities", name="Lab T", slug="lab-t", canonical_display="Lab T")
    await _insert(raw, "doctors", name="Dr F", slug="dr-f", facility_id=src)
    await _document(raw, "undo-a", facility_id=src)
    before = await _state(raw)
    await _undo(client, "facilities", await _merge(client, "facilities", [src], dst))
    assert await _state(raw) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("used", [False, True])
async def test_created_target_is_removed_unless_used(client, raw, used):
    a, _ = await _lab(raw, "zz-a", "Zz A")
    b, _ = await _lab(raw, "zz-b", "Zz B")
    before = await _state(raw)
    merge_id = await _merge(
        client,
        "lab_tests",
        [a, b],
        new_target={"canonical_code": "zz-new", "canonical_display": "Zz New"},
    )
    new = await _one(raw, "SELECT id FROM norm_lab_tests WHERE canonical_display = 'Zz New'")
    if used:
        await _insert(raw, "norm_lab_test_aliases", norm_lab_test_id=new, alias="later")
    report = await _undo(client, "lab_tests", merge_id)
    assert report["target_removed"] is not used
    if not used:
        assert await _state(raw) == before


@pytest.mark.asyncio
async def test_chained_merges_are_undone_newest_first(client, raw):
    a, _ = await _lab(raw, "zz-a", "Zz A", "za1")
    b, _ = await _lab(raw, "zz-b", "Zz B", "zb1")
    c, _ = await _lab(raw, "zz-c", "Zz C")
    before = await _state(raw)
    first = await _merge(client, "lab_tests", [a], b)
    second = await _merge(client, "lab_tests", [b], c)

    assert "Undo that merge first" in (await _undo(client, "lab_tests", first, 409))["detail"]
    history = (await client.get(f"{BASE}/lab_tests/merges")).json()
    assert [bool(m["blocked_reason"]) for m in history] == [False, True]

    await _undo(client, "lab_tests", second)
    await _undo(client, "lab_tests", first)
    assert await _state(raw) == before


@pytest.mark.asyncio
async def test_nothing_changes_when_the_code_is_taken(client, raw):
    a, _ = await _lab(raw, "zz-a", "Zz A", "za1")
    b, _ = await _lab(raw, "zz-b", "Zz B", "zb1")
    t, _ = await _lab(raw, "zz-t", "Zz T")
    merge_id = await _merge(client, "lab_tests", [a, b], t)
    await _insert(raw, "norm_lab_tests", canonical_code="zz-b", canonical_display="Again")
    before = await _state(raw)
    assert "zz-b" in (await _undo(client, "lab_tests", merge_id, 409))["detail"]
    assert await _state(raw) == before


@pytest.mark.asyncio
async def test_deleted_target_blocks_the_undo(client, raw):
    a, _ = await _lab(raw, "zz-a", "Zz A")
    t, _ = await _lab(raw, "zz-t", "Zz T")
    merge_id = await _merge(client, "lab_tests", [a], t)
    assert (await client.delete(f"{BASE}/lab_tests/{t}")).status_code == 200
    assert "no longer exists" in (await _undo(client, "lab_tests", merge_id, 409))["detail"]


@pytest.mark.asyncio
async def test_undo_needs_the_merge_role_and_patient_access(client, raw, make_user_client):
    a, (result, _) = await _lab(raw, "zz-a", "Zz A", slug="undo-a", results=2)
    t, _ = await _lab(raw, "zz-t", "Zz T", slug="undo-a")
    pid = await _one(raw, "SELECT id FROM patients WHERE slug = 'undo-a'")
    merge_id = await _merge(client, "lab_tests", [a], t)

    viewer, _ = await make_user_client("undo-v", role="viewer", patient_grants={pid: "viewer"})
    assert (await viewer.get(f"{BASE}/lab_tests/merges")).status_code == 403
    await _undo(viewer, "lab_tests", merge_id, 403)

    stranger, _ = await make_user_client("undo-s", role="editor")
    assert (await stranger.get(f"{BASE}/lab_tests/merges")).json() == []
    await _undo(stranger, "lab_tests", merge_id, 404)
    # The merge id of another type is not found either.
    await _undo(client, "doctors", merge_id, 404)

    editor, _ = await make_user_client("undo-e", role="editor", patient_grants={pid: "editor"})
    assert len((await editor.get(f"{BASE}/lab_tests/merges")).json()) == 1
    assert (await _undo(editor, "lab_tests", merge_id))["records_restored"] == 2


@pytest.mark.asyncio
async def test_report_hides_records_of_other_patients(client, raw, make_user_client):
    a, (result,) = await _lab(raw, "zz-a", "Zz A", slug="undo-secret")
    t, _ = await _lab(raw, "zz-t", "Zz T", slug="undo-secret")
    editor, _ = await make_user_client("undo-own", role="editor")
    merge_id = await _merge(editor, "lab_tests", [a], t)
    await raw.execute("UPDATE lab_results SET norm_lab_test_id = NULL WHERE id = ?", (result,))
    await raw.commit()
    report = await _undo(editor, "lab_tests", merge_id)
    assert (report["skipped"], report["skipped_hidden"]) == ([], 1)


@pytest.mark.asyncio
async def test_single_merge_endpoint_is_recorded(client, raw):
    a, _ = await _lab(raw, "zz-a", "Zz A")
    t, _ = await _lab(raw, "zz-t", "Zz T")
    before = await _state(raw)
    resp = await client.post(f"{BASE}/lab_tests/merge", json={"source_id": a, "target_id": t})
    await _undo(client, "lab_tests", resp.json()["merge_id"])
    assert await _state(raw) == before


async def _event_with(db, kind):
    """Two entries of ``kind``; the first one is used by a medical event."""
    table, col = {
        "diagnoses": ("norm_diagnoses", "norm_diagnosis_id"),
        "specialties": ("norm_specialties", "norm_specialty_id"),
    }[kind]
    src, dst = [
        await _insert(db, table, canonical_code=f"zz-{n}", canonical_display=f"Zz {n}")
        for n in ("a", "t")
    ]
    pid, _ = await _document(db, "undo-a")
    event = await _insert(
        db, "medical_events", patient_id=pid, title="Event", event_type="diagnosis", **{col: src}
    )
    return src, dst, f"SELECT {col} FROM medical_events WHERE id = {event}"


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["diagnoses", "specialties"])
async def test_medical_events_follow_the_merge_and_the_undo(client, raw, kind):
    src, dst, link = await _event_with(raw, kind)
    before = await _state(raw)
    merge_id = await _merge(client, kind, [src], dst)
    assert await _one(raw, link) == dst
    await _undo(client, kind, merge_id)
    assert await _one(raw, link) == src
    assert await _state(raw) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["diagnoses", "specialties"])
async def test_deleting_an_entry_used_by_a_medical_event(client, raw, kind):
    src, _, link = await _event_with(raw, kind)
    assert (await client.delete(f"{BASE}/{kind}/{src}")).status_code == 200
    assert await _one(raw, link) is None
    assert await _one(raw, "SELECT COUNT(*) FROM medical_events") == 1


@pytest.mark.asyncio
async def test_undo_leaves_a_medical_event_changed_since_the_merge(client, raw):
    src, dst, link = await _event_with(raw, "diagnoses")
    merge_id = await _merge(client, "diagnoses", [src], dst)
    await raw.execute("UPDATE medical_events SET norm_diagnosis_id = NULL")
    await raw.commit()
    report = await _undo(client, "diagnoses", merge_id)
    assert await _one(raw, link) is None
    assert [(s["table"], s["label"]) for s in report["skipped"]] == [("medical_events", "Event")]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", sorted(NORM_TABLES))
async def test_every_foreign_key_to_an_entry_is_known_to_the_merge(client, raw, kind):
    spec = NORM_TABLES[kind]
    cursor = await raw.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    found = set()
    for (table,) in await cursor.fetchall():
        for fk in await (await raw.execute(f"PRAGMA foreign_key_list({table})")).fetchall():
            if fk[2] == spec["main"] and table != spec["aliases"]:
                found.add((table, fk[3]))
    assert found == {(r["table"], r["col"]) for r in spec["ref_tables"]}
