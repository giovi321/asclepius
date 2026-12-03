"""Schema of the share state store (``state.sqlite``).

The state store holds the share surface's runtime state: OTPs, doctor
sessions, the single-session queue, failure counters, audit rows, the
share's own region translations and HTTP error rows. The share container
writes it; core reads it for live admin views and ingests the durable
parts. Columns mirror the core tables they replace (``document_share_otps``,
``document_share_sessions``, ``document_share_session_queue``,
``document_share_audit``, ``region_translations``) so the share-side SQL
stays close to today's.

No foreign keys point at the export: the export is replaced as a whole
file, so cross-file constraints cannot hold. Core cleans up by
``share_id`` on purge. Every row here is untrusted input for core.

Both sides run :func:`ensure_state_schema` at start; it only uses
``IF NOT EXISTS`` and is safe to call repeatedly.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncGenerator

import aiosqlite

from asclepius.db.connection import open_db
from asclepius.share.paths import state_db_path

STATE_SCHEMA = """
CREATE TABLE IF NOT EXISTS share_state (
    share_id INTEGER PRIMARY KEY,
    consecutive_otp_failures INTEGER NOT NULL DEFAULT 0,
    otp_locked_until DATETIME,
    self_revoked_at DATETIME,
    self_revoke_ingested_at DATETIME
);

CREATE TABLE IF NOT EXISTS otps (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    share_id INTEGER NOT NULL,
    otp_hash TEXT NOT NULL,
    otp_clear TEXT,
    expires_at DATETIME NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    consumed_at DATETIME,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_otps_share ON otps(share_id, created_at DESC);

CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    share_id INTEGER NOT NULL,
    expires_at DATETIME NOT NULL,
    revoked_at DATETIME,
    last_seen_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    client_ip TEXT,
    user_agent TEXT,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_sessions_share ON sessions(share_id);
CREATE INDEX IF NOT EXISTS idx_sessions_active ON sessions(revoked_at, expires_at);

CREATE TABLE IF NOT EXISTS session_queue (
    id TEXT PRIMARY KEY,
    share_id INTEGER NOT NULL,
    expires_at DATETIME NOT NULL,
    client_ip TEXT,
    user_agent TEXT,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_session_queue_share ON session_queue(share_id, expires_at);

CREATE TABLE IF NOT EXISTS audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    share_id INTEGER NOT NULL,
    session_id TEXT,
    action TEXT NOT NULL,
    document_id INTEGER,
    client_ip TEXT,
    user_agent TEXT,
    detail TEXT,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_audit_share ON audit(share_id, id DESC);
CREATE INDEX IF NOT EXISTS idx_audit_share_action ON audit(share_id, action, created_at);
CREATE INDEX IF NOT EXISTS idx_audit_created ON audit(created_at);

CREATE TABLE IF NOT EXISTS region_translations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    share_id INTEGER NOT NULL,
    document_id INTEGER NOT NULL,
    page INTEGER NOT NULL,
    bbox_x REAL NOT NULL,
    bbox_y REAL NOT NULL,
    bbox_w REAL NOT NULL,
    bbox_h REAL NOT NULL,
    ocr_text TEXT,
    translated_text TEXT,
    ocr_provider_id TEXT,
    llm_provider_id TEXT,
    llm_model TEXT,
    thumbnail_path TEXT,
    target_language TEXT NOT NULL DEFAULT 'English',
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    finished_at DATETIME,
    core_id INTEGER
);
CREATE INDEX IF NOT EXISTS idx_region_translations_share
    ON region_translations(share_id, document_id, id DESC);
CREATE INDEX IF NOT EXISTS idx_region_translations_ingest
    ON region_translations(core_id, finished_at);

CREATE TABLE IF NOT EXISTS http_errors (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    method TEXT,
    path TEXT,
    status INTEGER,
    client_ip TEXT,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS core_revocations (
    share_id INTEGER PRIMARY KEY,
    revoked_at DATETIME NOT NULL
);

CREATE TABLE IF NOT EXISTS ingest_cursor (
    name TEXT PRIMARY KEY,
    last_id INTEGER NOT NULL
);
"""

# Tables the state store holds, in schema order. Tests compare against it.
STATE_TABLES: tuple[str, ...] = (
    "share_state",
    "otps",
    "sessions",
    "session_queue",
    "audit",
    "region_translations",
    "http_errors",
    "core_revocations",
    "ingest_cursor",
)


async def ensure_state_schema(path: str | Path | None = None) -> None:
    """Create the state store schema if missing. Idempotent.

    Opens the file through :func:`open_db`, which puts it in WAL mode
    (persistent for the file) with the usual PRAGMAs.
    """
    target = Path(path) if path is not None else state_db_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    async with open_db(str(target)) as db:
        await db.executescript(STATE_SCHEMA)
        await db.commit()


@asynccontextmanager
async def open_state_db(
    path: str | Path | None = None,
) -> AsyncGenerator[aiosqlite.Connection, None]:
    """Open a PRAGMA-correct connection to the state store."""
    target = Path(path) if path is not None else state_db_path()
    async with open_db(str(target)) as db:
        yield db
