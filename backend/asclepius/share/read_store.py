"""Read store for the doctor-share surface.

Every read of shared content made by the doctor routes and by the share
translate job goes through this module: share rows, the shared document
set, document detail, child rows, sections, links, the patient label,
the translation prompt, and the on-disk location of a shared file.

Today every function reads the core DB and the vault. They take the
connection the caller already holds and return plain dicts that are
already projected through :mod:`asclepius.share.allowlist`, so the
routes never see a column the allowlist does not name. Keeping the
query shapes behind these names is the seam for serving the same reads
from a read-only export instead of the core DB.

Internal keys: :func:`get_shared_document` also returns ``file_path``
and ``file_ext``. They exist for :func:`resolve_shared_file` and the
file routes and are never sent to the client.
"""

from __future__ import annotations

from pathlib import Path

import aiosqlite

from asclepius.config import AppConfig, get_config
from asclepius.documents.service import (
    get_document,
    get_document_links,
    get_document_sections,
    get_related_records,
)
from asclepius.llm.prompt_manager import get_prompt
from asclepius.share import shares as _shares
from asclepius.share.allowlist import (
    DOCTOR_CHILD_FIELDS,
    DOCTOR_DOC_FIELDS,
    DOCTOR_LIST_FIELDS,
    project,
)
from asclepius.util.paths import UnsafePathError, safe_vault_join

# Internal keys :func:`get_shared_document` adds to the allowlisted fields.
# Routes strip them before responding.
INTERNAL_DOC_KEYS = frozenset({"file_path", "file_ext"})


# ── Share rows ───────────────────────────────────────────────────


async def get_share_by_token(db: aiosqlite.Connection, raw_token: str) -> dict | None:
    """Share row for a raw URL token, active or not."""
    return await _shares.get_share_by_token(db, raw_token)


async def get_share_by_id(db: aiosqlite.Connection, share_id: int) -> dict | None:
    """Share row by id, active or not."""
    return await _shares.get_share_by_id(db, share_id)


is_share_active = _shares.is_share_active


# ── Shared documents ─────────────────────────────────────────────


async def share_documents(db: aiosqlite.Connection, share_id: int) -> list[dict]:
    """The ``/me`` document list, newest first, projected to
    ``DOCTOR_LIST_FIELDS`` in that field order. Every field is present
    (``None`` when the column is empty)."""
    docs = await _shares.share_documents(db, share_id)
    return [{k: d.get(k) for k in DOCTOR_LIST_FIELDS} for d in docs]


async def shared_document_ids(db: aiosqlite.Connection, share_id: int) -> set[int]:
    """Ids of every document in the share."""
    cursor = await db.execute(
        "SELECT document_id FROM document_share_documents WHERE share_id = ?",
        (share_id,),
    )
    return {row[0] for row in await cursor.fetchall()}


async def share_has_document(db: aiosqlite.Connection, share_id: int, doc_id: int) -> bool:
    return await _shares.share_has_document(db, share_id, doc_id)


async def get_shared_document(db: aiosqlite.Connection, share_id: int, doc_id: int) -> dict | None:
    """One shared document: ``DOCTOR_DOC_FIELDS`` plus ``has_file`` and the
    internal ``file_path`` / ``file_ext``. ``None`` when the document is not
    in the share or does not exist."""
    if not await _shares.share_has_document(db, share_id, doc_id):
        return None
    doc = await get_document(db, doc_id)
    if not doc:
        return None
    out = {k: doc[k] for k in DOCTOR_DOC_FIELDS if k in doc}
    file_path = doc.get("file_path") or None
    out["file_path"] = file_path
    out["file_ext"] = Path(file_path).suffix.lower() if file_path else None
    out["has_file"] = _file_on_disk(out)
    return out


async def get_document_for_translate(db: aiosqlite.Connection, doc_id: int) -> dict | None:
    """``id``, ``file_path`` and ``original_filename`` of a document, for the
    share translate job. No membership check, as the job runs after the
    route already checked it."""
    cursor = await db.execute(
        "SELECT id, file_path, original_filename FROM documents WHERE id = ?",
        (doc_id,),
    )
    row = await cursor.fetchone()
    return dict(row) if row else None


# ── Files ────────────────────────────────────────────────────────


def resolve_shared_file(doc: dict, config: AppConfig | None = None) -> Path | None:
    """Disk path of a shared document's file, or ``None`` when it has none.

    Raises :class:`UnsafePathError` when the stored path escapes the file
    root. The returned path may not exist; callers check ``is_file()``.
    ``config`` defaults to the live config.
    """
    file_path = doc.get("file_path")
    if not file_path:
        return None
    cfg = config or get_config()
    return safe_vault_join(Path(cfg.vault.root_path), file_path)


def _file_on_disk(doc: dict) -> bool:
    """True when the file exists, so the UI never asks for a file that
    would only answer an error."""
    try:
        path = resolve_shared_file(doc)
    except UnsafePathError:
        return False
    return path is not None and path.is_file()


# ── Detail parts ─────────────────────────────────────────────────


async def get_child_rows(db: aiosqlite.Connection, table: str, doc_id: int) -> list[dict]:
    """Child rows of one table, projected through ``DOCTOR_CHILD_FIELDS``."""
    fields = DOCTOR_CHILD_FIELDS[table]
    return project(await get_related_records(db, table, doc_id), fields)


async def get_sections(db: aiosqlite.Connection, doc_id: int) -> list[dict]:
    return await get_document_sections(db, doc_id)


async def get_links(db: aiosqlite.Connection, doc_id: int) -> list[dict]:
    """Every link row of the document. The caller filters to shared ids."""
    return await get_document_links(db, doc_id)


async def get_patient_display_name(db: aiosqlite.Connection, share: dict) -> str | None:
    """Display name of the share's patient for the dashboard header.

    ``share`` is any mapping with ``patient_id`` (the share row or the
    joined share session). ``"Patient"`` when the patient row is gone."""
    cursor = await db.execute(
        "SELECT display_name FROM patients WHERE id = ?",
        (share["patient_id"],),
    )
    row = await cursor.fetchone()
    return row[0] if row else "Patient"


async def get_translation_prompt(db: aiosqlite.Connection | None, config: AppConfig) -> str:
    """Prompt template for share region translation: the custom
    ``translation`` prompt when one is saved, otherwise the default.
    ``db`` is unused while the prompt comes from the core DB."""
    return await get_prompt(config.database.path, "translation")
