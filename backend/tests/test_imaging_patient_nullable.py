"""``imaging_studies.patient_id`` is nullable: an unclassified DICOM study
(no patient match) is stored with ``patient_id`` NULL.

Fresh installs get it from schema.sql; databases created from the old
NOT NULL schema are rebuilt once by ``imaging_patient_nullable_v1``.
"""

from __future__ import annotations

import asyncio
import sqlite3
from types import SimpleNamespace

import pytest

from asclepius.db.init import SCHEMA_PATH, initialize_database

_NULLABLE_LINE = "patient_id INTEGER REFERENCES patients(id),\n    -- doctor_id / facility_id"
_NOT_NULL_LINE = (
    "patient_id INTEGER NOT NULL REFERENCES patients(id),\n    -- doctor_id / facility_id"
)
_MIGRATION_KEY = "imaging_patient_nullable_v1"


def _old_schema_sql() -> str:
    sql = SCHEMA_PATH.read_text(encoding="utf-8")
    assert sql.count(_NULLABLE_LINE) == 1
    return sql.replace(_NULLABLE_LINE, _NOT_NULL_LINE)


def _connect(db_path) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def _patient_id_notnull(conn) -> int:
    rows = conn.execute("PRAGMA table_info(imaging_studies)").fetchall()
    return next(r[3] for r in rows if r[1] == "patient_id")


def _child_tables(conn) -> set[str]:
    rows = conn.execute(
        """SELECT DISTINCT m.name FROM sqlite_master m, pragma_foreign_key_list(m.name) f
            WHERE m.type = 'table' AND lower(f."table") = 'imaging_studies'"""
    ).fetchall()
    return {r[0] for r in rows}


def _dependents(conn) -> list[tuple]:
    return conn.execute(
        """SELECT type, name, sql FROM sqlite_master
            WHERE tbl_name = 'imaging_studies' AND type IN ('index', 'trigger')
            ORDER BY type, name"""
    ).fetchall()


def _insert_null_study(conn) -> int:
    doc = conn.execute(
        "INSERT INTO documents (patient_id, file_path, original_filename, status) "
        "VALUES (NULL, '', 'x', 'done')"
    ).lastrowid
    return conn.execute(
        "INSERT INTO imaging_studies (document_id, patient_id, modality, folder_path) "
        "VALUES (?, NULL, 'CT', 'unclassified/2024/x')",
        (doc,),
    ).lastrowid


def _build_old_db(db_path) -> dict:
    """A DB created from the NOT NULL schema, with rows in imaging_studies
    and in every table that references it."""
    conn = _connect(db_path)
    try:
        conn.executescript(_old_schema_sql())
        assert _patient_id_notnull(conn) == 1
        # Fail loudly when a new child table appears so this test is
        # extended to cover it.
        assert _child_tables(conn) == {"imaging_series"}

        pid = conn.execute(
            "INSERT INTO patients (slug, display_name) VALUES ('alice-test', 'Alice')"
        ).lastrowid
        doctor = conn.execute("INSERT INTO doctors (name, slug) VALUES ('Dr A', 'dr-a')").lastrowid
        facility = conn.execute(
            "INSERT INTO facilities (name, slug) VALUES ('City MRI', 'city-mri')"
        ).lastrowid
        studies = []
        for i in range(3):
            doc = conn.execute(
                "INSERT INTO documents (patient_id, file_path, original_filename, status, "
                "doctor_id, facility_id) VALUES (?, '', ?, 'done', ?, ?)",
                (pid, f"s{i}", doctor, facility),
            ).lastrowid
            sid = conn.execute(
                """INSERT INTO imaging_studies
                   (document_id, patient_id, doctor_id, facility_id, report_status, modality,
                    body_part, study_description, accession_number, study_instance_uid,
                    num_series, num_images, folder_path)
                   VALUES (?, ?, ?, ?, 'placeholder', 'MR', 'KNEE', 'desc', ?, ?, 2, 5, ?)""",
                (doc, pid, doctor, facility, f"ACC{i}", f"1.2.3.{i}", f"patients/a/{i}"),
            ).lastrowid
            studies.append(sid)
            for s in range(2):
                conn.execute(
                    """INSERT INTO imaging_series
                       (study_id, series_number, series_description, modality, num_images,
                        series_instance_uid, folder_path)
                       VALUES (?, ?, 'ser', 'MR', 2, ?, ?)""",
                    (sid, s + 1, f"1.2.3.{i}.{s}", f"patients/a/{i}/series-{s}"),
                )
        # Push the AUTOINCREMENT high-water mark past max(id).
        gone = conn.execute(
            "INSERT INTO imaging_studies (document_id, patient_id) VALUES (?, ?)",
            (doc, pid),
        ).lastrowid
        conn.execute("DELETE FROM imaging_studies WHERE id = ?", (gone,))
        conn.commit()
        with pytest.raises(sqlite3.IntegrityError):
            _insert_null_study(conn)
        conn.rollback()
        return {
            "patient": pid,
            "studies": studies,
            "seq": gone,
            "study_rows": conn.execute("SELECT * FROM imaging_studies ORDER BY id").fetchall(),
            "series_rows": conn.execute("SELECT * FROM imaging_series ORDER BY id").fetchall(),
            "dependents": _dependents(conn),
            "doctor": doctor,
        }
    finally:
        conn.close()


def _assert_migrated(db_path, before: dict) -> None:
    conn = _connect(db_path)
    try:
        assert _patient_id_notnull(conn) == 0
        assert (
            conn.execute("SELECT * FROM imaging_studies ORDER BY id").fetchall()
            == (before["study_rows"])
        )
        assert (
            conn.execute("SELECT * FROM imaging_series ORDER BY id").fetchall()
            == (before["series_rows"])
        )
        assert _dependents(conn) == before["dependents"]
        assert _child_tables(conn) == {"imaging_series"}
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        seq = conn.execute(
            "SELECT seq FROM sqlite_sequence WHERE name = 'imaging_studies'"
        ).fetchone()[0]
        assert seq == before["seq"]
        assert conn.execute(
            "SELECT 1 FROM schema_migrations WHERE key = ?", (_MIGRATION_KEY,)
        ).fetchone()
        assert not conn.execute(
            "SELECT 1 FROM sqlite_master WHERE name = 'imaging_studies_new'"
        ).fetchone()

        sid = _insert_null_study(conn)
        conn.commit()
        assert sid > before["seq"]
        row = conn.execute("SELECT patient_id FROM imaging_studies WHERE id = ?", (sid,))
        assert row.fetchone()[0] is None

        # The FK still points at imaging_studies and still cascades.
        victim = before["studies"][0]
        conn.execute("DELETE FROM imaging_studies WHERE id = ?", (victim,))
        conn.commit()
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM imaging_series WHERE study_id = ?", (victim,)
            ).fetchone()[0]
            == 0
        )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO imaging_series (study_id, folder_path) VALUES (999999, 'x')")
        conn.rollback()
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO imaging_studies (document_id, patient_id) VALUES (1, 999999)")
        conn.rollback()

        # The documents → imaging_studies sync trigger still fires.
        doctor2 = conn.execute("INSERT INTO doctors (name, slug) VALUES ('Dr B', 'dr-b')").lastrowid
        target = before["studies"][1]
        conn.execute(
            "UPDATE documents SET doctor_id = ? WHERE id = "
            "(SELECT document_id FROM imaging_studies WHERE id = ?)",
            (doctor2, target),
        )
        conn.commit()
        assert (
            conn.execute(
                "SELECT doctor_id FROM imaging_studies WHERE id = ?", (target,)
            ).fetchone()[0]
            == doctor2
        )
    finally:
        conn.close()


async def test_fresh_db_accepts_null_patient_study(tmp_path):
    db_path = str(tmp_path / "fresh.sqlite")
    await initialize_database(db_path)
    conn = _connect(db_path)
    try:
        assert _patient_id_notnull(conn) == 0
        sid = _insert_null_study(conn)
        conn.commit()
        row = conn.execute("SELECT patient_id FROM imaging_studies WHERE id = ?", (sid,))
        assert row.fetchone()[0] is None
        # Fresh installs record the marker without rebuilding anything.
        assert conn.execute(
            "SELECT 1 FROM schema_migrations WHERE key = ?", (_MIGRATION_KEY,)
        ).fetchone()
    finally:
        conn.close()


async def test_old_not_null_db_is_migrated(tmp_path):
    db_path = str(tmp_path / "old.sqlite")
    before = _build_old_db(db_path)
    await initialize_database(db_path)
    _assert_migrated(db_path, before)


async def test_old_db_without_documents_is_migrated(tmp_path):
    # The migration runs before the fresh-install early return.
    db_path = str(tmp_path / "old-empty.sqlite")
    conn = _connect(db_path)
    conn.executescript(_old_schema_sql())
    conn.close()
    await initialize_database(db_path)
    conn = _connect(db_path)
    try:
        assert _patient_id_notnull(conn) == 0
        _insert_null_study(conn)
        conn.commit()
    finally:
        conn.close()


async def test_noop_on_nullable_table_and_idempotent(tmp_path):
    db_path = str(tmp_path / "noop.sqlite")
    await initialize_database(db_path)
    conn = _connect(db_path)
    sql_before = conn.execute(
        "SELECT sql FROM sqlite_master WHERE name = 'imaging_studies'"
    ).fetchone()[0]
    _insert_null_study(conn)
    conn.commit()
    conn.close()

    # Second startup with the marker present, then with it removed so the
    # migration body runs against an already-nullable table.
    await initialize_database(db_path)
    conn = _connect(db_path)
    conn.execute("DELETE FROM schema_migrations WHERE key = ?", (_MIGRATION_KEY,))
    conn.commit()
    conn.close()
    await initialize_database(db_path)

    conn = _connect(db_path)
    try:
        assert (
            conn.execute("SELECT sql FROM sqlite_master WHERE name = 'imaging_studies'").fetchone()[
                0
            ]
            == sql_before
        )
        assert conn.execute("SELECT COUNT(*) FROM imaging_studies").fetchone()[0] == 1
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    finally:
        conn.close()


async def test_migrated_db_second_startup_is_noop(tmp_path):
    db_path = str(tmp_path / "twice.sqlite")
    before = _build_old_db(db_path)
    await initialize_database(db_path)
    conn = _connect(db_path)
    sql_after_first = conn.execute(
        "SELECT sql FROM sqlite_master WHERE name = 'imaging_studies'"
    ).fetchone()[0]
    conn.close()
    await initialize_database(db_path)
    conn = _connect(db_path)
    try:
        assert (
            conn.execute("SELECT sql FROM sqlite_master WHERE name = 'imaging_studies'").fetchone()[
                0
            ]
            == sql_after_first
        )
    finally:
        conn.close()
    _assert_migrated(db_path, before)


async def test_concurrent_startups_migrate_once(tmp_path):
    db_path = str(tmp_path / "race.sqlite")
    before = _build_old_db(db_path)
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.close()
    await asyncio.gather(*(initialize_database(db_path) for _ in range(4)))
    _assert_migrated(db_path, before)


async def test_dicom_ingest_without_patient_match_on_fresh_db(db, tmp_vault, monkeypatch):
    import pydicom  # noqa: F401
    from pydicom.dataset import Dataset, FileMetaDataset
    from pydicom.uid import ExplicitVRLittleEndian, generate_uid

    from asclepius.documents import upload_routes
    from asclepius.pipeline.dicom_ingest import process_dicom

    # ``import magic`` segfaults on some Windows venvs; never reach it.
    monkeypatch.setattr(upload_routes, "_detect_mime", lambda _p: "application/dicom")

    meta = FileMetaDataset()
    meta.MediaStorageSOPClassUID = "1.2.840.10008.5.1.4.1.1.2"
    meta.MediaStorageSOPInstanceUID = generate_uid()
    meta.TransferSyntaxUID = ExplicitVRLittleEndian
    ds = Dataset()
    ds.file_meta = meta
    ds.Modality = "CT"
    ds.StudyDate = "20240301"
    ds.PatientName = "Nobody^Matches"
    ds.StudyInstanceUID = generate_uid()
    ds.SeriesInstanceUID = generate_uid()
    ds.SeriesNumber = 1
    frame = tmp_vault / "inbox" / "frame.dcm"
    ds.save_as(str(frame), enforce_file_format=True)

    config = SimpleNamespace(vault=SimpleNamespace(root_path=str(tmp_vault)))
    doc_id = await process_dicom(str(frame), config, db)
    assert doc_id is not None

    cur = await db.execute(
        "SELECT patient_id, folder_path, num_series, num_images FROM imaging_studies"
    )
    rows = [tuple(r) for r in await cur.fetchall()]
    assert len(rows) == 1
    patient_id, folder, n_series, n_images = rows[0]
    assert patient_id is None
    assert folder.startswith("unclassified/2024/")
    assert (n_series, n_images) == (1, 1)
    cur = await db.execute("SELECT COUNT(*) FROM imaging_series")
    assert (await cur.fetchone())[0] == 1
    assert list((tmp_vault / "unclassified").rglob("frame.dcm"))
