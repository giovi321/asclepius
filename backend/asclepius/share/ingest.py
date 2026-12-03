"""Core-side ingestion of the share state store.

Run by core's share reconcile loop (:func:`asclepius.share.export.run_reconcile_loop`)
before every export build. Copies the durable parts of what the share
surface wrote into the core DB:

- audit rows past the ``audit`` cursor into ``document_share_audit``
- finished region translations into ``region_translations``, with their
  thumbnail copied into the vault
- self-revocations (the failure ceiling) into ``document_shares.revoked_at``
- HTTP error rows past the ``http_errors`` cursor into ``audit_log`` as
  ``action='http.error'``, ``resource_type='share-http'``

Every state row is untrusted input: the share container is the internet
facing one, and a compromise of it can write anything into the state
store. Each row is validated before it touches core, rejected rows are
counted and logged by reason only (never their content), and nothing is
copied for a share or document core does not know as shared.

The cursors live in core (``share_ingest_cursor``), not in the state
store, so a compromised share container cannot rewind them to make core
copy rows again. The state store's own ``ingest_cursor`` table is no
longer read or written (kept, forward-only). When the state store was
recreated (its AUTOINCREMENT sequence is below the core cursor) the cursor
restarts at 0, otherwise the new rows would never be ingested.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import shutil
import threading
import uuid
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

import aiosqlite

from asclepius.config import get_config
from asclepius.db.connection import get_db_path, open_db
from asclepius.share.paths import state_dir
from asclepius.share.shares import revoke_share
from asclepius.share.state import open_state_db
from asclepius.util.paths import UnsafePathError, safe_vault_join

logger = logging.getLogger(__name__)

# Actions the share surface writes. Anything else is rejected.
AUDIT_ACTIONS: frozenset[str] = frozenset(
    {
        "logout",
        "otp_email_failed",
        "otp_email_rate_limited",
        "otp_email_sent",
        "otp_request",
        "otp_verify_fail",
        "otp_verify_ok",
        "otp_verify_queued",
        "queue_cancel",
        "queue_claim_ok",
        "share.locked",
        "share.otp_locked",
        "translate",
        "translate_region_done",
        "view_doc",
        "view_file",
        "view_file_failed",
    }
)

AUDIT_DETAIL_MAX_BYTES = 4096
AUDIT_BATCH = 500
# Ingested audit rows stay in the state store this long: the share side
# counts the last 24 h of ``otp_email_sent`` for the daily email cap.
AUDIT_RETENTION_HOURS = 25

REGION_BATCH = 100
REGION_OCR_MAX_CHARS = 100_000
# Room for the ``[failed: <reason>]`` marker the job writes (reason is
# capped at 500 chars there).
_FAILED_MARKER_MAX_CHARS = 600
_TRUNCATION_MARKER_CHARS = len("\n\n[truncated]")
THUMBNAIL_MAX_BYTES = 5 * 1024 * 1024
_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
# ``core_id`` written back for a region row core refused, so it is not
# retried every tick.
REGION_REJECTED = -1

HTTP_ERROR_BATCH = 500
# Upper bound per ingestion run, so a flood of forged rows cannot stall
# the reconcile tick; the rest waits for the next run.
HTTP_ERROR_MAX_PER_RUN = 2000
HTTP_ERROR_PATH_MAX = 512
HTTP_METHODS: frozenset[str] = frozenset(
    {"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"}
)
# Share URL tokens (``secrets.token_urlsafe(32)``) and similar long opaque
# path segments are replaced before an error path reaches the audit log.
_OPAQUE_SEGMENT = re.compile(r"[A-Za-z0-9_\-]{20,}")

_SHORT_TEXT_MAX = 500
_TIMESTAMP = re.compile(r"^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}(\.\d{1,6})?$")
_THUMB_PATH = re.compile(r"^thumbnails/(\d+)/(\d+)/([0-9a-f]{32})\.png$")

# Process-wide, so a test thread and the app's loop never ingest at once.
_INGEST_LOCK = threading.Lock()


@dataclass
class IngestResult:
    audit_copied: int = 0
    audit_rejected: Counter = field(default_factory=Counter)
    regions_copied: int = 0
    regions_rejected: Counter = field(default_factory=Counter)
    self_revoked: list[int] = field(default_factory=list)
    http_errors_copied: int = 0
    http_errors_rejected: Counter = field(default_factory=Counter)

    @property
    def revoked_any(self) -> bool:
        return bool(self.self_revoked)


class _Reject(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


# ── Validators ───────────────────────────────────────────────────


def _int(value, reason: str, *, minimum: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise _Reject(reason)
    if minimum is not None and value < minimum:
        raise _Reject(reason)
    return value


def _opt_text(value, reason: str, max_len: int = _SHORT_TEXT_MAX) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > max_len:
        raise _Reject(reason)
    return value


def _timestamp(value, reason: str = "bad_timestamp") -> str:
    if not isinstance(value, str) or not _TIMESTAMP.match(value):
        raise _Reject(reason)
    return value


def _fraction(value, reason: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise _Reject(reason)
    if not 0.0 <= float(value) <= 1.0:
        raise _Reject(reason)
    return float(value)


def _detail(value) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise _Reject("bad_detail")
    if len(value.encode("utf-8")) > AUDIT_DETAIL_MAX_BYTES:
        raise _Reject("detail_too_large")
    try:
        parsed = json.loads(value)
    except (ValueError, RecursionError):
        raise _Reject("bad_detail")
    if not isinstance(parsed, dict):
        raise _Reject("bad_detail")
    return value


# ── Core lookups ─────────────────────────────────────────────────


async def _core_shares(core: aiosqlite.Connection, share_ids: set[int]) -> set[int]:
    if not share_ids:
        return set()
    ids = sorted(share_ids)
    marks = ",".join("?" * len(ids))
    cursor = await core.execute(f"SELECT id FROM document_shares WHERE id IN ({marks})", ids)
    return {row[0] for row in await cursor.fetchall()}


async def _core_members(core: aiosqlite.Connection, share_ids: set[int]) -> set[tuple[int, int]]:
    if not share_ids:
        return set()
    ids = sorted(share_ids)
    marks = ",".join("?" * len(ids))
    cursor = await core.execute(
        f"""SELECT share_id, document_id FROM document_share_documents
             WHERE share_id IN ({marks})""",
        ids,
    )
    return {(row[0], row[1]) for row in await cursor.fetchall()}


async def get_cursor(core: aiosqlite.Connection, name: str) -> int:
    """Last state row id of table ``name`` that core has ingested (0 when
    none). Read from core, never from the state store."""
    cursor = await core.execute("SELECT last_id FROM share_ingest_cursor WHERE name = ?", (name,))
    row = await cursor.fetchone()
    return int(row[0]) if row else 0


async def _set_cursor(core: aiosqlite.Connection, name: str, last_id: int) -> None:
    await core.execute(
        """INSERT INTO share_ingest_cursor (name, last_id) VALUES (?, ?)
           ON CONFLICT(name) DO UPDATE
              SET last_id = excluded.last_id, updated_at = CURRENT_TIMESTAMP""",
        (name, last_id),
    )
    await core.commit()


async def _cursor_for(
    core: aiosqlite.Connection, state: aiosqlite.Connection, table: str
) -> int:
    """The core cursor for ``table``, reset to 0 when the state store was
    recreated since (its AUTOINCREMENT high-water mark is below the
    cursor)."""
    last = await get_cursor(core, table)
    if last <= 0:
        return 0
    cursor = await state.execute("SELECT seq FROM sqlite_sequence WHERE name = ?", (table,))
    row = await cursor.fetchone()
    try:
        seq = int(row[0]) if row else 0
    except (TypeError, ValueError):
        seq = 0
    if seq < last:
        logger.warning("Share state %s restarted below the ingest cursor; cursor reset", table)
        await _set_cursor(core, table, 0)
        return 0
    return last


# ── Audit ────────────────────────────────────────────────────────


def _validate_audit(row: dict, known: set[int], members: set[tuple[int, int]]) -> tuple:
    share_id = _int(row.get("share_id"), "bad_share_id")
    if share_id not in known:
        raise _Reject("unknown_share")
    action = row.get("action")
    if not isinstance(action, str) or action not in AUDIT_ACTIONS:
        raise _Reject("unknown_action")
    document_id = row.get("document_id")
    if document_id is not None:
        document_id = _int(document_id, "bad_document_id")
        if (share_id, document_id) not in members:
            raise _Reject("document_not_in_share")
    return (
        share_id,
        _opt_text(row.get("session_id"), "bad_session_id", 128),
        action,
        document_id,
        _opt_text(row.get("client_ip"), "bad_client_ip", 64),
        _opt_text(row.get("user_agent"), "bad_user_agent", _SHORT_TEXT_MAX),
        _detail(row.get("detail")),
        _timestamp(row.get("created_at")),
    )


async def _ingest_audit(
    core: aiosqlite.Connection, state: aiosqlite.Connection, result: IngestResult
) -> None:
    while True:
        last = await _cursor_for(core, state, "audit")
        cursor = await state.execute(
            """SELECT id, share_id, session_id, action, document_id, client_ip,
                      user_agent, detail, created_at
                 FROM audit WHERE id > ? ORDER BY id LIMIT ?""",
            (last, AUDIT_BATCH),
        )
        rows = [dict(r) for r in await cursor.fetchall()]
        if not rows:
            break
        share_ids = {r["share_id"] for r in rows if isinstance(r.get("share_id"), int)}
        known = await _core_shares(core, share_ids)
        members = await _core_members(core, known)
        accepted: list[tuple] = []
        for row in rows:
            try:
                accepted.append(_validate_audit(row, known, members))
            except _Reject as rej:
                result.audit_rejected[rej.reason] += 1
        if accepted:
            await core.executemany(
                """INSERT INTO document_share_audit
                      (share_id, session_id, action, document_id, client_ip,
                       user_agent, detail, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                accepted,
            )
            await core.commit()
            result.audit_copied += len(accepted)
        # The cursor advances past rejected rows too.
        await _set_cursor(core, "audit", max(r["id"] for r in rows))
        if len(rows) < AUDIT_BATCH:
            break

    last = await get_cursor(core, "audit")
    await state.execute(
        "DELETE FROM audit WHERE id <= ? AND created_at < datetime('now', ?)",
        (last, f"-{AUDIT_RETENTION_HOURS} hours"),
    )
    await state.commit()


# ── Region translations ──────────────────────────────────────────


def _validate_region(row: dict, members: set[tuple[int, int]], text_cap: int) -> dict:
    share_id = _int(row.get("share_id"), "bad_share_id")
    document_id = _int(row.get("document_id"), "bad_document_id")
    if (share_id, document_id) not in members:
        raise _Reject("document_not_in_share")
    translated = row.get("translated_text")
    if translated is not None:
        if not isinstance(translated, str):
            raise _Reject("bad_translation")
        is_failure = translated.startswith("[failed: ")
        if len(translated) > (_FAILED_MARKER_MAX_CHARS if is_failure else text_cap):
            raise _Reject("translation_too_long")
    return {
        "share_id": share_id,
        "document_id": document_id,
        "page": _int(row.get("page"), "bad_page", minimum=1),
        "bbox_x": _fraction(row.get("bbox_x"), "bad_bbox"),
        "bbox_y": _fraction(row.get("bbox_y"), "bad_bbox"),
        "bbox_w": _fraction(row.get("bbox_w"), "bad_bbox"),
        "bbox_h": _fraction(row.get("bbox_h"), "bad_bbox"),
        "ocr_text": _opt_text(row.get("ocr_text"), "ocr_too_long", REGION_OCR_MAX_CHARS),
        "translated_text": translated,
        "ocr_provider_id": _opt_text(row.get("ocr_provider_id"), "bad_provider", 200),
        "llm_provider_id": _opt_text(row.get("llm_provider_id"), "bad_provider", 200),
        "llm_model": _opt_text(row.get("llm_model"), "bad_model", 200),
        "target_language": _opt_text(row.get("target_language"), "bad_language", 100) or "English",
        "created_at": _timestamp(row.get("created_at")),
        "thumbnail_path": row.get("thumbnail_path"),
    }


def _thumbnail_source(rel: object, share_id: int, document_id: int) -> Path | None:
    """Validated source path of a share thumbnail, or None when the row has
    none. Raises :class:`_Reject` for anything but a plain PNG file at the
    exact place the share writes it."""
    if rel is None:
        return None
    if not isinstance(rel, str):
        raise _Reject("bad_thumbnail_path")
    match = _THUMB_PATH.match(rel)
    if not match or int(match.group(1)) != share_id or int(match.group(2)) != document_id:
        raise _Reject("bad_thumbnail_path")
    root = state_dir()
    try:
        src = safe_vault_join(root, rel)
    except UnsafePathError:
        raise _Reject("bad_thumbnail_path")
    if src.is_symlink() or not src.is_file():
        raise _Reject("thumbnail_missing")
    size = src.stat().st_size
    if size > THUMBNAIL_MAX_BYTES or size < len(_PNG_MAGIC):
        raise _Reject("thumbnail_size")
    with src.open("rb") as fh:
        if fh.read(len(_PNG_MAGIC)) != _PNG_MAGIC:
            raise _Reject("thumbnail_not_png")
    return src


def _copy_thumbnail(src: Path, vault_root: Path, document_id: int) -> str:
    """Copy a validated thumbnail into the vault under a fresh name chosen
    by core. Returns the vault-relative path."""
    rel = f"region_translations/{document_id}/{uuid.uuid4().hex}.png"
    dest = safe_vault_join(vault_root, rel)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(f".{dest.name}.tmp")
    try:
        with src.open("rb") as fin, tmp.open("wb") as fout:
            shutil.copyfileobj(fin, fout, length=THUMBNAIL_MAX_BYTES + 1)
        if tmp.stat().st_size > THUMBNAIL_MAX_BYTES:
            raise _Reject("thumbnail_size")
        tmp.replace(dest)
    finally:
        tmp.unlink(missing_ok=True)
    return rel


async def _ingest_regions(
    core: aiosqlite.Connection, state: aiosqlite.Connection, result: IngestResult
) -> None:
    cfg = get_config()
    text_cap = max(1, int(cfg.share.max_translation_chars)) + _TRUNCATION_MARKER_CHARS
    vault_root = Path(cfg.vault.root_path)
    cursor = await state.execute(
        """SELECT * FROM region_translations
            WHERE finished_at IS NOT NULL AND core_id IS NULL
            ORDER BY id LIMIT ?""",
        (REGION_BATCH,),
    )
    rows = [dict(r) for r in await cursor.fetchall()]
    if not rows:
        return
    share_ids = {r["share_id"] for r in rows if isinstance(r.get("share_id"), int)}
    members = await _core_members(core, await _core_shares(core, share_ids))
    for row in rows:
        try:
            item = _validate_region(row, members, text_cap)
            src = _thumbnail_source(item["thumbnail_path"], item["share_id"], item["document_id"])
            thumb_rel = None
            if src is not None:
                thumb_rel = await asyncio.to_thread(
                    _copy_thumbnail, src, vault_root, item["document_id"]
                )
        except _Reject as rej:
            result.regions_rejected[rej.reason] += 1
            await state.execute(
                "UPDATE region_translations SET core_id = ? WHERE id = ?",
                (REGION_REJECTED, row["id"]),
            )
            await state.commit()
            continue
        cur = await core.execute(
            """INSERT INTO region_translations
                  (document_id, share_id, page, bbox_x, bbox_y, bbox_w, bbox_h,
                   ocr_text, translated_text, ocr_provider_id, llm_provider_id,
                   llm_model, thumbnail_path, target_language, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                item["document_id"],
                item["share_id"],
                item["page"],
                item["bbox_x"],
                item["bbox_y"],
                item["bbox_w"],
                item["bbox_h"],
                item["ocr_text"],
                item["translated_text"],
                item["ocr_provider_id"],
                item["llm_provider_id"],
                item["llm_model"],
                thumb_rel,
                item["target_language"],
                item["created_at"],
            ),
        )
        await core.commit()
        await state.execute(
            "UPDATE region_translations SET core_id = ? WHERE id = ?",
            (cur.lastrowid, row["id"]),
        )
        await state.commit()
        result.regions_copied += 1


# ── Self-revocation ──────────────────────────────────────────────


async def _ingest_self_revocations(
    core: aiosqlite.Connection, state: aiosqlite.Connection, result: IngestResult
) -> None:
    cursor = await state.execute(
        """SELECT share_id FROM share_state
            WHERE self_revoked_at IS NOT NULL AND self_revoke_ingested_at IS NULL"""
    )
    for (share_id,) in await cursor.fetchall():
        if isinstance(share_id, int) and share_id in await _core_shares(core, {share_id}):
            await revoke_share(core, share_id)
            result.self_revoked.append(share_id)
        await state.execute(
            "UPDATE share_state SET self_revoke_ingested_at = CURRENT_TIMESTAMP WHERE share_id = ?",
            (share_id,),
        )
        await state.commit()


# ── HTTP errors ──────────────────────────────────────────────────


def redact_path(path: str) -> str:
    """Replace long opaque path segments (share tokens) with ``{token}``."""
    return "/".join(
        "{token}" if _OPAQUE_SEGMENT.fullmatch(seg) else seg for seg in path.split("/")
    )


def _validate_http_error(row: dict) -> tuple:
    status = _int(row.get("status"), "bad_status")
    if not 400 <= status <= 599:
        raise _Reject("bad_status")
    method = row.get("method")
    if not isinstance(method, str) or method not in HTTP_METHODS:
        raise _Reject("bad_method")
    path = row.get("path")
    if not isinstance(path, str) or not path.startswith("/"):
        raise _Reject("bad_path")
    if not path.isprintable():
        raise _Reject("bad_path")
    path = redact_path(path[:HTTP_ERROR_PATH_MAX])
    client_ip = _opt_text(row.get("client_ip"), "bad_client_ip", 64)
    created_at = _timestamp(row.get("created_at"))
    details = json.dumps({"method": method, "path": path, "status": status})
    return (details, client_ip, created_at)


async def _ingest_http_errors(
    core: aiosqlite.Connection, state: aiosqlite.Connection, result: IngestResult
) -> None:
    seen = 0
    while seen < HTTP_ERROR_MAX_PER_RUN:
        last = await _cursor_for(core, state, "http_errors")
        cursor = await state.execute(
            """SELECT id, method, path, status, client_ip, created_at
                 FROM http_errors WHERE id > ? ORDER BY id LIMIT ?""",
            (last, HTTP_ERROR_BATCH),
        )
        rows = [dict(r) for r in await cursor.fetchall()]
        if not rows:
            break
        seen += len(rows)
        accepted: list[tuple] = []
        for row in rows:
            try:
                accepted.append(_validate_http_error(row))
            except _Reject as rej:
                result.http_errors_rejected[rej.reason] += 1
        if accepted:
            await core.executemany(
                """INSERT INTO audit_log
                      (user_id, action, resource_type, resource_id, details,
                       ip_address, created_at)
                   VALUES (NULL, 'http.error', 'share-http', NULL, ?, ?, ?)""",
                accepted,
            )
            await core.commit()
            result.http_errors_copied += len(accepted)
        top = max(r["id"] for r in rows)
        await _set_cursor(core, "http_errors", top)
        # Nothing reads ingested error rows on the share side.
        await state.execute("DELETE FROM http_errors WHERE id <= ?", (top,))
        await state.commit()
        if len(rows) < HTTP_ERROR_BATCH:
            break


# ── Entry point ──────────────────────────────────────────────────


async def _acquire() -> None:
    while not _INGEST_LOCK.acquire(blocking=False):
        await asyncio.sleep(0.02)


def _log(result: IngestResult) -> None:
    if result.audit_rejected:
        logger.warning(
            "Share ingestion rejected %d audit rows: %s",
            sum(result.audit_rejected.values()),
            dict(sorted(result.audit_rejected.items())),
        )
    if result.regions_rejected:
        logger.warning(
            "Share ingestion rejected %d region rows: %s",
            sum(result.regions_rejected.values()),
            dict(sorted(result.regions_rejected.items())),
        )
    if result.http_errors_rejected:
        logger.warning(
            "Share ingestion rejected %d HTTP error rows: %s",
            sum(result.http_errors_rejected.values()),
            dict(sorted(result.http_errors_rejected.items())),
        )
    if result.self_revoked:
        logger.info("Share ingestion revoked %d self-revoked shares", len(result.self_revoked))


async def run_ingestion(db_path: str | None = None) -> IngestResult:
    """Ingest the share state store into the core DB once.

    Serialized process-wide. Self-revocations run first so a share that
    locked itself is revoked in core before anything else of it is read.
    """
    result = IngestResult()
    await _acquire()
    try:
        async with open_db(db_path or get_db_path()) as core, open_state_db() as state:
            await _ingest_self_revocations(core, state, result)
            await _ingest_audit(core, state, result)
            await _ingest_regions(core, state, result)
            await _ingest_http_errors(core, state, result)
    finally:
        _INGEST_LOCK.release()
    _log(result)
    return result
