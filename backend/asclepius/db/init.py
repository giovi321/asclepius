"""Database initialization and seed loading."""

import json
import logging
import os
import re
import sqlite3
from pathlib import Path

import aiosqlite

from asclepius.db.connection import open_db

logger = logging.getLogger(__name__)

SCHEMA_PATH = Path(__file__).parent / "schema.sql"
SEEDS_DIR = (
    Path(os.environ.get("ASCLEPIUS_CONFIG_PATH", "/data/config/settings.yaml")).parent / "seeds"
)
# Bundled seeds inside the Docker image (fallback)
BUNDLED_SEEDS_DIR = Path(__file__).parent.parent.parent / "bundled_config" / "seeds"


async def initialize_database(db_path: str) -> None:
    """Initialize the database schema and seed data if needed."""
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)

    async with open_db(db_path) as db:
        # Execute schema
        schema_sql = SCHEMA_PATH.read_text()
        await db.executescript(schema_sql)
        await db.commit()

        # Migrations for existing databases
        await _run_migrations(db)

        # Check if we need to seed
        cursor = await db.execute("SELECT COUNT(*) FROM norm_lab_tests")
        row = await cursor.fetchone()
        if row[0] == 0:
            await _seed_normalization_tables(db)
            await db.commit()

        logger.info("Database initialized at %s", db_path)


async def _add_column(db: aiosqlite.Connection, alter_sql: str) -> None:
    """Run an additive ``ALTER TABLE ... ADD COLUMN``, tolerating a column
    that already exists.

    Core and share containers both run these migrations at startup on the
    same SQLite file. The ``PRAGMA table_info`` guard in front of each call
    is a check-then-act: when both start together, both see the column
    missing, one adds it and the other fails with "duplicate column name",
    which aborts that container's startup. The column being there is the
    goal, so that error is treated as success.
    """
    try:
        await db.execute(alter_sql)
    except sqlite3.OperationalError as exc:
        if "duplicate column name" not in str(exc).lower():
            raise
        logger.info("Column already added by another process: %s", alter_sql)


async def _run_migrations(db: aiosqlite.Connection) -> None:
    """Run schema migrations for existing databases.

    Schema shape lives in ``schema.sql`` and a fresh
    ``CREATE TABLE IF NOT EXISTS`` is enough for new installs.

    What this runs on existing installs:

      - imaging_studies / encounters → documents triggers (always
        ensured; idempotent via CREATE TRIGGER IF NOT EXISTS)
      - clear_imaging_placeholder_summary_v1: NULL the LLM-written
        summary on imaging placeholders (rows whose report PDF has
        not been attached yet) so they no longer surface stale text
        in the document view.
      - imaging_patient_nullable_v1: rebuild imaging_studies without
        NOT NULL on patient_id where the old schema declared it.

    The compat view ``documents_with_names`` is rebuilt every init.
    """
    # ── triggers: keep imaging_studies / encounters in lockstep with
    # the parent documents row. Idempotent via CREATE TRIGGER IF NOT EXISTS.
    for table in ("encounters", "imaging_studies"):
        await db.execute(f"""
            CREATE TRIGGER IF NOT EXISTS {table}_doctor_sync
            AFTER UPDATE OF doctor_id ON documents
            FOR EACH ROW
            WHEN NEW.doctor_id IS NOT OLD.doctor_id
            BEGIN
                UPDATE {table} SET doctor_id = NEW.doctor_id WHERE document_id = NEW.id;
            END
        """)
        await db.execute(f"""
            CREATE TRIGGER IF NOT EXISTS {table}_facility_sync
            AFTER UPDATE OF facility_id ON documents
            FOR EACH ROW
            WHEN NEW.facility_id IS NOT OLD.facility_id
            BEGIN
                UPDATE {table} SET facility_id = NEW.facility_id WHERE document_id = NEW.id;
            END
        """)
    # Specialty cascades only to encounters — imaging_studies has no
    # norm_specialty_id column. Without this, repointing a document's
    # specialty in the doc detail page leaves the extracted encounter
    # rows attached to the OLD norm_specialties row, so the Normalization
    # tab's "linked documents" walk (which traverses both documents and
    # encounters) keeps surfacing the document under the old specialty.
    await db.execute("""
        CREATE TRIGGER IF NOT EXISTS encounters_specialty_sync
        AFTER UPDATE OF norm_specialty_id ON documents
        FOR EACH ROW
        WHEN NEW.norm_specialty_id IS NOT OLD.norm_specialty_id
        BEGIN
            UPDATE encounters SET norm_specialty_id = NEW.norm_specialty_id WHERE document_id = NEW.id;
        END
    """)
    await db.commit()

    # ── users.oidc_issuer / oidc_sub: the stable SSO identity. Existing
    # users get it on their next OIDC login (matched by username once,
    # then bound). The partial unique index keeps one local account per
    # IdP identity.
    cursor = await db.execute("PRAGMA table_info(users)")
    user_cols = {row[1] for row in await cursor.fetchall()}
    for col in ("oidc_issuer", "oidc_sub"):
        if col not in user_cols:
            await _add_column(db, f"ALTER TABLE users ADD COLUMN {col} TEXT")
    await db.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_users_oidc_identity "
        "ON users(oidc_issuer, oidc_sub) WHERE oidc_sub IS NOT NULL"
    )
    await db.commit()

    # ── document_shares additive columns (idempotent). Older installs
    # only had token_hash; later iterations added the raw URL token (so
    # admins can recopy a link) and per-share OCR / LLM defaults (so a
    # doctor's translation request can fall back to the admin's choice
    # of providers without exposing the picker on the doctor surface).
    cursor = await db.execute("PRAGMA table_info(document_shares)")
    cols = {row[1] for row in await cursor.fetchall()}
    if cols:
        for col in ("token_clear", "default_ocr_provider_id", "default_llm_provider_id"):
            if col not in cols:
                await _add_column(db, f"ALTER TABLE document_shares ADD COLUMN {col} TEXT")
        # otp_delivery: 'manual' (legacy default) | 'email'. Added with
        # a TEXT default so SQLite accepts ADD COLUMN with a constant
        # default; the NOT NULL constraint on the canonical schema is
        # not enforced for the additive variant (SQLite limitation) but
        # the application always supplies a value at insert time.
        if "otp_delivery" not in cols:
            await _add_column(
                db,
                "ALTER TABLE document_shares "
                "ADD COLUMN otp_delivery TEXT NOT NULL DEFAULT 'manual'",
            )
        # consecutive_otp_failures: per-share verify-failure counter for
        # the share-level lockout. INTEGER default 0 is constant-valued
        # and accepted by SQLite ADD COLUMN.
        if "consecutive_otp_failures" not in cols:
            await _add_column(
                db,
                "ALTER TABLE document_shares "
                "ADD COLUMN consecutive_otp_failures INTEGER NOT NULL DEFAULT 0",
            )
        # otp_locked_until: end of the timed OTP lock after repeated
        # verify failures (UTC ISO). NULL = not locked.
        if "otp_locked_until" not in cols:
            await _add_column(
                db, "ALTER TABLE document_shares ADD COLUMN otp_locked_until DATETIME"
            )
        await db.commit()

    # ── document_share_sessions.last_seen_at (idempotent). Drives the
    # idle-timeout check that frees the single-session slot for a queued
    # doctor. Older sessions fall back to created_at-equivalent on first
    # touch; we backfill with CURRENT_TIMESTAMP so they don't immediately
    # appear idle on first request after migration.
    cursor = await db.execute("PRAGMA table_info(document_share_sessions)")
    sess_cols = {row[1] for row in await cursor.fetchall()}
    if sess_cols and "last_seen_at" not in sess_cols:
        # SQLite refuses non-constant defaults on ADD COLUMN, so we add
        # the column NULLable, backfill, then leave it nullable (the
        # service-layer code coalesces NULL to created_at when checking
        # idleness, so this stays correct even if a row sneaks in NULL).
        await _add_column(
            db, "ALTER TABLE document_share_sessions ADD COLUMN last_seen_at DATETIME"
        )
        await db.execute(
            "UPDATE document_share_sessions SET last_seen_at = CURRENT_TIMESTAMP WHERE last_seen_at IS NULL"
        )
        await db.commit()

    # ── region_translations.target_language additive column. Older rows
    # were always English (the prompt was hardcoded), so backfill that.
    cursor = await db.execute("PRAGMA table_info(region_translations)")
    rt_cols = {row[1] for row in await cursor.fetchall()}
    if rt_cols and "target_language" not in rt_cols:
        await _add_column(
            db,
            "ALTER TABLE region_translations ADD COLUMN target_language TEXT NOT NULL DEFAULT 'English'",
        )
        await db.commit()
    # ── region_translations.share_id: the share whose doctor asked for the
    # row (NULL = made from the admin app). The doctor surface only shows
    # its own share's rows. Backfilled by ``share_secrets_and_region_scope_v1``.
    if rt_cols and "share_id" not in rt_cols:
        await _add_column(db, "ALTER TABLE region_translations ADD COLUMN share_id INTEGER")
        await db.commit()
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_region_translations_share "
        "ON region_translations(share_id, document_id)"
    )
    await db.commit()

    # Share-secret hardening runs before the fresh-install early return so
    # a new DB records it at once and it never runs later against rows
    # the new code already wrote.
    await _ensure_schema_migrations_table(db)
    await _run_once(
        db,
        "share_secrets_and_region_scope_v1",
        _migration_share_secrets_and_region_scope,
    )
    # Before the early return too: a DB created from the old schema with
    # no documents yet still carries the NOT NULL. On a fresh install the
    # check finds the column nullable and only the marker is written.
    await _run_once(
        db,
        "imaging_patient_nullable_v1",
        _migration_imaging_patient_nullable,
    )

    # Skip the rest entirely on a fresh install (no documents yet).
    cursor = await db.execute("SELECT COUNT(*) FROM documents")
    n_docs = (await cursor.fetchone())[0]
    if n_docs == 0:
        await _ensure_compat_view(db)
        return

    # Data-cleanup migrations: gated by schema_migrations so they run once
    # per DB instead of scanning every startup.
    await _ensure_schema_migrations_table(db)
    await _run_once(
        db,
        "clear_imaging_placeholder_summary_v1",
        _migration_clear_imaging_placeholder_summary,
    )
    await _run_once(
        db,
        "consolidate_doc_types_v1",
        _migration_consolidate_doc_types,
    )
    await _ensure_compat_view(db)


async def _migration_share_secrets_and_region_scope(db: aiosqlite.Connection) -> None:
    """One-shot, forward-only upgrade of stored doctor-share secrets.

    - ``document_shares.token_clear``: encrypt legacy plaintext tokens.
    - ``document_share_otps``: burn unconsumed codes. Their ``otp_hash``
      is the old unkeyed SHA-256, which the new verify path no longer
      accepts; the doctor simply requests a new code.
    - ``document_share_sessions``: revoke live sessions. Their ``id`` is
      the raw cookie value; new rows store its hash, so the old ones can
      no longer be looked up anyway. Doctors re-verify with a new code.
    - ``region_translations.share_id``: backfill from the share audit
      (``translate`` rows carry ``region_id``). Rows whose share was
      purged stay NULL and are therefore no longer shown to any doctor.

    Each step is idempotent, so the core and share containers starting
    at the same time cannot corrupt anything by both running it.
    """
    from asclepius.share.atrest import encrypt_secret, is_encrypted

    cursor = await db.execute(
        "SELECT id, token_clear FROM document_shares WHERE token_clear IS NOT NULL"
    )
    for share_id, token in await cursor.fetchall():
        if not is_encrypted(token):
            await db.execute(
                "UPDATE document_shares SET token_clear = ? WHERE id = ?",
                (encrypt_secret(token), share_id),
            )
    await db.execute(
        """UPDATE document_share_otps
              SET consumed_at = CURRENT_TIMESTAMP, otp_clear = NULL
            WHERE consumed_at IS NULL OR otp_clear IS NOT NULL"""
    )
    await db.execute(
        """UPDATE document_share_sessions
              SET revoked_at = CURRENT_TIMESTAMP
            WHERE revoked_at IS NULL"""
    )
    await db.execute(
        """UPDATE region_translations
              SET share_id = (
                  SELECT a.share_id FROM document_share_audit a
                   WHERE a.action = 'translate'
                     AND json_extract(a.detail, '$.kind') = 'region'
                     AND json_extract(a.detail, '$.region_id') = region_translations.id
                   LIMIT 1)
            WHERE share_id IS NULL"""
    )
    await db.commit()


_PATIENT_NOT_NULL_RE = re.compile(r"(\bpatient_id\s+INTEGER)\s+NOT\s+NULL\b", re.IGNORECASE)
_CREATE_IMAGING_STUDIES_RE = re.compile(
    r"^CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?[\"`\[]?imaging_studies[\"`\]]?\s*\(",
    re.IGNORECASE,
)


async def _imaging_patient_id_notnull(db: aiosqlite.Connection) -> bool:
    cursor = await db.execute("PRAGMA table_info(imaging_studies)")
    for row in await cursor.fetchall():
        if row[1] == "patient_id":
            return bool(row[3])
    return False


async def _imaging_fk_violations(db: aiosqlite.Connection) -> set[tuple]:
    """Foreign-key violations that involve ``imaging_studies``, as
    ``(table, rowid, parent)``: its own references, plus child rows whose
    parent is ``imaging_studies``. Child tables are discovered from the
    live schema rather than listed by hand."""
    violations: set[tuple] = set()
    cursor = await db.execute("PRAGMA foreign_key_check(imaging_studies)")
    violations.update((r[0], r[1], r[2]) for r in await cursor.fetchall())
    cursor = await db.execute(
        """SELECT DISTINCT m.name
             FROM sqlite_master m, pragma_foreign_key_list(m.name) f
            WHERE m.type = 'table' AND lower(f."table") = 'imaging_studies'"""
    )
    for (child,) in await cursor.fetchall():
        quoted = child.replace('"', '""')
        cur = await db.execute(f'PRAGMA foreign_key_check("{quoted}")')
        violations.update(
            (r[0], r[1], r[2]) for r in await cur.fetchall() if r[2].lower() == "imaging_studies"
        )
    return violations


async def _rebuild_imaging_studies(db: aiosqlite.Connection) -> bool:
    """Steps 4-10 of the SQLite table rebuild, run inside the caller's
    ``BEGIN IMMEDIATE`` transaction with foreign keys off. Returns False
    when another process already did it."""
    # Re-check under the write lock: a second container that waited on
    # BEGIN IMMEDIATE finds the column already nullable and stops here.
    if not await _imaging_patient_id_notnull(db):
        logger.info("imaging_studies.patient_id already nullable, nothing to rebuild")
        return False

    cursor = await db.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'imaging_studies'"
    )
    table_sql = (await cursor.fetchone())[0]
    new_sql, n = _PATIENT_NOT_NULL_RE.subn(r"\1", table_sql)
    if n != 1:
        raise RuntimeError("imaging_studies DDL: expected one 'patient_id INTEGER NOT NULL'")
    new_sql, n = _CREATE_IMAGING_STUDIES_RE.subn(
        "CREATE TABLE imaging_studies_new (", new_sql, count=1
    )
    if n != 1:
        raise RuntimeError("imaging_studies DDL: unexpected CREATE TABLE header")

    # Indexes and triggers that belong to the table; DROP TABLE removes
    # them, so they are recreated verbatim after the rename. Automatic
    # indexes (sql IS NULL) come back with the constraints themselves.
    cursor = await db.execute(
        """SELECT sql FROM sqlite_master
            WHERE tbl_name = 'imaging_studies' AND type IN ('index', 'trigger')
              AND sql IS NOT NULL
            ORDER BY type = 'trigger', name"""
    )
    dependents = [r[0] for r in await cursor.fetchall()]

    cursor = await db.execute("PRAGMA table_info(imaging_studies)")
    old_cols = [r[1] for r in await cursor.fetchall()]
    cursor = await db.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'sqlite_sequence'"
    )
    old_seq = None
    if await cursor.fetchone():
        cursor = await db.execute("SELECT seq FROM sqlite_sequence WHERE name = 'imaging_studies'")
        row = await cursor.fetchone()
        old_seq = row[0] if row else None
    cursor = await db.execute("SELECT COUNT(*) FROM imaging_studies")
    old_count = (await cursor.fetchone())[0]
    before = await _imaging_fk_violations(db)

    await db.execute(new_sql)
    cursor = await db.execute("PRAGMA table_info(imaging_studies_new)")
    new_cols = [r[1] for r in await cursor.fetchall()]
    if new_cols != old_cols:
        raise RuntimeError(f"imaging_studies rebuild: column mismatch {old_cols} vs {new_cols}")
    col_list = ", ".join('"' + c.replace('"', '""') + '"' for c in old_cols)
    await db.execute(
        f"INSERT INTO imaging_studies_new ({col_list}) SELECT {col_list} FROM imaging_studies"
    )
    # foreign_keys is OFF, so this neither cascades into imaging_series
    # nor fails on the rows that still point at imaging_studies.
    await db.execute("DROP TABLE imaging_studies")
    # legacy_alter_table=ON: the rename only renames the table. Child
    # tables already reference "imaging_studies" by name, so nothing in
    # them needs rewriting, and the documents → imaging_studies sync
    # triggers are not re-parsed while the old table is gone.
    await db.execute("PRAGMA legacy_alter_table=ON")
    await db.execute("ALTER TABLE imaging_studies_new RENAME TO imaging_studies")
    for sql in dependents:
        await db.execute(sql)
    # Keep the AUTOINCREMENT high-water mark so ids of deleted studies are
    # never handed out again.
    if old_seq is not None:
        cursor = await db.execute(
            "UPDATE sqlite_sequence SET seq = MAX(seq, ?) WHERE name = 'imaging_studies'",
            (old_seq,),
        )
        if cursor.rowcount == 0:
            await db.execute(
                "INSERT INTO sqlite_sequence (name, seq) VALUES ('imaging_studies', ?)",
                (old_seq,),
            )

    cursor = await db.execute("SELECT COUNT(*) FROM imaging_studies")
    if (await cursor.fetchone())[0] != old_count:
        raise RuntimeError("imaging_studies rebuild: row count changed")
    if await _imaging_patient_id_notnull(db):
        raise RuntimeError("imaging_studies rebuild: patient_id still NOT NULL")
    after = await _imaging_fk_violations(db)
    introduced = after - before
    if introduced:
        raise RuntimeError(f"imaging_studies rebuild: foreign_key_check failed: {introduced}")
    if before:
        logger.warning(
            "imaging_studies has %d pre-existing foreign-key violations (left as they were)",
            len(before),
        )
    return True


async def _migration_imaging_patient_nullable(db: aiosqlite.Connection) -> None:
    """Drop NOT NULL from ``imaging_studies.patient_id``.

    The DICOM ingest writes NULL for a study with no patient match, but
    databases created from a schema.sql that declared the column NOT NULL
    reject that insert. SQLite cannot drop NOT NULL in place, so this
    follows the 12-step rebuild in
    https://www.sqlite.org/lang_altertable.html#otheralter: foreign keys
    off (outside any transaction), one ``BEGIN IMMEDIATE`` transaction to
    create the new table from the live DDL, copy, drop, rename and
    recreate indexes/triggers, a foreign-key check, then commit.

    A no-op when the column is already nullable (fresh installs, and the
    older databases created before the NOT NULL). Core and share
    containers can run this at the same time: the second one blocks on
    BEGIN IMMEDIATE, re-checks the column and finds nothing to do.
    """
    if not await _imaging_patient_id_notnull(db):
        return
    # PRAGMA foreign_keys is a no-op inside a transaction; close any
    # implicit one first.
    await db.commit()
    cursor = await db.execute("PRAGMA foreign_keys")
    fk_was_on = bool((await cursor.fetchone())[0])
    cursor = await db.execute("PRAGMA legacy_alter_table")
    legacy_was_on = bool((await cursor.fetchone())[0])
    await db.execute("PRAGMA foreign_keys=OFF")
    try:
        await db.execute("BEGIN IMMEDIATE")
        try:
            rebuilt = await _rebuild_imaging_studies(db)
        except BaseException:
            await db.rollback()
            raise
        await db.commit()
        if rebuilt:
            logger.info("Migration: imaging_studies.patient_id is now nullable")
    finally:
        await db.execute(f"PRAGMA legacy_alter_table={'ON' if legacy_was_on else 'OFF'}")
        await db.execute(f"PRAGMA foreign_keys={'ON' if fk_was_on else 'OFF'}")


async def _ensure_schema_migrations_table(db: aiosqlite.Connection) -> None:
    """Create the bookkeeping table for one-shot data-cleanup migrations."""
    await db.execute(
        """CREATE TABLE IF NOT EXISTS schema_migrations (
            key TEXT PRIMARY KEY,
            applied_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
        )"""
    )
    await db.commit()


async def _run_once(
    db: aiosqlite.Connection,
    key: str,
    fn,
) -> None:
    """Run ``fn`` only if its key has not been recorded yet, then record it.

    Use for data-cleanup migrations that are idempotent but expensive on
    populated DBs (full table scans, GROUP BYs). Schema-shape migrations
    keep their own inline guards via PRAGMA table_info and don't go
    through this helper.
    """
    cursor = await db.execute(
        "SELECT 1 FROM schema_migrations WHERE key = ?",
        (key,),
    )
    if await cursor.fetchone():
        return
    await fn(db)
    await db.execute(
        "INSERT OR IGNORE INTO schema_migrations (key) VALUES (?)",
        (key,),
    )
    await db.commit()


async def _ensure_compat_view(db: aiosqlite.Connection) -> None:
    """Compat view for external tooling that still expects the old
    doctor_name / facility_name columns. Dropped and recreated every
    init so the view re-binds to the current documents columns."""
    await db.execute("DROP VIEW IF EXISTS documents_with_names")
    await db.execute("""
        CREATE VIEW IF NOT EXISTS documents_with_names AS
        SELECT d.*,
               doc.name       AS doctor_name,
               f.name         AS facility_name,
               p.display_name AS patient_name,
               p.slug         AS patient_slug
        FROM documents d
        LEFT JOIN doctors    doc ON d.doctor_id   = doc.id
        LEFT JOIN facilities f   ON d.facility_id = f.id
        LEFT JOIN patients   p   ON d.patient_id  = p.id
    """)
    await db.commit()


async def _migration_clear_imaging_placeholder_summary(db: aiosqlite.Connection) -> None:
    """NULL the LLM-written summary on imaging placeholder documents.

    An imaging placeholder is a row with ``doc_type='imaging_report'`` and
    an empty ``file_path`` — the radiology PDF has not been attached
    yet, so any ``summary_en`` / ``summary_original`` text on the row was
    generated from DICOM metadata alone and is not meaningful clinical
    content. Clearing it avoids the document detail view showing stale
    blurbs for studies that have no real report.

    Idempotent: re-running just clears the same set again, which is a
    no-op once the rows already match.
    """
    cursor = await db.execute(
        """UPDATE documents
              SET summary_en = NULL, summary_original = NULL
            WHERE doc_type = 'imaging_report'
              AND COALESCE(file_path, '') = ''
              AND (summary_en IS NOT NULL OR summary_original IS NOT NULL)"""
    )
    if cursor.rowcount and cursor.rowcount > 0:
        logger.info(
            "Migration: cleared summary on %d imaging placeholder documents",
            cursor.rowcount,
        )
    await db.commit()


async def _migration_consolidate_doc_types(db: aiosqlite.Connection) -> None:
    """Remap legacy doc_type values to the consolidated 10-value enum.

    The old enum mixed document formats with medical specialties (e.g.
    "ophthalmology", "dental"), and had several near-duplicates
    (bloodtest/labtest_other, medical_cert/sick_leave). The new canonical
    set is: invoice, prescription, specialist_report, surgical_report,
    discharge, lab_test, vaccination, medical_certificate, imaging_report,
    other. Specialty information remains in the separate ``specialty_*``
    columns and is not touched by this migration.

    Mapping rationale:
      - bloodtest, labtest_other -> lab_test (renamed + merged)
      - medical_cert, sick_leave -> medical_certificate (renamed + merged)
      - radiology_report, imaging_dicom, imaging_other -> imaging_report
      - receipt -> invoice (financial doc family)
      - referral -> prescription (per project decision)
      - pathology_report, er_report, physio_report, dental,
        ophthalmology, mental_health -> specialist_report (specialty
        values dropped from doc_type, format reverts to specialist report)
      - allergy, insurance_claim, insurance_doc, consent,
        advance_directive, correspondence -> other
    """
    mapping = [
        ("bloodtest", "lab_test"),
        ("labtest_other", "lab_test"),
        ("medical_cert", "medical_certificate"),
        ("sick_leave", "medical_certificate"),
        ("radiology_report", "imaging_report"),
        ("imaging_dicom", "imaging_report"),
        ("imaging_other", "imaging_report"),
        ("receipt", "invoice"),
        ("referral", "prescription"),
        ("pathology_report", "specialist_report"),
        ("er_report", "specialist_report"),
        ("physio_report", "specialist_report"),
        ("dental", "specialist_report"),
        ("ophthalmology", "specialist_report"),
        ("mental_health", "specialist_report"),
        ("allergy", "other"),
        ("insurance_claim", "other"),
        ("insurance_doc", "other"),
        ("consent", "other"),
        ("advance_directive", "other"),
        ("correspondence", "other"),
    ]
    total = 0
    for old, new in mapping:
        cursor = await db.execute(
            "UPDATE documents SET doc_type = ? WHERE doc_type = ?",
            (new, old),
        )
        if cursor.rowcount and cursor.rowcount > 0:
            logger.info(
                "Migration: remapped %d documents from doc_type='%s' to '%s'",
                cursor.rowcount,
                old,
                new,
            )
            total += cursor.rowcount
    if total:
        logger.info("Migration: consolidated doc_types on %d documents total", total)

    # Also remap any user-customized prompt overrides whose key referenced
    # the old per-doc_type extraction prompts. The runtime looks up
    # ``extraction_<doc_type>`` so a stale key would silently fall back to
    # the default prompt and lose the user's edits.
    prompt_key_map = [
        ("extraction_bloodtest", "extraction_lab_test"),
        ("extraction_radiology", "extraction_imaging_report"),
        ("extraction_radiology_report", "extraction_imaging_report"),
    ]
    for old_key, new_key in prompt_key_map:
        # Only rename if the destination doesn't already exist — otherwise
        # the UNIQUE constraint on prompt_key would trip. In that case we
        # drop the legacy override and keep the newer one.
        cursor = await db.execute(
            "SELECT COUNT(*) FROM custom_prompts WHERE prompt_key = ?", (new_key,)
        )
        exists_new = (await cursor.fetchone())[0] > 0
        if exists_new:
            await db.execute("DELETE FROM custom_prompts WHERE prompt_key = ?", (old_key,))
        else:
            await db.execute(
                "UPDATE custom_prompts SET prompt_key = ? WHERE prompt_key = ?",
                (new_key, old_key),
            )
    # Drop overrides for prompt keys that no longer exist in the registry.
    retired_prompt_keys = [
        "extraction_er_report",
        "extraction_insurance_claim",
        "extraction_labtest_other",
        "extraction_pathology_report",
        "extraction_receipt",
    ]
    placeholders = ",".join(["?"] * len(retired_prompt_keys))
    await db.execute(
        f"DELETE FROM custom_prompts WHERE prompt_key IN ({placeholders})",
        retired_prompt_keys,
    )
    await db.commit()


async def _seed_normalization_tables(db: aiosqlite.Connection) -> None:
    """Load seed data from JSON files into normalization tables."""
    seeds_dir = SEEDS_DIR
    # Check bundled seeds inside the Docker image
    if not seeds_dir.exists():
        seeds_dir = BUNDLED_SEEDS_DIR
    # Also check relative path for local development
    if not seeds_dir.exists():
        seeds_dir = Path(__file__).parent.parent.parent.parent / "config" / "seeds"
    if not seeds_dir.exists():
        logger.warning("Seeds directory not found, skipping seed data")
        return

    await _seed_lab_tests(db, seeds_dir / "lab_tests.json")
    await _seed_diagnoses(db, seeds_dir / "diagnoses.json")
    await _seed_medications(db, seeds_dir / "medications.json")
    await _seed_specialties(db, seeds_dir / "specialties.json")
    logger.info("Seed data loaded")


async def _seed_with_aliases(
    db: aiosqlite.Connection,
    path: Path,
    main_table: str,
    main_columns: list[str],
    alias_table: str,
    alias_fk: str,
    get_main_values: callable,
) -> None:
    """Generic batch seeder for normalization tables with aliases.

    Args:
        db: Database connection
        path: Path to JSON seed file
        main_table: Name of the canonical table (e.g. 'norm_lab_tests')
        main_columns: Column names for INSERT (e.g. ['canonical_code', 'canonical_display', ...])
        alias_table: Name of the alias table (e.g. 'norm_lab_test_aliases')
        alias_fk: Foreign key column in alias table (e.g. 'norm_lab_test_id')
        get_main_values: Function(item) -> tuple of values matching main_columns
    """
    if not path.exists():
        return

    data = json.loads(path.read_text(encoding="utf-8"))
    if not data:
        return

    cols = ", ".join(main_columns)
    placeholders = ", ".join(["?"] * len(main_columns))
    insert_main = f"INSERT OR IGNORE INTO {main_table} ({cols}) VALUES ({placeholders})"
    select_id = f"SELECT id FROM {main_table} WHERE canonical_code = ?"
    insert_alias = f"INSERT OR IGNORE INTO {alias_table} ({alias_fk}, alias, language, auto_mapped) VALUES (?, ?, ?, 0)"

    count_main = 0
    count_aliases = 0

    for item in data:
        values = get_main_values(item)
        await db.execute(insert_main, values)

        # Get the ID (whether just inserted or already existed)
        cursor = await db.execute(select_id, (item["canonical_code"],))
        row = await cursor.fetchone()
        if not row:
            continue
        item_id = row[0]
        count_main += 1

        # Batch insert aliases
        aliases = item.get("aliases", [])
        if aliases:
            alias_values = [(item_id, a["alias"], a.get("language")) for a in aliases]
            await db.executemany(insert_alias, alias_values)
            count_aliases += len(aliases)

    logger.info("Seeded %s: %d entries, %d aliases", main_table, count_main, count_aliases)


async def _seed_lab_tests(db: aiosqlite.Connection, path: Path) -> None:
    await _seed_with_aliases(
        db,
        path,
        main_table="norm_lab_tests",
        main_columns=[
            "canonical_code",
            "canonical_display",
            "loinc_code",
            "category",
            "unit_preferred",
        ],
        alias_table="norm_lab_test_aliases",
        alias_fk="norm_lab_test_id",
        get_main_values=lambda item: (
            item["canonical_code"],
            item["canonical_display"],
            item.get("loinc_code"),
            item.get("category"),
            item.get("unit_preferred"),
        ),
    )


async def _seed_diagnoses(db: aiosqlite.Connection, path: Path) -> None:
    await _seed_with_aliases(
        db,
        path,
        main_table="norm_diagnoses",
        main_columns=["canonical_code", "canonical_display", "icd10_code"],
        alias_table="norm_diagnosis_aliases",
        alias_fk="norm_diagnosis_id",
        get_main_values=lambda item: (
            item["canonical_code"],
            item["canonical_display"],
            item.get("icd10_code"),
        ),
    )


async def _seed_medications(db: aiosqlite.Connection, path: Path) -> None:
    await _seed_with_aliases(
        db,
        path,
        main_table="norm_medications",
        main_columns=["canonical_code", "canonical_display", "atc_code"],
        alias_table="norm_medication_aliases",
        alias_fk="norm_medication_id",
        get_main_values=lambda item: (
            item["canonical_code"],
            item["canonical_display"],
            item.get("atc_code"),
        ),
    )


async def _seed_specialties(db: aiosqlite.Connection, path: Path) -> None:
    await _seed_with_aliases(
        db,
        path,
        main_table="norm_specialties",
        main_columns=["canonical_code", "canonical_display"],
        alias_table="norm_specialty_aliases",
        alias_fk="norm_specialty_id",
        get_main_values=lambda item: (
            item["canonical_code"],
            item["canonical_display"],
        ),
    )
