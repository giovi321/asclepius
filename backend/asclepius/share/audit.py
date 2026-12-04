"""Share audit-log writes and the admin-side audit listing.

Leaf module (only depends on stdlib + aiosqlite) so any other share
module can import it without a circular dependency.

The share surface writes its audit rows into the share state store
(``audit``). Core copies them into ``document_share_audit`` during
ingestion (:mod:`asclepius.share.ingest`); the admin listing reads the
core rows plus the state rows not ingested yet.
"""

from __future__ import annotations

import json

import aiosqlite

# ── Audit ────────────────────────────────────────────────────────


async def write_audit(
    db: aiosqlite.Connection,
    *,
    share_id: int,
    action: str,
    session_id: str | None = None,
    document_id: int | None = None,
    client_ip: str | None = None,
    user_agent: str | None = None,
    detail: dict | None = None,
) -> None:
    """Append a row to the state store's ``audit`` table. Best-effort;
    never raises. ``db`` is the share connection (or a state connection)."""
    try:
        await db.execute(
            """INSERT INTO audit
                  (share_id, session_id, action, document_id,
                   client_ip, user_agent, detail)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (
                share_id,
                session_id,
                action,
                document_id,
                client_ip,
                (user_agent or "")[:500] or None,
                json.dumps(detail) if detail else None,
            ),
        )
        await db.commit()
    except Exception:
        # An audit write must never break the user-facing path.
        pass


# ── Audit listing for admin ──────────────────────────────────────


def _decode(rows) -> list[dict]:
    out: list[dict] = []
    for r in rows:
        item = dict(r)
        # Best-effort: parse stored JSON detail back into a dict for clients.
        if item.get("detail"):
            try:
                item["detail"] = json.loads(item["detail"])
            except json.JSONDecodeError:
                pass
        out.append(item)
    return out


async def list_audit(db: aiosqlite.Connection, share_id: int, limit: int = 200) -> list[dict]:
    """Ingested audit rows of a share from the core DB, newest first."""
    cursor = await db.execute(
        """SELECT id, action, session_id, document_id, client_ip, user_agent,
                  detail, created_at
             FROM document_share_audit
            WHERE share_id = ?
            ORDER BY id DESC
            LIMIT ?""",
        (share_id, limit),
    )
    return _decode(await cursor.fetchall())


async def list_pending_state_audit(
    state_db: aiosqlite.Connection, share_id: int, after_id: int, limit: int = 200
) -> list[dict]:
    """State-store audit rows of a share that core has not ingested yet
    (``id > after_id``, the core ingest cursor), newest first. Their ``id``
    is negated so it never collides with a core row id in the merged admin
    listing."""
    cursor = await state_db.execute(
        """SELECT -id AS id, action, session_id, document_id, client_ip, user_agent,
                  detail, created_at
             FROM audit
            WHERE share_id = ?
              AND id > ?
            ORDER BY audit.id DESC
            LIMIT ?""",
        (share_id, after_id, limit),
    )
    return _decode(await cursor.fetchall())
