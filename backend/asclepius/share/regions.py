"""Region-translation rows made through a share.

State store for the doctor's region translations: the pending row the
translate route inserts, the writes the translate job makes as it runs,
the doctor's own listing and thumbnail lookup, and where thumbnails live
on disk. Every query is scoped by ``share_id``, so a doctor only ever
reads rows made through their own share.

Today the rows live in the core ``region_translations`` table and the
thumbnails under ``<vault>/region_translations/<doc_id>/``. Admin-made
translations (``share_id`` NULL) do not go through this module.
"""

from __future__ import annotations

import logging
from pathlib import Path

import aiosqlite

from asclepius.config import AppConfig, get_config
from asclepius.util.paths import safe_vault_join

logger = logging.getLogger(__name__)

_THUMB_SUBDIR = "region_translations"


# ── Route side ───────────────────────────────────────────────────


async def insert_region(
    db: aiosqlite.Connection,
    *,
    share_id: int,
    doc_id: int,
    page: int,
    bbox_x: float,
    bbox_y: float,
    bbox_w: float,
    bbox_h: float,
    ocr_provider_id: str | None,
    llm_provider_id: str | None,
    target_language: str,
) -> int:
    """Insert the pending row the translate job fills in. Commits and
    returns the row id."""
    cursor = await db.execute(
        """INSERT INTO region_translations
              (document_id, share_id, page, bbox_x, bbox_y, bbox_w, bbox_h,
               ocr_provider_id, llm_provider_id, target_language)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            doc_id,
            share_id,
            page,
            bbox_x,
            bbox_y,
            bbox_w,
            bbox_h,
            ocr_provider_id,
            llm_provider_id,
            target_language,
        ),
    )
    await db.commit()
    return cursor.lastrowid


async def list_regions_for_share_doc(
    db: aiosqlite.Connection, share_id: int, doc_id: int
) -> list[dict]:
    """The share's region rows for one document, newest first.

    Never selects ``ocr_text`` (the document's own wording without the
    watermark) or ``llm_model``. ``thumbnail_path`` is included for the
    caller to collapse into a boolean."""
    cursor = await db.execute(
        """SELECT id, page, bbox_x, bbox_y, bbox_w, bbox_h,
                  translated_text, thumbnail_path,
                  target_language, created_at
             FROM region_translations
            WHERE document_id = ? AND share_id = ?
            ORDER BY id DESC""",
        (doc_id, share_id),
    )
    return [dict(r) for r in await cursor.fetchall()]


async def get_region_thumbnail_path(
    db: aiosqlite.Connection, share_id: int, doc_id: int, region_id: int
) -> str | None:
    """Stored thumbnail path of one of the share's region rows, or ``None``."""
    cursor = await db.execute(
        """SELECT thumbnail_path FROM region_translations
            WHERE id = ? AND document_id = ? AND share_id = ?""",
        (region_id, doc_id, share_id),
    )
    row = await cursor.fetchone()
    if not row:
        return None
    return row["thumbnail_path"] or None


# ── Thumbnail files ──────────────────────────────────────────────


def _thumb_root(config: AppConfig | None) -> Path:
    cfg = config or get_config()
    return Path(cfg.vault.root_path)


def resolve_thumbnail(rel_path: str, config: AppConfig | None = None) -> Path:
    """Disk path of a stored thumbnail path.

    Raises :class:`asclepius.util.paths.UnsafePathError` when the path
    escapes the thumbnail root. The returned path may not exist."""
    return safe_vault_join(_thumb_root(config), rel_path)


def thumbnail_dir(share_id: int, doc_id: int, config: AppConfig | None = None) -> Path:
    """Directory the translate job writes a share region's thumbnail to."""
    return _thumb_root(config) / _THUMB_SUBDIR / str(doc_id)


def thumbnail_relpath(share_id: int, doc_id: int, name: str) -> str:
    """Stored form of a thumbnail written to :func:`thumbnail_dir`."""
    return (Path(_THUMB_SUBDIR) / str(doc_id) / name).as_posix()


# ── Translate-job writes ─────────────────────────────────────────


async def set_thumbnail_path(db: aiosqlite.Connection, region_id: int, rel_path: str) -> None:
    await db.execute(
        "UPDATE region_translations SET thumbnail_path = ? WHERE id = ?",
        (rel_path, region_id),
    )
    await db.commit()


async def set_ocr_text(db: aiosqlite.Connection, region_id: int, ocr_text: str) -> None:
    await db.execute(
        "UPDATE region_translations SET ocr_text = ? WHERE id = ?",
        (ocr_text, region_id),
    )
    await db.commit()


async def set_translation(
    db: aiosqlite.Connection,
    region_id: int,
    *,
    translated_text: str,
    llm_model: str,
    target_language: str,
) -> None:
    await db.execute(
        """UPDATE region_translations
              SET translated_text = ?, llm_model = ?, target_language = ?
            WHERE id = ?""",
        (translated_text, llm_model, target_language, region_id),
    )
    await db.commit()


async def mark_region_failed(db: aiosqlite.Connection, region_id: int, reason: str) -> None:
    """Store ``[failed: <reason>]`` as the translation unless one is already
    set. Best effort: never raises."""
    try:
        await db.execute(
            """UPDATE region_translations
                  SET translated_text = COALESCE(translated_text, ?)
                WHERE id = ? AND translated_text IS NULL""",
            (f"[failed: {reason}]", region_id),
        )
        await db.commit()
    except Exception:
        logger.warning("Failed to mark region row %d as failed", region_id, exc_info=True)
