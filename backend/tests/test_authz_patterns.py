"""Regression tests for the core access-control patterns (audit 2026-12-03).

Each test reproduces one finding of the security audit against the real
routes / helpers and pins the fixed behaviour:

  H1  vault ``..`` path-scope bypass (tree / delete / move)
  H2  ``delete_doc`` rmtree via ``original_filename`` + upload ``file_path``
  H3  ``relink`` / ``find-candidates`` reaching other patients' files
  H4  ``move`` of a NULL-patient document without a source check
  H5  DICOM tag values turned into vault paths
  H6  imaging: NULL-patient studies unchecked, mutations without write role
  H7  chat LLM-to-SQL guard (cross-patient rows, ``users`` table)
  M4  patient auto-assign / prompt context / few-shot not scoped
  M6  ``event_id`` and edit-with-ai patient not validated
  M8  sessions survive password / role changes
  M9  no rate limit on ``/api/chat``, no SQL statement timeout
  M10 upload writes before the access check, duplicate existence oracle
  plus viewer writes on events and document links.

Common fixture: patient A (``alice-test``) and patient B (``bob-secret``);
non-admin users get explicit grants on A only.
"""

from __future__ import annotations

import hashlib
import time
import warnings
from pathlib import Path

import aiosqlite
import pytest

PDF_BYTES = b"%PDF-1.4\n% test document\n"


# ── helpers ────────────────────────────────────────────────────────────


async def _exec(db_path, sql, params=()):
    async with aiosqlite.connect(db_path) as conn:
        await conn.execute("PRAGMA foreign_keys=ON")
        cur = await conn.execute(sql, params)
        await conn.commit()
        return cur.lastrowid


async def _fetchone(db_path, sql, params=()):
    async with aiosqlite.connect(db_path) as conn:
        cur = await conn.execute(sql, params)
        return await cur.fetchone()


async def _seed_patients(db_path):
    a = await _exec(
        db_path, "INSERT INTO patients (slug, display_name) VALUES ('alice-test', 'Alice Test')"
    )
    b = await _exec(
        db_path, "INSERT INTO patients (slug, display_name) VALUES ('bob-secret', 'Bob Secret')"
    )
    return a, b


async def _insert_doc(
    db_path,
    *,
    patient_id,
    uploader,
    file_path="patients/x/missing.pdf",
    name="doc.pdf",
    summary=None,
    status="done",
    event_id=None,
):
    return await _exec(
        db_path,
        """INSERT INTO documents
           (patient_id, uploaded_by_user_id, file_path, original_filename, status,
            summary_en, event_id)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (patient_id, uploader, file_path, name, status, summary, event_id),
    )


async def _insert_event(db_path, patient_id, title):
    return await _exec(
        db_path,
        "INSERT INTO medical_events (patient_id, title, event_type) VALUES (?, ?, 'diagnosis')",
        (patient_id, title),
    )


def _plant(vault: Path, rel: str, data: bytes = PDF_BYTES) -> Path:
    p = vault / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)
    return p


@pytest.fixture
def _pdf_mime(monkeypatch):
    """libmagic segfaults on some Windows setups; the MIME sniff is not
    under test here."""
    from asclepius.documents import upload_routes

    calls: list[str] = []

    def fake(path):
        calls.append(str(path))
        return "application/pdf"

    monkeypatch.setattr(upload_routes, "_detect_mime", fake)
    return calls


# ── H1: vault path-scope bypass ────────────────────────────────────────


@pytest.mark.asyncio
async def test_h1_vault_tree_dotdot_cannot_reach_other_patient(
    client, db_path, tmp_vault, make_user_client
):
    a, _b = await _seed_patients(db_path)
    attacker, uid = await make_user_client("att1", role="viewer", patient_grants={a: "viewer"})
    (tmp_vault / "inbox" / f"user-{uid}").mkdir(parents=True)
    _plant(tmp_vault, "patients/bob-secret/2024/bob-hiv-result.pdf")

    direct = await attacker.get("/api/vault/tree", params={"path": "patients/bob-secret"})
    assert direct.status_code == 403

    for path in (
        f"inbox/user-{uid}/../../patients/bob-secret",
        f"inbox/user-{uid}/../..",
    ):
        resp = await attacker.get("/api/vault/tree", params={"path": path})
        assert resp.status_code in (400, 403), (path, resp.status_code, resp.text)
        assert "bob-hiv-result" not in resp.text

    # Own inbox still browsable.
    own = await attacker.get("/api/vault/tree", params={"path": f"inbox/user-{uid}"})
    assert own.status_code == 200


@pytest.mark.asyncio
async def test_h1_vault_delete_dotdot_cannot_delete_other_patient_file(
    client, db_path, tmp_vault, make_user_client
):
    a, _b = await _seed_patients(db_path)
    attacker, uid = await make_user_client("att2", role="viewer", patient_grants={a: "viewer"})
    (tmp_vault / "inbox" / f"user-{uid}").mkdir(parents=True)
    victim = _plant(tmp_vault, "patients/bob-secret/2024/bob-hiv-result.pdf")

    resp = await attacker.delete(
        "/api/vault/file",
        params={"path": f"inbox/user-{uid}/../../patients/bob-secret/2024/bob-hiv-result.pdf"},
    )
    assert resp.status_code in (400, 403)
    assert victim.exists()


@pytest.mark.asyncio
async def test_h1_vault_move_dotdot_cannot_pull_other_patient_file(
    client, db_path, tmp_vault, make_user_client
):
    a, _b = await _seed_patients(db_path)
    attacker, uid = await make_user_client("att3", role="editor", patient_grants={a: "owner"})
    (tmp_vault / "inbox" / f"user-{uid}").mkdir(parents=True)
    victim = _plant(tmp_vault, "patients/bob-secret/2024/bob-hiv-result.pdf")

    resp = await attacker.post(
        "/api/vault/move",
        json={
            "from_path": f"inbox/user-{uid}/../../patients/bob-secret/2024/bob-hiv-result.pdf",
            "to_path": f"inbox/user-{uid}/stolen.pdf",
        },
    )
    assert resp.status_code in (400, 403)
    assert victim.exists()
    assert not (tmp_vault / "inbox" / f"user-{uid}" / "stolen.pdf").exists()


# ── H2: delete via original_filename, upload file_path ─────────────────


@pytest.mark.asyncio
async def test_h2_patch_rejects_path_like_original_filename(client, db_path):
    a, _ = await _seed_patients(db_path)
    doc = await _insert_doc(db_path, patient_id=a, uploader=1)
    for bad in ("..", "../x.pdf", "a/b.pdf", "a\\b.pdf"):
        resp = await client.patch(f"/api/documents/{doc}", json={"original_filename": bad})
        assert resp.status_code == 422, (bad, resp.status_code)
    ok = await client.patch(f"/api/documents/{doc}", json={"original_filename": "report.pdf"})
    assert ok.status_code == 200


@pytest.mark.asyncio
async def test_h2_delete_never_rmtrees_via_original_filename(client, db_path, tmp_vault):
    a, _ = await _seed_patients(db_path)
    keep_inbox = _plant(tmp_vault, "inbox/user-9/other-upload.pdf")
    keep_patient = _plant(tmp_vault, "patients/bob-secret/2024/bob.pdf")
    # Legacy row: recorded path missing on disk, original_filename planted
    # as ``..`` before validation existed.
    doc = await _insert_doc(
        db_path, patient_id=a, uploader=1, file_path="inbox/user-1/gone.pdf", name=".."
    )
    resp = await client.delete(f"/api/documents/{doc}")
    assert resp.status_code == 200
    assert keep_inbox.exists()
    assert keep_patient.exists()
    assert (tmp_vault / "inbox").is_dir()


@pytest.mark.asyncio
async def test_h2_upload_records_the_real_file_path(client, db_path, tmp_vault, _pdf_mime):
    a, _ = await _seed_patients(db_path)
    resp = await client.post(
        "/api/documents/upload",
        params={"patient_id": a},
        files={"file": ("scan.pdf", PDF_BYTES + b"h2", "application/pdf")},
    )
    assert resp.status_code == 201, resp.text
    row = await _fetchone(
        db_path, "SELECT file_path FROM documents WHERE original_filename = 'scan.pdf'"
    )
    assert row is not None
    assert row[0] == "inbox/alice-test/scan.pdf"
    assert (tmp_vault / row[0]).is_file()


# ── H3: relink / find-candidates ───────────────────────────────────────


@pytest.mark.asyncio
async def test_h3_relink_to_other_patient_file_is_rejected(
    client, db_path, tmp_vault, make_user_client
):
    a, _ = await _seed_patients(db_path)
    editor, uid = await make_user_client("ed3", role="editor", patient_grants={a: "editor"})
    _plant(tmp_vault, "patients/bob-secret/2024/bob-hiv-result.pdf")
    doc = await _insert_doc(
        db_path, patient_id=a, uploader=uid, file_path="patients/alice-test/2024/mine.pdf"
    )

    resp = await editor.post(
        f"/api/documents/{doc}/relink",
        json={"vault_path": "patients/bob-secret/2024/bob-hiv-result.pdf"},
    )
    assert resp.status_code == 403
    row = await _fetchone(db_path, "SELECT file_path FROM documents WHERE id = ?", (doc,))
    assert row[0] == "patients/alice-test/2024/mine.pdf"

    # Relinking inside the document's own patient folder still works.
    _plant(tmp_vault, "patients/alice-test/2024/moved.pdf")
    ok = await editor.post(
        f"/api/documents/{doc}/relink",
        json={"vault_path": "patients/alice-test/2024/moved.pdf"},
    )
    assert ok.status_code == 200
    assert ok.json()["file_path"] == "patients/alice-test/2024/moved.pdf"


@pytest.mark.asyncio
async def test_h3_find_candidates_hides_other_patients(
    client, db_path, tmp_vault, make_user_client
):
    a, _ = await _seed_patients(db_path)
    editor, uid = await make_user_client("ed3b", role="editor", patient_grants={a: "editor"})
    _plant(tmp_vault, "patients/bob-secret/2024/shared-name.pdf")
    _plant(tmp_vault, "patients/alice-test/2023/shared-name.pdf")
    doc = await _insert_doc(
        db_path,
        patient_id=a,
        uploader=uid,
        file_path="patients/alice-test/2024/shared-name.pdf",
        name="shared-name.pdf",
    )
    resp = await editor.get(f"/api/documents/{doc}/find-candidates")
    assert resp.status_code == 200
    cands = resp.json()["candidates"]
    assert "patients/alice-test/2023/shared-name.pdf" in cands
    assert not any("bob-secret" in c for c in cands)


# ── H4: move on NULL-patient documents ─────────────────────────────────


@pytest.mark.asyncio
async def test_h4_move_null_patient_doc_of_another_user_is_rejected(
    client, db_path, make_user_client
):
    a, _ = await _seed_patients(db_path)
    attacker, _uid = await make_user_client("att4", role="viewer", patient_grants={a: "viewer"})
    doc = await _insert_doc(db_path, patient_id=None, uploader=1, file_path="unclassified/x.pdf")

    resp = await attacker.post(f"/api/documents/{doc}/move", json={"patient_id": a})
    assert resp.status_code == 403
    row = await _fetchone(db_path, "SELECT patient_id FROM documents WHERE id = ?", (doc,))
    assert row[0] is None
    read = await attacker.get(f"/api/documents/{doc}")
    assert read.status_code == 403


@pytest.mark.asyncio
async def test_h4_move_needs_write_on_target(client, db_path, make_user_client):
    a, _ = await _seed_patients(db_path)
    viewer, uid = await make_user_client("att4b", role="viewer", patient_grants={a: "viewer"})
    own = await _insert_doc(db_path, patient_id=None, uploader=uid, file_path="unclassified/y.pdf")
    resp = await viewer.post(f"/api/documents/{own}/move", json={"patient_id": a})
    assert resp.status_code == 403

    editor, eid = await make_user_client("ed4", role="editor", patient_grants={a: "editor"})
    mine = await _insert_doc(db_path, patient_id=None, uploader=eid, file_path="unclassified/z.pdf")
    ok = await editor.post(f"/api/documents/{mine}/move", json={"patient_id": a})
    assert ok.status_code == 200
    assert ok.json()["patient_id"] == a


# ── H5: DICOM tags in vault paths ──────────────────────────────────────


def test_h5_study_base_path_rejects_traversal_components():
    from asclepius.pipeline.dicom_ingest import study_base_path

    path = study_base_path(
        patient_slug=None,
        study_date="../../..",
        institution="../../etc",
        modality="../../../../escape",
    )
    assert ".." not in path.split("/")
    assert "escape" not in path

    normal = study_base_path(
        patient_slug="alice-test", study_date="2024-03-01", institution="City MRI", modality="MR"
    )
    assert normal == "patients/alice-test/2024/2024-03-01_city-mri_MR"


@pytest.mark.asyncio
async def test_h5_crafted_dicom_cannot_write_outside_vault(db, tmp_path, tmp_vault):
    import pydicom  # noqa: F401
    from pydicom.dataset import Dataset, FileMetaDataset
    from pydicom.uid import ExplicitVRLittleEndian, generate_uid
    from types import SimpleNamespace

    from asclepius.pipeline.dicom_ingest import process_dicom

    meta = FileMetaDataset()
    meta.MediaStorageSOPClassUID = "1.2.840.10008.5.1.4.1.1.2"
    meta.MediaStorageSOPInstanceUID = generate_uid()
    meta.TransferSyntaxUID = ExplicitVRLittleEndian
    ds = Dataset()
    ds.file_meta = meta
    ds.Modality = "../../../../../escape"
    ds.StudyDate = "../../../"
    ds.PatientName = "Nobody^Here"
    ds.StudyInstanceUID = generate_uid()
    ds.SeriesInstanceUID = generate_uid()
    ds.SeriesNumber = 1
    inbox = tmp_vault / "inbox" / "user-1"
    inbox.mkdir(parents=True)
    frame = inbox / "frame.dcm"
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")  # pydicom flags the invalid VR values
        ds.save_as(str(frame), enforce_file_format=True)

    config = SimpleNamespace(vault=SimpleNamespace(root_path=str(tmp_vault)))
    try:
        await process_dicom(str(frame), config, db)
    except Exception:
        pass  # a DB error after the copy is irrelevant; the write is the bug

    vault_resolved = tmp_vault.resolve()
    outside = [p for p in tmp_path.rglob("*.dcm") if vault_resolved not in p.resolve().parents]
    assert outside == []
    assert not (tmp_path / "escape").exists()


# ── H6: imaging studies ────────────────────────────────────────────────


async def _allow_null_patient_studies(db_path):
    """Older databases have a nullable ``imaging_studies.patient_id`` (the
    DICOM ingest writes NULL for unmatched studies); rebuild the table that
    way so the NULL-patient branch can be exercised."""
    async with aiosqlite.connect(db_path) as conn:
        cur = await conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='imaging_studies'"
        )
        ddl = (await cur.fetchone())[0]
        relaxed = ddl.replace(
            "patient_id INTEGER NOT NULL REFERENCES patients(id)",
            "patient_id INTEGER REFERENCES patients(id)",
        )
        assert relaxed != ddl
        await conn.execute("PRAGMA foreign_keys=OFF")
        await conn.execute("DROP TABLE imaging_studies")
        await conn.execute(relaxed)
        await conn.commit()


async def _insert_study(db_path, patient_id, document_id):
    return await _exec(
        db_path,
        """INSERT INTO imaging_studies (document_id, patient_id, modality, folder_path)
           VALUES (?, ?, 'CT', 'unclassified/2024/x')""",
        (document_id, patient_id),
    )


@pytest.mark.asyncio
async def test_h6_null_patient_study_denied_to_other_users(client, db_path, make_user_client):
    a, _ = await _seed_patients(db_path)
    await _allow_null_patient_studies(db_path)
    attacker, _uid = await make_user_client("att6", role="viewer", patient_grants={a: "viewer"})
    owner, oid = await make_user_client("own6", role="editor")
    doc = await _insert_doc(db_path, patient_id=None, uploader=oid, file_path="")
    study = await _insert_study(db_path, None, doc)

    assert (await attacker.get(f"/api/imaging/{study}")).status_code == 403
    assert (await attacker.get(f"/api/imaging/{study}/bundle-files")).status_code == 403
    # The uploader and admins keep access.
    assert (await owner.get(f"/api/imaging/{study}")).status_code == 200
    assert (await client.get(f"/api/imaging/{study}")).status_code == 200


@pytest.mark.asyncio
async def test_h6_viewer_cannot_mutate_study(client, db_path, make_user_client):
    a, _ = await _seed_patients(db_path)
    viewer, _uid = await make_user_client("view6", role="viewer", patient_grants={a: "viewer"})
    doc = await _insert_doc(db_path, patient_id=a, uploader=1, file_path="")
    study = await _insert_study(db_path, a, doc)

    assert (await viewer.get(f"/api/imaging/{study}")).status_code == 200
    resp = await viewer.patch(f"/api/imaging/{study}/metadata", json={"modality": "MR"})
    assert resp.status_code == 403
    other = await _insert_doc(db_path, patient_id=a, uploader=1, file_path="p/r.pdf")
    resp = await viewer.post(f"/api/imaging/{study}/links", json={"target_document_id": other})
    assert resp.status_code == 403
    resp = await viewer.delete(f"/api/imaging/{study}/report")
    assert resp.status_code == 403


# ── H7: chat SQL sandbox ───────────────────────────────────────────────


async def _seed_chat_db(db):
    await db.execute("INSERT INTO patients (slug, display_name) VALUES ('alice-test', 'Alice')")
    await db.execute("INSERT INTO patients (slug, display_name) VALUES ('bob-secret', 'Bob')")
    await db.execute(
        "INSERT INTO users (username, password_hash, display_name, role) "
        "VALUES ('victim', 'bcrypt-hash-secret', 'V', 'viewer')"
    )
    await db.execute(
        "INSERT INTO documents (patient_id, file_path, original_filename, summary_en, status) "
        "VALUES (1, 'a.pdf', 'a.pdf', 'Alice checkup', 'done')"
    )
    await db.execute(
        "INSERT INTO documents (patient_id, file_path, original_filename, summary_en, status) "
        "VALUES (2, 'b.pdf', 'b.pdf', 'Bob HIV POSITIVE', 'done')"
    )
    await db.commit()


async def _guarded(db, sql, pid, **kw):
    from asclepius.chat.provider_router import execute_safe_sql, sanitize_sql

    safe = sanitize_sql(sql, pid)
    if not safe:
        return None
    return await execute_safe_sql(db, safe, pid, **kw)


@pytest.mark.asyncio
async def test_h7_or_1_eq_1_stays_on_the_chat_patient(db):
    await _seed_chat_db(db)
    rows = await _guarded(
        db, "SELECT id, patient_id, summary_en FROM documents WHERE patient_id = 1 OR 1=1", 1
    )
    assert rows, "the patient's own rows should still come back"
    assert {r["patient_id"] for r in rows} == {1}
    assert not any("Bob" in (r["summary_en"] or "") for r in rows)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT username, password_hash, 'patient_id' AS p FROM \"users\"",
        "SELECT username, password_hash, 'patient_id' AS p FROM [users]",
        "SELECT d.id, u.password_hash, d.patient_id FROM documents d, users u",
        "SELECT session_id, 'patient_id' FROM sessions",
        "SELECT id, patient_id, summary_en FROM main.documents",
        "WITH documents AS (SELECT * FROM main.documents) "
        "SELECT id, patient_id, summary_en FROM documents",
        "SELECT name, sql, 'patient_id' FROM sqlite_master",
        "SELECT patient_id, summary_en FROM documents_fts JOIN main.documents d ON 1",
        "SELECT count(*) AS n, 'patient_id' FROM main.documents",
    ],
)
@pytest.mark.asyncio
async def test_h7_out_of_scope_tables_are_denied(db, sql):
    await _seed_chat_db(db)
    rows = await _guarded(db, sql, 1)
    if rows:
        flat = repr(rows)
        assert "bcrypt-hash-secret" not in flat
        assert "Bob HIV" not in flat
        pytest.fail(f"query was not denied: {rows!r}")


@pytest.mark.asyncio
async def test_h7_reference_tables_and_admin_scope(db):
    from asclepius.chat.provider_router import execute_safe_sql

    await _seed_chat_db(db)
    await db.execute("INSERT INTO facilities (slug, name) VALUES ('city', 'City Hospital')")
    await db.commit()
    rows = await execute_safe_sql(db, "SELECT name FROM facilities", 1)
    assert rows == [{"name": "City Hospital"}]

    # No patient: refused unless the caller is an admin.
    assert await execute_safe_sql(db, "SELECT id FROM documents", None) is None
    rows = await execute_safe_sql(db, "SELECT id FROM documents", None, allow_unscoped=True)
    assert {r["id"] for r in rows} == {1, 2}
    # Even unscoped, users/sessions stay unreadable.
    assert (
        await execute_safe_sql(db, "SELECT password_hash FROM users", None, allow_unscoped=True)
        is None
    )


@pytest.mark.asyncio
async def test_h7_sandbox_is_read_only(db):
    from asclepius.chat.provider_router import execute_safe_sql

    await _seed_chat_db(db)
    assert await execute_safe_sql(db, "DELETE FROM documents", 1) is None
    cur = await db.execute("SELECT COUNT(*) FROM documents")
    assert (await cur.fetchone())[0] == 2


@pytest.mark.asyncio
async def test_h7_sources_drop_foreign_document_ids(db):
    from asclepius.chat.message_builder import fetch_sources

    await _seed_chat_db(db)
    sources = await fetch_sources(db, [1, 2], 1)
    assert [s["id"] for s in sources] == [1]


# ── M9: statement timeout + chat rate limit ────────────────────────────


@pytest.mark.asyncio
async def test_m9_runaway_statement_is_aborted(db):
    from asclepius.chat.provider_router import execute_safe_sql

    await _seed_chat_db(db)
    sql = (
        "WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM c) "
        "SELECT count(*) AS n, 'patient_id' FROM c"
    )
    start = time.monotonic()
    result = await execute_safe_sql(db, sql, 1, timeout_seconds=0.3)
    assert result is None
    assert time.monotonic() - start < 10


class _FakeChatLLM:
    async def generate_sql(self, question, schema, context):
        return ""

    async def chat(self, messages, system):
        return "ok"


@pytest.mark.asyncio
async def test_m9_chat_is_rate_limited(client, db_path, make_user_client, monkeypatch):
    from asclepius.chat import rate_limit, routes

    a, _ = await _seed_patients(db_path)
    user, _uid = await make_user_client("chat9", role="viewer", patient_grants={a: "viewer"})
    monkeypatch.setattr(routes, "_build_general_llm_provider", lambda _cfg: _FakeChatLLM())
    statuses = []
    for _ in range(rate_limit.PER_MINUTE + 1):
        resp = await user.post("/api/chat", json={"patient_id": a, "message": "hi"})
        statuses.append(resp.status_code)
    assert statuses[:-1] == [200] * rate_limit.PER_MINUTE
    assert statuses[-1] == 429


# ── M4: LLM patient scoping ────────────────────────────────────────────


@pytest.mark.asyncio
async def test_m4_match_patient_is_scoped_and_escapes_wildcards(db):
    from asclepius.pipeline.entity_matching import _match_patient

    await db.execute(
        "INSERT INTO patients (slug, display_name) VALUES ('alice-test', 'Alice Test')"
    )
    await db.execute(
        "INSERT INTO patients (slug, display_name) VALUES ('bob-secret', 'Bob Secret')"
    )
    await db.commit()

    assert await _match_patient(db, "%") is None
    assert await _match_patient(db, "_") is None
    assert await _match_patient(db, "Bob Secret", {1}) is None
    assert await _match_patient(db, "Bob Secret", set()) is None
    assert await _match_patient(db, "Alice Test", {1}) == 1
    assert await _match_patient(db, "Bob Secret") == 2


@pytest.mark.asyncio
async def test_m4_extraction_context_and_few_shot_are_scoped(db):
    from asclepius.pipeline.extractor import build_extraction_context
    from asclepius.pipeline.few_shot import find_few_shot_examples

    await db.execute(
        "INSERT INTO patients (slug, display_name) VALUES ('alice-test', 'Alice Test')"
    )
    await db.execute(
        "INSERT INTO patients (slug, display_name) VALUES ('bob-secret', 'Bob Secret')"
    )
    cur = await db.execute(
        "INSERT INTO users (username, password_hash, display_name, role) "
        "VALUES ('fam', 'x', 'Fam', 'editor')"
    )
    uid = cur.lastrowid
    await db.execute(
        "INSERT INTO user_patient_access (user_id, patient_id, role) VALUES (?, 1, 'editor')",
        (uid,),
    )
    cur = await db.execute(
        "INSERT INTO documents (patient_id, uploaded_by_user_id, file_path, original_filename, "
        "status) VALUES (NULL, ?, 'inbox/user-x/new.pdf', 'new.pdf', 'pending')",
        (uid,),
    )
    new_doc = cur.lastrowid
    await db.execute(
        "INSERT INTO documents (patient_id, file_path, original_filename, status, ocr_text, "
        "raw_extraction) VALUES (2, 'b.pdf', 'b.pdf', 'done', 'BOB PRIVATE OCR', '{}')"
    )
    await db.commit()

    ctx = await build_extraction_context(db, new_doc)
    assert [p["slug"] for p in ctx["patient_list"]] == ["alice-test"]

    examples = await find_few_shot_examples(
        db, "BOB PRIVATE OCR", current_doc_id=new_doc, allowed_patient_ids=ctx["patient_scope"]
    )
    assert not any("BOB PRIVATE" in (e.get("ocr_snippet") or "") for e in examples)


@pytest.mark.asyncio
async def test_m4_dicom_patient_name_does_not_file_into_foreign_chart(db, tmp_vault):
    from pydicom.dataset import Dataset, FileMetaDataset
    from pydicom.uid import ExplicitVRLittleEndian, generate_uid
    from types import SimpleNamespace

    from asclepius.pipeline.dicom_ingest import process_dicom

    await db.execute(
        "INSERT INTO patients (slug, display_name) VALUES ('alice-test', 'Alice Test')"
    )
    await db.execute(
        "INSERT INTO patients (slug, display_name) VALUES ('bob-secret', 'Bob Secret')"
    )
    cur = await db.execute(
        "INSERT INTO users (username, password_hash, display_name, role) "
        "VALUES ('fam2', 'x', 'Fam', 'editor')"
    )
    uid = cur.lastrowid
    await db.execute(
        "INSERT INTO user_patient_access (user_id, patient_id, role) VALUES (?, 1, 'editor')",
        (uid,),
    )
    await db.commit()

    meta = FileMetaDataset()
    meta.MediaStorageSOPClassUID = "1.2.840.10008.5.1.4.1.1.2"
    meta.MediaStorageSOPInstanceUID = generate_uid()
    meta.TransferSyntaxUID = ExplicitVRLittleEndian
    ds = Dataset()
    ds.file_meta = meta
    ds.Modality = "CT"
    ds.StudyDate = "20240301"
    ds.PatientName = "Secret^Bob"
    ds.StudyInstanceUID = generate_uid()
    ds.SeriesInstanceUID = generate_uid()
    ds.SeriesNumber = 1
    inbox = tmp_vault / "inbox" / f"user-{uid}"
    inbox.mkdir(parents=True)
    frame = inbox / "frame.dcm"
    ds.save_as(str(frame), enforce_file_format=True)
    (inbox / "frame.dcm.user_hint").write_text(str(uid))

    config = SimpleNamespace(vault=SimpleNamespace(root_path=str(tmp_vault)))
    try:
        await process_dicom(str(frame), config, db)
    except Exception:
        # Fresh schemas reject NULL-patient studies; what matters is that
        # nothing was filed under Bob.
        pass
    assert not (tmp_vault / "patients" / "bob-secret").exists()
    cur = await db.execute("SELECT COUNT(*) FROM documents WHERE patient_id = 2")
    assert (await cur.fetchone())[0] == 0


# ── M6: event_id + edit-with-ai ────────────────────────────────────────


@pytest.mark.asyncio
async def test_m6_patch_event_of_other_patient_rejected(client, db_path, make_user_client):
    a, b = await _seed_patients(db_path)
    ev_b = await _insert_event(db_path, b, "Bob oncology")
    ev_a = await _insert_event(db_path, a, "Alice flu")
    editor, uid = await make_user_client("ed6", role="editor", patient_grants={a: "editor"})
    doc = await _insert_doc(db_path, patient_id=a, uploader=uid)

    resp = await editor.patch(f"/api/documents/{doc}", json={"event_id": ev_b})
    assert resp.status_code == 400
    listing = await editor.get("/api/documents")
    assert "Bob oncology" not in listing.text

    ok = await editor.patch(f"/api/documents/{doc}", json={"event_id": ev_a})
    assert ok.status_code == 200


@pytest.mark.asyncio
async def test_m6_upload_with_foreign_event_rejected(
    client, db_path, tmp_vault, make_user_client, _pdf_mime
):
    a, b = await _seed_patients(db_path)
    ev_b = await _insert_event(db_path, b, "Bob oncology")
    editor, _uid = await make_user_client("ed6b", role="editor", patient_grants={a: "editor"})
    resp = await editor.post(
        "/api/documents/upload",
        params={"patient_id": a, "event_id": ev_b},
        files={"file": ("e.pdf", PDF_BYTES + b"m6", "application/pdf")},
    )
    assert resp.status_code == 400
    assert not any((tmp_vault / "inbox").rglob("e.pdf"))


class _FakeEditLLM:
    async def _generate(self, prompt, **_kw):
        self.prompt = prompt
        return '{"patient_name": "Bob Secret"}'

    def _parse_json(self, text):
        import json

        return json.loads(text)


@pytest.mark.asyncio
async def test_m6_edit_with_ai_cannot_reassign_to_foreign_patient(
    client, db_path, make_user_client, monkeypatch
):
    from asclepius.pipeline import provider_factory

    a, _b = await _seed_patients(db_path)
    editor, uid = await make_user_client("ed6c", role="editor", patient_grants={a: "editor"})
    doc = await _insert_doc(db_path, patient_id=a, uploader=uid)
    llm = _FakeEditLLM()
    monkeypatch.setattr(provider_factory, "_build_general_llm_provider", lambda _cfg: llm)

    resp = await editor.post(
        f"/api/documents/{doc}/edit-with-ai", json={"instruction": "patient is Bob Secret"}
    )
    assert resp.status_code in (200, 403)
    row = await _fetchone(db_path, "SELECT patient_id FROM documents WHERE id = ?", (doc,))
    assert row[0] == a
    assert "Bob Secret" not in llm.prompt.split("User instruction")[0]


# ── M8: sessions revoked on password / role change ─────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [{"password": "new-password-123"}, {"role": "viewer"}])
async def test_m8_password_or_role_change_revokes_sessions(client, make_user_client, change):
    user, uid = await make_user_client("m8user", role="editor")
    assert (await user.get("/api/auth/me")).status_code == 200

    resp = await client.patch(f"/api/settings/users/{uid}", json=change)
    assert resp.status_code == 200
    assert (await user.get("/api/auth/me")).status_code == 401
    # The admin who made the change stays logged in.
    assert (await client.get("/api/auth/me")).status_code == 200


@pytest.mark.asyncio
async def test_m8_display_name_change_keeps_sessions(client, make_user_client):
    user, uid = await make_user_client("m8keep", role="editor")
    resp = await client.patch(f"/api/settings/users/{uid}", json={"display_name": "New"})
    assert resp.status_code == 200
    assert (await user.get("/api/auth/me")).status_code == 200


# ── M10: upload access check first, duplicate oracle ───────────────────


@pytest.mark.asyncio
async def test_m10_upload_to_forbidden_patient_writes_nothing(
    client, db_path, tmp_vault, make_user_client, _pdf_mime
):
    a, _b = await _seed_patients(db_path)
    attacker, _uid = await make_user_client("att10", role="editor", patient_grants={a: "editor"})
    resp = await attacker.post(
        "/api/documents/upload",
        params={"patient_id": 2},
        files={"file": ("x.pdf", PDF_BYTES + b"m10", "application/pdf")},
    )
    assert resp.status_code == 403
    assert _pdf_mime == [], "file content was processed before the access check"
    assert not (tmp_vault / "inbox" / "bob-secret").exists()


@pytest.mark.asyncio
async def test_m10_viewer_cannot_upload_into_chart(
    client, db_path, tmp_vault, make_user_client, _pdf_mime
):
    a, _b = await _seed_patients(db_path)
    viewer, _uid = await make_user_client("view10", role="viewer", patient_grants={a: "viewer"})
    resp = await viewer.post(
        "/api/documents/upload",
        params={"patient_id": a},
        files={"file": ("v.pdf", PDF_BYTES + b"view", "application/pdf")},
    )
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_m10_duplicate_response_is_generic_without_access(
    client, db_path, make_user_client, _pdf_mime
):
    _a, b = await _seed_patients(db_path)
    content = PDF_BYTES + b"bob-only"
    digest = hashlib.sha256(content).hexdigest()
    bob_doc = await _exec(
        db_path,
        "INSERT INTO documents (patient_id, uploaded_by_user_id, file_path, original_filename, "
        "file_hash, status) VALUES (?, 1, 'patients/bob-secret/hiv.pdf', 'bob-hiv.pdf', ?, 'done')",
        (b, digest),
    )
    outsider, _uid = await make_user_client("out10", role="editor")
    resp = await outsider.post(
        "/api/documents/upload", files={"file": ("same.pdf", content, "application/pdf")}
    )
    assert resp.status_code == 201
    body = resp.json()
    assert body["status"] == "duplicate"
    assert "existing_document_id" not in body
    assert "bob-hiv" not in resp.text

    # The admin (who can open the existing record) still gets the pointer.
    resp = await client.post(
        "/api/documents/upload", files={"file": ("same.pdf", content, "application/pdf")}
    )
    assert resp.json().get("existing_document_id") == bob_doc


# ── viewer-write gaps: events and document links ───────────────────────


@pytest.mark.asyncio
async def test_viewer_cannot_write_events(client, db_path, make_user_client):
    a, _ = await _seed_patients(db_path)
    ev = await _insert_event(db_path, a, "Flu")
    doc = await _insert_doc(db_path, patient_id=a, uploader=1)
    viewer, _uid = await make_user_client("view11", role="viewer", patient_grants={a: "viewer"})

    resp = await viewer.post(
        "/api/events", json={"patient_id": a, "title": "x", "event_type": "symptom"}
    )
    assert resp.status_code == 403
    assert (await viewer.patch(f"/api/events/{ev}", json={"title": "y"})).status_code == 403
    resp = await viewer.post(f"/api/events/{ev}/link", json={"document_id": doc})
    assert resp.status_code == 403
    assert (await viewer.delete(f"/api/events/{ev}/link/{doc}")).status_code == 403
    # Reading is still allowed.
    assert (await viewer.get(f"/api/events/{ev}")).status_code == 200


@pytest.mark.asyncio
async def test_viewer_cannot_write_document_links(client, db_path, make_user_client):
    a, _ = await _seed_patients(db_path)
    d1 = await _insert_doc(db_path, patient_id=a, uploader=1)
    d2 = await _insert_doc(db_path, patient_id=a, uploader=1)
    link = await _exec(
        db_path,
        "INSERT INTO document_links (source_document_id, target_document_id, link_type) "
        "VALUES (?, ?, 'related')",
        (d1, d2),
    )
    viewer, _uid = await make_user_client("view12", role="viewer", patient_grants={a: "viewer"})

    resp = await viewer.post(
        f"/api/documents/{d2}/link", json={"target_document_id": d1, "link_type": "follow_up"}
    )
    assert resp.status_code == 403
    assert (await viewer.delete(f"/api/documents/{d1}/links/{link}")).status_code == 403
    assert (await viewer.get(f"/api/documents/{d1}/links")).status_code == 200
