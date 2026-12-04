"""Read store for the doctor-share surface.

Every read of shared content made by the doctor routes, the public routes
and the share translate job goes through this module: share rows, the
shared document set, document detail, child rows, sections, links, the
patient label, the translation prompt, and the on-disk location of a
shared file.

Every function reads the share export (attached as ``ex`` on the share
connection, see :func:`asclepius.share.state.open_share_db`) and, for the
revocation and lock state of a share, the share state store. Nothing here
touches the core DB or the vault: the export holds only active shares and
only the columns :mod:`asclepius.share.allowlist` names, and shared files
are read from the export's ``files/`` copies.

Internal keys: :func:`get_shared_document` also returns ``file_ref`` and
``file_ext``. They exist for :func:`resolve_shared_file` and the file
routes and are never sent to the client.
"""

from __future__ import annotations

from pathlib import Path

import aiosqlite

from asclepius.llm.prompt_manager import get_default_prompt
from asclepius.share.allowlist import (
    DOCTOR_CHILD_FIELDS,
    DOCTOR_DOC_FIELDS,
    DOCTOR_LIST_FIELDS,
)
from asclepius.share.paths import export_dir
from asclepius.share.shares import is_share_active as is_share_active
from asclepius.share.tokens import hash_token
from asclepius.util.paths import UnsafePathError, safe_vault_join

# Internal keys :func:`get_shared_document` adds to the allowlisted fields.
# Routes strip them before responding.
INTERNAL_DOC_KEYS = frozenset({"file_ref", "file_ext"})

_CHILD_TABLES = frozenset(DOCTOR_CHILD_FIELDS)


def _cols(fields, alias: str) -> str:
    return ", ".join(f'{alias}."{f}"' for f in fields)


# ── Share rows ───────────────────────────────────────────────────

# The export's share row plus its live state: failure counter, timed lock
# and ``revoked_at``, which is set when core revoked it (``core_revocations``)
# or the share revoked itself at the failure ceiling. ``is_share_active``
# reads ``revoked_at`` and ``expires_at``.
_SHARE_SELECT = """
SELECT sh.id, sh.token_hash, sh.patient_display_name, sh.recipient_label,
       sh.recipient_contact, sh.otp_delivery, sh.expires_at,
       sh.default_ocr_provider_id, sh.default_llm_provider_id,
       COALESCE(ss.consecutive_otp_failures, 0) AS consecutive_otp_failures,
       ss.otp_locked_until,
       COALESCE(cr.revoked_at, ss.self_revoked_at) AS revoked_at
  FROM ex.shares sh
  LEFT JOIN share_state ss ON ss.share_id = sh.id
  LEFT JOIN core_revocations cr ON cr.share_id = sh.id"""


async def get_share_by_token(db: aiosqlite.Connection, raw_token: str) -> dict | None:
    """Share row for a raw URL token, or ``None`` when the export does not
    hold it. Callers still check :func:`is_share_active`."""
    if not raw_token:
        return None
    cursor = await db.execute(f"{_SHARE_SELECT} WHERE sh.token_hash = ?", (hash_token(raw_token),))
    row = await cursor.fetchone()
    return dict(row) if row else None


async def get_share_by_id(db: aiosqlite.Connection, share_id: int) -> dict | None:
    """Share row by id, or ``None`` when the export does not hold it."""
    cursor = await db.execute(f"{_SHARE_SELECT} WHERE sh.id = ?", (share_id,))
    row = await cursor.fetchone()
    return dict(row) if row else None


# ── Shared documents ─────────────────────────────────────────────


async def share_documents(db: aiosqlite.Connection, share_id: int) -> list[dict]:
    """The ``/me`` document list, newest first, projected to
    ``DOCTOR_LIST_FIELDS`` in that field order. Every field is present
    (``None`` when the column is empty)."""
    cursor = await db.execute(
        f"""SELECT {_cols(DOCTOR_LIST_FIELDS, "d")}
              FROM ex.share_documents sd
              JOIN ex.documents d ON d.id = sd.document_id
             WHERE sd.share_id = ?
             ORDER BY d.sort_key DESC, d.id DESC""",
        (share_id,),
    )
    return [{k: row[k] for k in DOCTOR_LIST_FIELDS} for row in await cursor.fetchall()]


async def shared_document_ids(db: aiosqlite.Connection, share_id: int) -> set[int]:
    """Ids of every document in the share."""
    cursor = await db.execute(
        "SELECT document_id FROM ex.share_documents WHERE share_id = ?",
        (share_id,),
    )
    return {row[0] for row in await cursor.fetchall()}


async def share_has_document(db: aiosqlite.Connection, share_id: int, doc_id: int) -> bool:
    cursor = await db.execute(
        """SELECT 1 FROM ex.share_documents sd
             JOIN ex.documents d ON d.id = sd.document_id
            WHERE sd.share_id = ? AND sd.document_id = ?""",
        (share_id, doc_id),
    )
    return (await cursor.fetchone()) is not None


async def get_shared_document(db: aiosqlite.Connection, share_id: int, doc_id: int) -> dict | None:
    """One shared document: ``DOCTOR_DOC_FIELDS`` plus ``has_file`` and the
    internal ``file_ref`` / ``file_ext``. ``None`` when the document is not
    in the share."""
    cursor = await db.execute(
        f"""SELECT {_cols(sorted(DOCTOR_DOC_FIELDS), "d")},
                   d.has_file, d.file_ref, d.file_ext
              FROM ex.share_documents sd
              JOIN ex.documents d ON d.id = sd.document_id
             WHERE sd.share_id = ? AND sd.document_id = ?""",
        (share_id, doc_id),
    )
    row = await cursor.fetchone()
    if not row:
        return None
    out = {k: row[k] for k in DOCTOR_DOC_FIELDS}
    out["file_ref"] = row["file_ref"] or None
    out["file_ext"] = row["file_ext"] or None
    # The vault file existed at build time; an exported copy must also be
    # on disk, so the UI never asks for a file that would only answer 410.
    out["has_file"] = bool(row["has_file"]) and _copy_on_disk(out)
    return out


def _copy_on_disk(doc: dict) -> bool:
    if not doc.get("file_ref"):
        return True
    try:
        path = resolve_shared_file(doc)
    except UnsafePathError:
        return False
    return path is not None and path.is_file()


async def get_document_for_translate(db: aiosqlite.Connection, doc_id: int) -> dict | None:
    """``id``, ``file_ref`` and ``original_filename`` of an exported
    document, for the share translate job. No membership check, as the job
    runs after the route already checked it; the export holds shared
    documents only."""
    cursor = await db.execute(
        "SELECT id, file_ref, original_filename FROM ex.documents WHERE id = ?",
        (doc_id,),
    )
    row = await cursor.fetchone()
    return dict(row) if row else None


# ── Files ────────────────────────────────────────────────────────


def resolve_shared_file(doc: dict) -> Path | None:
    """Disk path of a shared document's exported copy, or ``None`` when the
    export holds no copy (no file, or a type the share cannot watermark).

    Raises :class:`asclepius.util.paths.UnsafePathError` when the stored
    reference escapes the export directory. The returned path may not
    exist; callers check ``is_file()``.
    """
    file_ref = doc.get("file_ref")
    if not file_ref:
        return None
    return safe_vault_join(export_dir(), file_ref)


# ── Detail parts ─────────────────────────────────────────────────


async def get_child_rows(db: aiosqlite.Connection, table: str, doc_id: int) -> list[dict]:
    """Child rows of one table, holding only ``DOCTOR_CHILD_FIELDS``, in
    the order core listed them."""
    if table not in _CHILD_TABLES:
        raise ValueError(f"Unknown child table: {table!r}")
    fields = sorted(DOCTOR_CHILD_FIELDS[table])
    cursor = await db.execute(
        f"""SELECT {_cols(fields, "c")} FROM ex.{table} c
             WHERE c.document_id = ? ORDER BY c.rowid""",
        (doc_id,),
    )
    return [dict(r) for r in await cursor.fetchall()]


async def get_sections(db: aiosqlite.Connection, doc_id: int) -> list[dict]:
    cursor = await db.execute(
        """SELECT id, section_index, page_start, page_end, section_type, summary_en
             FROM ex.document_sections
            WHERE document_id = ? ORDER BY rowid""",
        (doc_id,),
    )
    return [dict(r) for r in await cursor.fetchall()]


async def get_links(db: aiosqlite.Connection, doc_id: int) -> list[dict]:
    """Every exported link row of the document. The caller filters to
    shared ids."""
    cursor = await db.execute(
        """SELECT id, link_type, created_at, source_document_id, target_document_id,
                  source_filename, source_doc_type, target_filename, target_doc_type,
                  source_imaging_study_id, source_modality, source_body_part,
                  target_imaging_study_id, target_modality, target_body_part
             FROM ex.document_links
            WHERE document_id = ? ORDER BY rowid""",
        (doc_id,),
    )
    return [dict(r) for r in await cursor.fetchall()]


def get_patient_display_name(share: dict) -> str:
    """Display name of the share's patient for the dashboard header.

    ``share`` is the share row or the joined share session, both of which
    carry ``patient_display_name`` from the export. ``"Patient"`` when the
    export holds none."""
    return share.get("patient_display_name") or "Patient"


async def get_translation_prompt(db: aiosqlite.Connection) -> str:
    """Prompt template for share region translation: the custom
    ``translation`` prompt core exported, otherwise the built-in default."""
    cursor = await db.execute("SELECT value FROM ex.meta WHERE key = 'translation_prompt'")
    row = await cursor.fetchone()
    if row and row[0]:
        return row[0]
    return get_default_prompt("translation")
