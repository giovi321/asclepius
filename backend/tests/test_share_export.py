"""Share export (plan sections 3.2, 3.6 and 4.1).

Core builds ``export.sqlite`` and ``files/`` for the share container. These
tests prove the export holds only active shares and only allowlisted
columns: a canary string planted in every place that must stay in core
never appears in the bytes of anything the export directory holds.
"""

from __future__ import annotations

import asyncio
import os
import sqlite3
import time
from pathlib import Path

import pytest

from asclepius.share import export as share_export
from asclepius.share.allowlist import DOCTOR_CHILD_FIELDS, DOCTOR_DOC_FIELDS
from asclepius.share.paths import export_db_path, export_dir, export_files_dir, state_db_path
from asclepius.share.state import STATE_TABLES, ensure_state_schema

CANARIES = {
    "unshared_summary": "CANARY-UNSHARED-SUMMARY-7f3a",
    "other_patient_doc_summary": "CANARY-OTHER-PATIENT-DOC-1b2c",
    "unshared_filename": "CANARY-UNSHARED-FILENAME-5d6e.pdf",
    "ocr_text": "CANARY-SHARED-OCR-TEXT-9a8b",
    "ocr_text_en": "CANARY-SHARED-OCR-EN-2c3d",
    "insurance_company": "CANARY-INSURANCE-CO-4e5f",
    "insurance_policy": "CANARY-INSURANCE-POLICY-6a7b",
    "cost_currency": "CANARY-COST-CURRENCY-8c9d",
    "tags": "CANARY-TAGS-0e1f",
    "raw_extraction": "CANARY-RAW-EXTRACTION-2a3b",
    "error_message": "CANARY-ERROR-MESSAGE-4c5d",
    "specialty_original_unshared": "CANARY-SPECIALTY-UNSHARED-6e7f",
    "encounter_note": "CANARY-ENCOUNTER-NOTE-8a9b",
    "lot_number": "CANARY-LOT-NUMBER-0c1d",
    "section_ocr": "CANARY-SECTION-OCR-2e3f",
    "section_raw": "CANARY-SECTION-RAW-4a5b",
    "other_patient_name": "CANARY-OTHER-PATIENT-NAME-6c7d",
    "patient_slug": "canary-patient-slug-8e9f",
    "password_hash": "CANARY-PASSWORD-HASH-0a1b",
    "core_session_id": "CANARY-CORE-SESSION-ID-2c3d",
    "token_clear": "CANARY-TOKEN-CLEAR-4e5f",
    "manual_contact": "CANARY-MANUAL-CONTACT-6a7b",
    "admin_region_text": "CANARY-ADMIN-REGION-TEXT-8c9d",
    "admin_region_ocr": "CANARY-ADMIN-REGION-OCR-0e1f",
    "share_audit_detail": "CANARY-SHARE-AUDIT-DETAIL-2a3b",
    "revoked_label": "CANARY-REVOKED-SHARE-LABEL-4c5d",
    "expired_label": "CANARY-EXPIRED-SHARE-LABEL-6e7f",
    "other_prompt": "CANARY-OTHER-PROMPT-8a9b",
}

PDF_BYTES = (
    b"%PDF-1.4\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n"
    b"2 0 obj<</Type/Pages/Kids[3 0 R]/Count 1>>endobj\n"
    b"3 0 obj<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]>>endobj\n"
    b"trailer<</Root 1 0 R>>\n%%EOF\n"
)


def _iso(days: int) -> str:
    from datetime import datetime, timedelta

    return (datetime.utcnow() + timedelta(days=days)).isoformat(timespec="seconds")


def _write_vault_file(vault: Path, rel: str, data: bytes) -> str:
    path = vault / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return Path(rel).as_posix()


def _insert_doc(conn, patient_id, rel, filename, **extra) -> int:
    cols = {
        "patient_id": patient_id,
        "file_path": rel,
        "original_filename": filename,
        "doc_type": "lab_test",
        "status": "done",
    }
    cols.update(extra)
    names = ", ".join(cols)
    marks = ", ".join("?" for _ in cols)
    cur = conn.execute(f"INSERT INTO documents ({names}) VALUES ({marks})", tuple(cols.values()))
    return cur.lastrowid


def _insert_share(conn, *, patient_id, user_id, label, contact, delivery="manual", **extra) -> int:
    import secrets

    cols = {
        "token_hash": secrets.token_hex(32),
        "patient_id": patient_id,
        "created_by_user_id": user_id,
        "recipient_label": label,
        "recipient_contact": contact,
        "otp_delivery": delivery,
        "expires_at": _iso(7),
    }
    cols.update(extra)
    names = ", ".join(cols)
    marks = ", ".join("?" for _ in cols)
    cur = conn.execute(
        f"INSERT INTO document_shares ({names}) VALUES ({marks})", tuple(cols.values())
    )
    return cur.lastrowid


@pytest.fixture
async def core(db_path, tmp_vault):
    """Core DB with the canary fixture: two patients, three documents, one
    share of one document, canaries in every non-exported place."""
    from asclepius.db.init import initialize_database

    await initialize_database(db_path)
    c = CANARIES
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        user_id = conn.execute(
            "INSERT INTO users (username, password_hash, role) VALUES ('admin', ?, 'admin')",
            (c["password_hash"],),
        ).lastrowid
        conn.execute(
            "INSERT INTO sessions (session_id, user_id, expires_at) VALUES (?, ?, ?)",
            (c["core_session_id"], user_id, _iso(1)),
        )
        p1 = conn.execute(
            "INSERT INTO patients (slug, display_name) VALUES (?, 'Shared Patient')",
            (c["patient_slug"],),
        ).lastrowid
        p2 = conn.execute(
            "INSERT INTO patients (slug, display_name) VALUES ('other', ?)",
            (c["other_patient_name"],),
        ).lastrowid

        rel1 = _write_vault_file(tmp_vault, "patients/p1/2024/lab.pdf", PDF_BYTES)
        d1 = _insert_doc(
            conn,
            p1,
            rel1,
            "lab.pdf",
            summary_en="Shared summary",
            notes="Admin note for the doctor",
            event_date="2024-05-01",
            page_count=1,
            ocr_text=c["ocr_text"],
            ocr_text_en=c["ocr_text_en"],
            insurance_company=c["insurance_company"],
            insurance_policy=c["insurance_policy"],
            cost_currency=c["cost_currency"],
            tags=c["tags"],
            raw_extraction=c["raw_extraction"],
            error_message=c["error_message"],
            file_hash="hash-d1",
        )
        rel2 = _write_vault_file(tmp_vault, "patients/p1/2024/other.pdf", PDF_BYTES + b"2")
        d2 = _insert_doc(
            conn,
            p1,
            rel2,
            c["unshared_filename"],
            summary_en=c["unshared_summary"],
            specialty_original=c["specialty_original_unshared"],
            file_hash="hash-d2",
        )
        rel3 = _write_vault_file(tmp_vault, "patients/p2/2024/x.pdf", PDF_BYTES + b"3")
        d3 = _insert_doc(
            conn, p2, rel3, "x.pdf", summary_en=c["other_patient_doc_summary"], file_hash="h3"
        )

        conn.execute(
            "INSERT INTO encounters (document_id, patient_id, notes) VALUES (?, ?, ?)",
            (d1, p1, c["encounter_note"]),
        )
        conn.execute(
            """INSERT INTO vaccinations (document_id, patient_id, vaccine_name, lot_number)
               VALUES (?, ?, 'VaxName', ?)""",
            (d1, p1, c["lot_number"]),
        )
        conn.execute(
            """INSERT INTO lab_results (document_id, patient_id, test_name_original, value, unit)
               VALUES (?, ?, 'Hemoglobin', 13.5, 'g/dL')""",
            (d1, p1),
        )
        conn.execute(
            """INSERT INTO medications (document_id, patient_id, brand_name, dosage)
               VALUES (?, ?, 'Aspirin', '100 mg')""",
            (d1, p1),
        )
        conn.execute(
            """INSERT INTO document_sections
                  (document_id, section_index, page_start, page_end, section_type,
                   ocr_text, raw_extraction, summary_en)
               VALUES (?, 0, 1, 1, 'lab_results_page', ?, ?, 'Section summary')""",
            (d1, c["section_ocr"], c["section_raw"]),
        )
        # Link to an unshared document: must not be exported.
        conn.execute(
            """INSERT INTO document_links (source_document_id, target_document_id, link_type)
               VALUES (?, ?, 'related')""",
            (d1, d2),
        )

        s1 = _insert_share(
            conn,
            patient_id=p1,
            user_id=user_id,
            label="Dr. Shared",
            contact=c["manual_contact"],
            token_clear=c["token_clear"],
        )
        conn.execute(
            "INSERT INTO document_share_documents (share_id, document_id) VALUES (?, ?)",
            (s1, d1),
        )
        # Revoked and expired shares of the unshared documents.
        s_rev = _insert_share(
            conn,
            patient_id=p1,
            user_id=user_id,
            label=c["revoked_label"],
            contact="x",
            revoked_at=_iso(-1),
        )
        s_exp = _insert_share(
            conn,
            patient_id=p1,
            user_id=user_id,
            label=c["expired_label"],
            contact="x",
            expires_at=_iso(-1),
        )
        for sid in (s_rev, s_exp):
            conn.execute(
                "INSERT INTO document_share_documents (share_id, document_id) VALUES (?, ?)",
                (sid, d2),
            )

        conn.execute(
            """INSERT INTO region_translations
                  (document_id, page, bbox_x, bbox_y, bbox_w, bbox_h, ocr_text,
                   translated_text, share_id)
               VALUES (?, 1, 0, 0, 0.5, 0.5, ?, ?, NULL)""",
            (d1, c["admin_region_ocr"], c["admin_region_text"]),
        )
        conn.execute(
            """INSERT INTO document_share_audit (share_id, action, detail)
               VALUES (?, 'view_doc', ?)""",
            (s1, c["share_audit_detail"]),
        )
        conn.execute(
            "INSERT INTO custom_prompts (prompt_key, prompt_text) VALUES ('translation', ?)",
            ("Translate faithfully.",),
        )
        conn.execute(
            "INSERT INTO custom_prompts (prompt_key, prompt_text) VALUES ('chat_system', ?)",
            (c["other_prompt"],),
        )
        conn.commit()
    finally:
        conn.close()

    return {
        "db_path": db_path,
        "vault": tmp_vault,
        "user_id": user_id,
        "p1": p1,
        "p2": p2,
        "d1": d1,
        "d2": d2,
        "d3": d3,
        "s1": s1,
        "s_rev": s_rev,
        "s_exp": s_exp,
    }


async def _build(core) -> str:
    return await share_export.build_export(core["db_path"], vault_root=core["vault"])


def _rows(sql: str, params=()) -> list[tuple]:
    conn = sqlite3.connect(export_db_path().resolve().as_uri() + "?mode=ro", uri=True)
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def _columns(table: str) -> set[str]:
    return {r[1] for r in _rows(f"PRAGMA table_info({table})")}


def _core_exec(core, sql: str, params=()) -> None:
    conn = sqlite3.connect(core["db_path"])
    try:
        conn.execute(sql, params)
        conn.commit()
    finally:
        conn.close()


def _export_bytes() -> list[tuple[Path, bytes]]:
    return [(p, p.read_bytes()) for p in export_dir().rglob("*") if p.is_file()]


# ── Canary ───────────────────────────────────────────────────────────


async def test_canaries_never_reach_the_export(core):
    await _build(core)

    files = _export_bytes()
    names = {p.relative_to(export_dir()).as_posix() for p, _ in files}
    assert "export.sqlite" in names
    assert any(n.startswith("files/") for n in names)
    # No journal or temp leftovers next to the published DB.
    assert not any(n.endswith("-journal") or n.endswith(".tmp") for n in names), names

    for path, data in files:
        for key, canary in CANARIES.items():
            assert canary.encode() not in data, f"{key} leaked into {path.name}"
            assert canary.encode("utf-16-le") not in data, f"{key} leaked into {path.name}"

    # The exported content is there.
    assert _rows("SELECT id FROM shares") == [(core["s1"],)]
    assert _rows("SELECT id, summary_en FROM documents") == [(core["d1"], "Shared summary")]
    assert _rows("SELECT patient_display_name, recipient_contact FROM shares") == [
        ("Shared Patient", None)
    ]
    assert _rows("SELECT vaccine_name FROM vaccinations") == [("VaxName",)]
    assert _rows("SELECT document_id FROM document_links") == []
    meta = dict(_rows("SELECT key, value FROM meta"))
    assert set(meta) == set(share_export.META_KEYS)
    assert meta["translation_prompt"] == "Translate faithfully."
    assert meta["schema_version"] == str(share_export.EXPORT_SCHEMA_VERSION)


async def test_share_connection_reaches_only_export_and_state(core):
    """The connection every share route uses holds the state store and the
    export: no core table is reachable through it, the export is read-only,
    and every read-store answer for the shared document is canary-free."""
    import json

    from asclepius.share import read_store
    from asclepius.share.state import open_share_db

    await _build(core)
    async with open_share_db() as db:
        for table in (
            "users",
            "patients",
            "document_shares",
            "document_share_documents",
            "document_share_otps",
            "document_share_audit",
            "encounters",
            "custom_prompts",
            "audit_log",
            "imaging_studies",
        ):
            with pytest.raises(sqlite3.OperationalError):
                await db.execute(f"SELECT * FROM {table}")
        with pytest.raises(sqlite3.OperationalError):
            await db.execute("DELETE FROM ex.shares")

        s1, d1 = core["s1"], core["d1"]
        answers = [
            await read_store.get_share_by_id(db, s1),
            await read_store.share_documents(db, s1),
            await read_store.get_shared_document(db, s1, d1),
            [await read_store.get_child_rows(db, t, d1) for t in share_export.CHILD_TABLES],
            await read_store.get_sections(db, d1),
            await read_store.get_links(db, d1),
            await read_store.get_translation_prompt(db),
        ]
        for other in (core["d2"], core["d3"]):
            assert await read_store.get_shared_document(db, s1, other) is None
            assert await read_store.get_document_for_translate(db, other) is None
    blob = json.dumps(answers, default=str)
    for key, canary in CANARIES.items():
        assert canary not in blob, key


async def test_email_share_exports_recipient_contact(core):
    conn = sqlite3.connect(core["db_path"])
    try:
        sid = _insert_share(
            conn,
            patient_id=core["p1"],
            user_id=core["user_id"],
            label="Dr. Mail",
            contact="doctor@example.org",
            delivery="email",
        )
        conn.commit()
    finally:
        conn.close()
    await _build(core)
    assert _rows("SELECT recipient_contact, otp_delivery FROM shares WHERE id = ?", (sid,)) == [
        ("doctor@example.org", "email")
    ]


# ── Schema ───────────────────────────────────────────────────────────


async def test_export_schema_is_exactly_the_allowlist(core):
    await _build(core)

    tables = {
        r[0]
        for r in _rows("SELECT name FROM sqlite_master WHERE type = 'table'")
        if not r[0].startswith("sqlite_")
    }
    assert tables == {
        "meta",
        "shares",
        "share_documents",
        "documents",
        "lab_results",
        "medications",
        "vaccinations",
        "document_sections",
        "document_links",
    }
    assert tables == set(share_export.export_tables())

    assert _columns("documents") == set(DOCTOR_DOC_FIELDS) | {
        "sort_key",
        "has_file",
        "file_ref",
        "file_ext",
    }
    for table in ("lab_results", "medications", "vaccinations"):
        assert _columns(table) == set(DOCTOR_CHILD_FIELDS[table]) | {"document_id"}, table
    assert _columns("shares") == {
        "id",
        "token_hash",
        "patient_display_name",
        "recipient_label",
        "recipient_contact",
        "otp_delivery",
        "expires_at",
        "default_ocr_provider_id",
        "default_llm_provider_id",
    }
    assert _columns("share_documents") == {"share_id", "document_id"}
    assert _columns("meta") == {"key", "value"}
    assert _columns("document_sections") == {
        "id",
        "document_id",
        "section_index",
        "page_start",
        "page_end",
        "section_type",
        "summary_en",
    }
    assert _columns("document_links") == set(share_export.LINK_COLUMNS)
    for table, cols in share_export.export_tables().items():
        assert _columns(table) == set(cols), table


async def test_new_core_column_does_not_reach_the_export(core):
    _core_exec(core, "ALTER TABLE documents ADD COLUMN secret_new_field TEXT")
    _core_exec(core, "ALTER TABLE vaccinations ADD COLUMN secret_child_field TEXT")
    _core_exec(core, "UPDATE documents SET secret_new_field = 'CANARY-NEW-COLUMN-1a2b'")
    _core_exec(core, "UPDATE vaccinations SET secret_child_field = 'CANARY-NEW-CHILD-3c4d'")
    await _build(core)

    assert "secret_new_field" not in _columns("documents")
    assert "secret_child_field" not in _columns("vaccinations")
    for _, data in _export_bytes():
        assert b"CANARY-NEW-COLUMN-1a2b" not in data
        assert b"CANARY-NEW-CHILD-3c4d" not in data


# ── Share and document lifecycle ─────────────────────────────────────


async def test_revoked_and_expired_shares_are_dropped_with_their_files(core):
    # Make the second share active first, so its file is exported.
    _core_exec(core, "UPDATE document_shares SET revoked_at = NULL WHERE id = ?", (core["s_rev"],))
    await _build(core)
    assert {r[0] for r in _rows("SELECT id FROM shares")} == {core["s1"], core["s_rev"]}
    refs = dict(_rows("SELECT id, file_ref FROM documents"))
    d2_ref = refs[core["d2"]]
    assert d2_ref and (export_dir() / d2_ref).is_file()

    _core_exec(
        core,
        "UPDATE document_shares SET revoked_at = ? WHERE id = ?",
        (_iso(0), core["s_rev"]),
    )
    await _build(core)
    assert _rows("SELECT id FROM shares") == [(core["s1"],)]
    assert core["d2"] not in {r[0] for r in _rows("SELECT id FROM documents")}
    assert not (export_dir() / d2_ref).exists()
    assert {p.name for p in export_files_dir().iterdir()} == {Path(refs[core["d1"]]).name}

    # Expiry takes the share out the same way.
    _core_exec(
        core, "UPDATE document_shares SET expires_at = ? WHERE id = ?", (_iso(-1), core["s1"])
    )
    await _build(core)
    assert _rows("SELECT id FROM shares") == []
    assert _rows("SELECT id FROM documents") == []
    assert list(export_files_dir().iterdir()) == []


async def test_document_moved_to_another_patient_is_dropped(core):
    await _build(core)
    old_ref = _rows("SELECT file_ref FROM documents WHERE id = ?", (core["d1"],))[0][0]
    _core_exec(core, "UPDATE documents SET patient_id = ? WHERE id = ?", (core["p2"], core["d1"]))
    await _build(core)
    assert _rows("SELECT id FROM shares") == [(core["s1"],)]
    assert _rows("SELECT * FROM share_documents") == []
    assert _rows("SELECT id FROM documents") == []
    assert _rows("SELECT * FROM vaccinations") == []
    assert not (export_dir() / old_ref).exists()


async def test_file_fields(core):
    vault = core["vault"]
    conn = sqlite3.connect(core["db_path"])
    try:
        rel_docx = _write_vault_file(vault, "patients/p1/2024/letter.docx", b"PK\x03\x04docx")
        d_docx = _insert_doc(conn, core["p1"], rel_docx, "letter.docx", file_hash="hdocx")
        d_missing = _insert_doc(
            conn, core["p1"], "patients/p1/2024/gone.pdf", "gone.pdf", file_hash="hgone"
        )
        rel_png = _write_vault_file(vault, "patients/p1/2024/scan.PNG", b"\x89PNG\r\n\x1a\nfake")
        d_png = _insert_doc(conn, core["p1"], rel_png, "scan.PNG", file_hash="hpng")
        for d in (d_docx, d_missing, d_png):
            conn.execute(
                "INSERT INTO document_share_documents (share_id, document_id) VALUES (?, ?)",
                (core["s1"], d),
            )
        conn.commit()
    finally:
        conn.close()

    await _build(core)
    rows = {r[0]: r[1:] for r in _rows("SELECT id, has_file, file_ref, file_ext FROM documents")}
    assert rows[d_docx] == (1, None, ".docx")
    assert rows[d_missing] == (0, None, ".pdf")
    has_file, ref, ext = rows[d_png]
    assert (has_file, ext) == (1, ".png")
    import hashlib

    sha = hashlib.sha256(b"\x89PNG\r\n\x1a\nfake").hexdigest()
    assert ref == f"files/{d_png}-{sha[:12]}.png"
    assert (export_dir() / ref).read_bytes() == b"\x89PNG\r\n\x1a\nfake"
    has_file, ref, ext = rows[core["d1"]]
    assert (has_file, ext) == (1, ".pdf")
    assert (export_dir() / ref).read_bytes() == PDF_BYTES
    # Only watermarkable files are copied.
    assert len(list(export_files_dir().iterdir())) == 2


async def test_unchanged_build_is_a_noop(core, monkeypatch):
    digest1 = await _build(core)
    st1 = os.stat(export_db_path())
    calls = []
    real = share_export._sha256_file
    monkeypatch.setattr(share_export, "_sha256_file", lambda p: calls.append(p) or real(p))
    time.sleep(0.05)
    digest2 = await _build(core)
    st2 = os.stat(export_db_path())
    assert digest2 == digest1 == share_export.published_digest()
    assert (st2.st_ino, st2.st_mtime_ns, st2.st_size) == (st1.st_ino, st1.st_mtime_ns, st1.st_size)
    # Unchanged files are not hashed again.
    assert calls == []


async def test_content_change_republishes(core):
    digest1 = await _build(core)
    version1 = dict(_rows("SELECT key, value FROM meta"))["export_version"]
    _core_exec(core, "UPDATE documents SET summary_en = 'Edited' WHERE id = ?", (core["d1"],))
    digest2 = await _build(core)
    assert digest2 != digest1
    assert _rows("SELECT summary_en FROM documents") == [("Edited",)]
    assert int(dict(_rows("SELECT key, value FROM meta"))["export_version"]) == int(version1) + 1


async def test_changed_file_bytes_get_a_new_file_ref(core):
    await _build(core)
    old_ref = _rows("SELECT file_ref FROM documents WHERE id = ?", (core["d1"],))[0][0]
    (core["vault"] / "patients/p1/2024/lab.pdf").write_bytes(PDF_BYTES + b"% rotated\n")
    await _build(core)
    new_ref = _rows("SELECT file_ref FROM documents WHERE id = ?", (core["d1"],))[0][0]
    assert new_ref != old_ref
    assert (export_dir() / new_ref).read_bytes() == PDF_BYTES + b"% rotated\n"
    assert not (export_dir() / old_ref).exists()


async def test_link_exported_when_both_ends_are_exported(core):
    _core_exec(
        core,
        "INSERT INTO document_share_documents (share_id, document_id) VALUES (?, ?)",
        (core["s1"], core["d2"]),
    )
    await _build(core)
    rows = _rows("SELECT document_id, source_document_id, target_document_id FROM document_links")
    assert sorted(rows) == sorted(
        [
            (core["d1"], core["d1"], core["d2"]),
            (core["d2"], core["d1"], core["d2"]),
        ]
    )


async def test_remove_export(core):
    await _build(core)
    assert export_db_path().is_file()
    share_export.remove_export()
    assert not export_db_path().exists()
    assert share_export.published_digest() is None
    # The next build publishes again.
    await _build(core)
    assert export_db_path().is_file()


async def test_concurrent_builds_are_serialized(core):
    digests = await asyncio.gather(*(_build(core) for _ in range(4)))
    assert len(set(digests)) == 1
    assert share_export._BUILD_LOCK.locked() is False


# ── State schema ─────────────────────────────────────────────────────


async def test_state_schema_is_idempotent(tmp_path):
    await ensure_state_schema()
    await ensure_state_schema()
    path = state_db_path()
    assert path.is_file()
    conn = sqlite3.connect(path)
    try:
        tables = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
            if not r[0].startswith("sqlite_")
        }
        mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        session_cols = {r[1] for r in conn.execute("PRAGMA table_info(sessions)")}
    finally:
        conn.close()
    assert tables == set(STATE_TABLES)
    assert mode == "wal"
    assert session_cols == {
        "id",
        "share_id",
        "expires_at",
        "revoked_at",
        "last_seen_at",
        "client_ip",
        "user_agent",
        "created_at",
    }


# ── Lifespan ─────────────────────────────────────────────────────────


def test_core_lifespan_builds_the_export(share_app, monkeypatch):
    from fastapi.testclient import TestClient

    monkeypatch.delenv("ASCLEPIUS_MODE", raising=False)
    monkeypatch.setattr(share_export, "RECONCILE_INTERVAL_SECONDS", 0.05)
    app, _vault, _db_path = share_app
    with TestClient(app):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not export_db_path().is_file():
            time.sleep(0.05)
        assert export_db_path().is_file()
        assert state_db_path().is_file()
        assert _rows("SELECT id FROM shares") == []
