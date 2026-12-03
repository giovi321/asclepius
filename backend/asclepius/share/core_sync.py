"""Core-side writes into the share state store and synchronous rebuilds.

Called by the admin share routes and the document routes, in the request,
so a change the doctor must not outlive (revoke, purge, a shared document
deleted or moved) reaches the share surface before the admin gets the
response, without waiting for the reconcile loop.

Revocation has two independent channels: a ``core_revocations`` row (and
the share's sessions revoked) in the state store, and an export rebuilt
without the share. When the rebuild fails the export is removed, so every
share request fails closed until the next good build.
"""

from __future__ import annotations

import logging
import shutil

import aiosqlite

from asclepius.share.export import _describe, build_export, remove_export
from asclepius.share.paths import state_thumbnails_dir
from asclepius.share.sessions import revoke_sessions_for_share
from asclepius.share.state import open_state_db
from asclepius.share.tokens import utcnow_iso

logger = logging.getLogger(__name__)

# State tables keyed by ``share_id`` that a purge empties for the share.
_STATE_SHARE_TABLES: tuple[str, ...] = (
    "otps",
    "sessions",
    "session_queue",
    "audit",
    "region_translations",
    "share_state",
    "core_revocations",
)


async def rebuild_export() -> bool:
    """Rebuild the export now. Returns False (and logs) when it failed."""
    try:
        await build_export()
        return True
    except Exception as exc:
        logger.error("Share export rebuild failed: %s", _describe(exc))
        return False


async def rebuild_export_or_fail_closed() -> bool:
    """Rebuild the export now; on failure remove it so the share surface
    serves no share at all. Returns False when the rebuild failed."""
    if await rebuild_export():
        return True
    try:
        remove_export()
    except Exception as exc:
        logger.error("Share export removal failed: %s", _describe(exc))
    return False


async def record_core_revocation(share_id: int) -> bool:
    """Write the ``core_revocations`` row of a share and revoke its sessions
    and queue rows in the state store. Returns False (and logs) on failure;
    the export rebuild is the second channel."""
    try:
        async with open_state_db() as state:
            await state.execute(
                """INSERT INTO core_revocations (share_id, revoked_at) VALUES (?, ?)
                   ON CONFLICT(share_id) DO NOTHING""",
                (share_id, utcnow_iso()),
            )
            await state.execute("DELETE FROM session_queue WHERE share_id = ?", (share_id,))
            await state.commit()
            await revoke_sessions_for_share(state, share_id)
        return True
    except Exception as exc:
        logger.error("Share state revocation write failed: %s", _describe(exc))
        return False


async def purge_share_state(share_id: int) -> bool:
    """Delete every state row and thumbnail of a share. Returns False (and
    logs) on failure."""
    ok = True
    try:
        async with open_state_db() as state:
            for table in _STATE_SHARE_TABLES:
                await state.execute(f"DELETE FROM {table} WHERE share_id = ?", (share_id,))
            await state.commit()
    except Exception as exc:
        logger.error("Share state purge failed: %s", _describe(exc))
        ok = False
    thumbs = state_thumbnails_dir() / str(int(share_id))
    try:
        if thumbs.is_dir() and not thumbs.is_symlink():
            shutil.rmtree(thumbs)
    except OSError as exc:
        logger.error("Share thumbnail purge failed: %s", _describe(exc))
        ok = False
    return ok


async def document_in_active_share(db: aiosqlite.Connection, doc_id: int) -> bool:
    """True when the document is a member of a share that is not revoked
    and not expired, so a change to it must rebuild the export now."""
    cursor = await db.execute(
        """SELECT EXISTS (
               SELECT 1 FROM document_share_documents dsd
                 JOIN document_shares s ON s.id = dsd.share_id
                WHERE dsd.document_id = ?
                  AND s.revoked_at IS NULL
                  AND s.expires_at > ?)""",
        (doc_id, utcnow_iso()),
    )
    row = await cursor.fetchone()
    return bool(row and row[0])


# ── One-time copy of pre-split share state ───────────────────────

# ``schema_migrations`` key of :func:`copy_legacy_state`.
LEGACY_STATE_COPY_KEY = "share_state_copy_v1"


def _in(ids: list[int]) -> str:
    return ",".join("?" * len(ids))


async def copy_legacy_state(core: aiosqlite.Connection) -> None:
    """Copy the live share state of active shares from the core DB into the
    state store: pending OTPs, live sessions, queue rows and the failure
    counter and lock. Runs once per core DB (``_run_once``); the core rows
    stay where they are, unused.

    All state inserts commit in one transaction, so a failure leaves the
    state store untouched and the next start retries. The OTP key is
    unchanged, so copied codes keep working.
    """
    now = utcnow_iso()
    cursor = await core.execute(
        """SELECT id, consecutive_otp_failures, otp_locked_until
             FROM document_shares
            WHERE revoked_at IS NULL AND expires_at > ?""",
        (now,),
    )
    shares = [tuple(r) for r in await cursor.fetchall()]
    if not shares:
        return
    ids = [s[0] for s in shares]
    cursor = await core.execute(
        f"""SELECT share_id, otp_hash, otp_clear, expires_at, attempts, consumed_at, created_at
              FROM document_share_otps
             WHERE share_id IN ({_in(ids)}) AND consumed_at IS NULL AND expires_at > ?
             ORDER BY id""",
        (*ids, now),
    )
    otps = [tuple(r) for r in await cursor.fetchall()]
    cursor = await core.execute(
        f"""SELECT id, share_id, expires_at, revoked_at, last_seen_at, client_ip,
                   user_agent, created_at
              FROM document_share_sessions
             WHERE share_id IN ({_in(ids)}) AND revoked_at IS NULL AND expires_at > ?""",
        (*ids, now),
    )
    sessions = [tuple(r) for r in await cursor.fetchall()]
    cursor = await core.execute(
        f"""SELECT id, share_id, expires_at, client_ip, user_agent, created_at
              FROM document_share_session_queue
             WHERE share_id IN ({_in(ids)}) AND expires_at > ?""",
        (*ids, now),
    )
    queue = [tuple(r) for r in await cursor.fetchall()]

    async with open_state_db() as state:
        await state.executemany(
            """INSERT OR IGNORE INTO share_state
                  (share_id, consecutive_otp_failures, otp_locked_until)
               VALUES (?, COALESCE(?, 0), ?)""",
            shares,
        )
        await state.executemany(
            """INSERT INTO otps
                  (share_id, otp_hash, otp_clear, expires_at, attempts, consumed_at, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            otps,
        )
        await state.executemany(
            """INSERT OR IGNORE INTO sessions
                  (id, share_id, expires_at, revoked_at, last_seen_at, client_ip,
                   user_agent, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            sessions,
        )
        await state.executemany(
            """INSERT OR IGNORE INTO session_queue
                  (id, share_id, expires_at, client_ip, user_agent, created_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            queue,
        )
        await state.commit()
    logger.info(
        "Copied share state of %d active shares into the state store "
        "(%d OTPs, %d sessions, %d queue rows)",
        len(shares),
        len(otps),
        len(sessions),
        len(queue),
    )
