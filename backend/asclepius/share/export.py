"""Share export: the read-only snapshot core builds for the share container.

Core writes ``export.sqlite`` and ``files/`` into :func:`export_dir`. The
export holds only shares that are active at build time and, for their
documents, only the columns named in :mod:`asclepius.share.allowlist`
plus four file fields. The share container mounts the directory read-only
and opens ``export.sqlite`` with ``immutable=1``, so a published file is
never modified in place: every change is a new file renamed over the old
one.

Build steps (:func:`build_export`):

1. Read every exported row from core in one read transaction.
2. Resolve each document's vault file, hash the watermarkable ones
   (hashes cached by path, size and mtime) and name the copies
   ``files/<doc_id>-<sha12><ext>``.
3. Digest the full content. If it equals the digest of the published
   export, stop: nothing is written.
4. Otherwise copy new files, write ``export.sqlite.tmp``, fsync it,
   ``os.replace`` it onto ``export.sqlite``, fsync the directory where
   the platform allows it, then delete files no longer referenced.

Builds are serialized by a process-wide ``threading.Lock`` (see
:func:`_acquire_build_lock`), so the reconcile loop and request-driven
rebuilds never interleave, whatever event loop or thread they run on.

Nothing here logs document text, names, contacts or vault paths: only
counts, digests and exception class names.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import sqlite3
import threading
from dataclasses import dataclass, field
from pathlib import Path

import aiosqlite

from asclepius.config import get_config
from asclepius.db.connection import get_db_path, open_db
from asclepius.documents.service import (
    get_document_links,
    get_document_sections,
    get_related_records,
)
from asclepius.share.allowlist import DOCTOR_CHILD_FIELDS, DOCTOR_DOC_FIELDS, project
from asclepius.share.paths import export_db_path, export_dir
from asclepius.share.shares import share_documents
from asclepius.share.tokens import utcnow_iso
from asclepius.util.paths import UnsafePathError, safe_vault_join

logger = logging.getLogger(__name__)

# Format version of export.sqlite. Bump when a table or column changes so
# the share side can refuse an export it does not understand.
EXPORT_SCHEMA_VERSION = 1

# Seconds between reconcile builds. Read on every iteration so tests can
# shorten it.
RECONCILE_INTERVAL_SECONDS = 5.0

# File types the share surface can watermark. Only these are copied; any
# other type is exported with has_file=1 and file_ref NULL (the file route
# answers 415 for it).
WATERMARKABLE_EXTS = frozenset({".pdf", ".png", ".jpg", ".jpeg", ".tif", ".tiff"})

CHILD_TABLES: tuple[str, ...] = ("lab_results", "medications", "vaccinations")

EXPORT_DB_NAME = "export.sqlite"
_TMP_DB_NAME = "export.sqlite.tmp"

# ── Column lists. Derived from the allowlist so the export can never hold
# a column the allowlist does not name. ─────────────────────────────────

SHARE_COLUMNS: tuple[str, ...] = (
    "id",
    "token_hash",
    "patient_display_name",
    "recipient_label",
    "recipient_contact",
    "otp_delivery",
    "expires_at",
    "default_ocr_provider_id",
    "default_llm_provider_id",
)

DOC_EXTRA_COLUMNS: tuple[str, ...] = ("sort_key", "has_file", "file_ref", "file_ext")

SECTION_COLUMNS: tuple[str, ...] = (
    "id",
    "document_id",
    "section_index",
    "page_start",
    "page_end",
    "section_type",
    "summary_en",
)

LINK_COLUMNS: tuple[str, ...] = (
    "document_id",
    "id",
    "link_type",
    "created_at",
    "source_document_id",
    "target_document_id",
    "source_filename",
    "source_doc_type",
    "target_filename",
    "target_doc_type",
    "source_imaging_study_id",
    "source_modality",
    "source_body_part",
    "target_imaging_study_id",
    "target_modality",
    "target_body_part",
)

META_KEYS: tuple[str, ...] = (
    "export_version",
    "built_at",
    "schema_version",
    "digest",
    "translation_prompt",
)


def _ordered(fields: frozenset[str]) -> tuple[str, ...]:
    """``id`` first, then the rest sorted, so the layout is stable."""
    rest = sorted(f for f in fields if f != "id")
    return (("id",) if "id" in fields else ()) + tuple(rest)


def document_columns() -> tuple[str, ...]:
    """Columns of the exported ``documents`` table: the allowlist plus file fields."""
    return _ordered(DOCTOR_DOC_FIELDS) + DOC_EXTRA_COLUMNS


def child_columns(table: str) -> tuple[str, ...]:
    """Columns of an exported child table: ``document_id`` plus the allowlist."""
    return ("document_id",) + _ordered(DOCTOR_CHILD_FIELDS[table])


def export_tables() -> dict[str, tuple[str, ...]]:
    """Every table of export.sqlite with its columns, in creation order."""
    tables: dict[str, tuple[str, ...]] = {
        "meta": ("key", "value"),
        "shares": SHARE_COLUMNS,
        "share_documents": ("share_id", "document_id"),
        "documents": document_columns(),
    }
    for table in CHILD_TABLES:
        tables[table] = child_columns(table)
    tables["document_sections"] = SECTION_COLUMNS
    tables["document_links"] = LINK_COLUMNS
    return tables


# Declared types where they matter. Columns not listed carry no declared
# type, so SQLite stores the value exactly as core held it.
_DOC_TYPES = {
    "id": "INTEGER PRIMARY KEY",
    "page_count": "INTEGER",
    "has_file": "INTEGER NOT NULL",
}
_DOC_DEFAULT_TYPE = "TEXT"


def _q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _export_ddl(schema: str = "") -> str:
    """DDL of export.sqlite. With ``schema`` (e.g. ``"ex"``) every table and
    index is created in that attached schema instead of ``main``."""
    p = f"{schema}." if schema else ""
    doc_cols = ",\n  ".join(
        f"{_q(c)} {_DOC_TYPES.get(c, _DOC_DEFAULT_TYPE)}" for c in document_columns()
    )
    parts = [
        f"CREATE TABLE {p}meta (key TEXT PRIMARY KEY, value TEXT);",
        f"""CREATE TABLE {p}shares (
  id INTEGER PRIMARY KEY,
  token_hash TEXT NOT NULL UNIQUE,
  patient_display_name TEXT,
  recipient_label TEXT NOT NULL,
  recipient_contact TEXT,
  otp_delivery TEXT NOT NULL,
  expires_at TEXT NOT NULL,
  default_ocr_provider_id TEXT,
  default_llm_provider_id TEXT
);""",
        f"""CREATE TABLE {p}share_documents (
  share_id INTEGER NOT NULL,
  document_id INTEGER NOT NULL,
  PRIMARY KEY (share_id, document_id)
);
CREATE INDEX {p}idx_share_documents_doc ON share_documents(document_id);""",
        f"CREATE TABLE {p}documents (\n  {doc_cols}\n);",
    ]
    for table in CHILD_TABLES:
        cols = ",\n  ".join(
            "document_id INTEGER NOT NULL" if c == "document_id" else _q(c)
            for c in child_columns(table)
        )
        parts.append(f"CREATE TABLE {p}{table} (\n  {cols}\n);")
        parts.append(f"CREATE INDEX {p}idx_{table}_doc ON {table}(document_id);")
    parts.append(
        f"""CREATE TABLE {p}document_sections (
  id INTEGER, document_id INTEGER NOT NULL, section_index INTEGER,
  page_start INTEGER, page_end INTEGER, section_type TEXT, summary_en TEXT
);
CREATE INDEX {p}idx_document_sections_doc ON document_sections(document_id, section_index);"""
    )
    link_cols = ",\n  ".join(
        "document_id INTEGER NOT NULL" if c == "document_id" else _q(c) for c in LINK_COLUMNS
    )
    parts.append(f"CREATE TABLE {p}document_links (\n  {link_cols}\n);")
    parts.append(f"CREATE INDEX {p}idx_document_links_doc ON document_links(document_id);")
    return "\n".join(parts)


def empty_export_ddl(schema: str) -> str:
    """DDL for an empty export in an attached schema. The share connection
    attaches one when no export is published, so every share reads as
    unknown (fail closed) without a special case in the routes."""
    return _export_ddl(schema)


# ── Content collection (core DB, async) ──────────────────────────────


@dataclass
class _Content:
    shares: list[tuple] = field(default_factory=list)
    share_documents: list[tuple] = field(default_factory=list)
    # doc_id -> allowlisted fields + sort_key; file fields filled at publish
    documents: dict[int, dict] = field(default_factory=dict)
    # doc_id -> vault-relative file path (never exported)
    file_paths: dict[int, str | None] = field(default_factory=dict)
    children: dict[str, list[tuple]] = field(default_factory=dict)
    sections: list[tuple] = field(default_factory=list)
    links: list[tuple] = field(default_factory=list)
    translation_prompt: str | None = None


async def _collect(db: aiosqlite.Connection, now: str) -> _Content:
    content = _Content()
    cursor = await db.execute(
        """SELECT s.id, s.token_hash, s.patient_id, p.display_name AS patient_display_name,
                  s.recipient_label, s.recipient_contact, s.otp_delivery, s.expires_at,
                  s.default_ocr_provider_id, s.default_llm_provider_id
             FROM document_shares s
             LEFT JOIN patients p ON p.id = s.patient_id
            WHERE s.revoked_at IS NULL AND s.expires_at > ?
            ORDER BY s.id""",
        (now,),
    )
    share_rows = [dict(r) for r in await cursor.fetchall()]

    for share in share_rows:
        delivery = share["otp_delivery"]
        content.shares.append(
            (
                share["id"],
                share["token_hash"],
                share["patient_display_name"],
                share["recipient_label"],
                share["recipient_contact"] if delivery == "email" else None,
                delivery,
                share["expires_at"],
                share["default_ocr_provider_id"],
                share["default_llm_provider_id"],
            )
        )
        # Not the /me list projection: the export needs the full allowlist plus patient_id,
        # file_path and created_at.
        for doc in await share_documents(db, share["id"]):
            # Decision 5: a document moved to another patient after it
            # was shared leaves the share.
            if doc.get("patient_id") != share["patient_id"]:
                continue
            content.share_documents.append((share["id"], doc["id"]))
            if doc["id"] in content.documents:
                continue
            row = {k: doc.get(k) for k in DOCTOR_DOC_FIELDS}
            row["sort_key"] = (
                doc.get("event_date") or doc.get("issued_date") or doc.get("created_at")
            )
            content.documents[doc["id"]] = row
            content.file_paths[doc["id"]] = doc.get("file_path")
    content.share_documents.sort()

    doc_ids = sorted(content.documents)
    exported = set(doc_ids)
    for table in CHILD_TABLES:
        cols = child_columns(table)
        rows: list[tuple] = []
        for doc_id in doc_ids:
            fields = DOCTOR_CHILD_FIELDS[table]
            for rec in project(await get_related_records(db, table, doc_id), fields):
                rows.append(tuple(doc_id if c == "document_id" else rec.get(c) for c in cols))
        content.children[table] = rows

    for doc_id in doc_ids:
        for sec in await get_document_sections(db, doc_id):
            content.sections.append(
                tuple(doc_id if c == "document_id" else sec.get(c) for c in SECTION_COLUMNS)
            )
        for link in await get_document_links(db, doc_id):
            # Both ends must be exported; the per-share filter stays at
            # read time on the share side.
            if (
                link.get("source_document_id") not in exported
                or link.get("target_document_id") not in exported
            ):
                continue
            content.links.append(
                tuple(doc_id if c == "document_id" else link.get(c) for c in LINK_COLUMNS)
            )

    # Only the custom prompt, NULL without one (read_store's getter falls
    # back to the built-in default, which the share side applies itself).
    cursor = await db.execute(
        "SELECT prompt_text FROM custom_prompts WHERE prompt_key = 'translation'"
    )
    row = await cursor.fetchone()
    content.translation_prompt = row[0] if row else None
    return content


# ── File hashing (cached) ────────────────────────────────────────────

# (resolved path, size, mtime_ns) -> sha256 hex. Only touched under the
# build lock.
_hash_cache: dict[tuple[str, int, int], str] = {}

_CHUNK = 1024 * 1024


class _SourceChanged(Exception):
    """A vault file changed between hashing and copying; retry next build."""


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(_CHUNK):
            h.update(chunk)
    return h.hexdigest()


def _cache_key(path: Path) -> tuple[str, int, int]:
    st = path.stat()
    return (str(path), st.st_size, st.st_mtime_ns)


def _hash_cached(path: Path, used: set[tuple[str, int, int]]) -> str:
    key = _cache_key(path)
    used.add(key)
    digest = _hash_cache.get(key)
    if digest is None:
        digest = _sha256_file(path)
        _hash_cache[key] = digest
    return digest


def _forget_hash(path: Path) -> None:
    for key in [k for k in _hash_cache if k[0] == str(path)]:
        _hash_cache.pop(key, None)


def _fsync_file(path: Path) -> None:
    fd = os.open(path, os.O_RDWR | getattr(os, "O_BINARY", 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _fsync_dir(path: Path) -> None:
    """fsync a directory so a rename is durable. Not supported on Windows."""
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _copy_verified(src: Path, dest: Path, expected_sha: str) -> None:
    """Copy ``src`` to ``dest`` through a temp name, checking the bytes
    copied hash to ``expected_sha``."""
    tmp = dest.with_name(f".{dest.name}.tmp")
    h = hashlib.sha256()
    try:
        with src.open("rb") as fin, tmp.open("wb") as fout:
            while chunk := fin.read(_CHUNK):
                h.update(chunk)
                fout.write(chunk)
            fout.flush()
            os.fsync(fout.fileno())
        if h.hexdigest() != expected_sha:
            _forget_hash(src)
            raise _SourceChanged()
        os.replace(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)


# ── Publishing (sync, runs in a worker thread under the lock) ───────


def _read_published_meta(db_file: Path) -> dict[str, str | None]:
    if not db_file.is_file():
        return {}
    try:
        uri = db_file.resolve().as_uri() + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True)
        try:
            return {k: v for k, v in conn.execute("SELECT key, value FROM meta")}
        finally:
            conn.close()
    except sqlite3.Error:
        return {}


def _digest(content: _Content, documents: list[tuple], translation_prompt: str | None) -> str:
    payload = {
        "schema_version": EXPORT_SCHEMA_VERSION,
        "columns": export_tables(),
        "shares": content.shares,
        "share_documents": content.share_documents,
        "documents": documents,
        "children": content.children,
        "sections": content.sections,
        "links": content.links,
        "translation_prompt": translation_prompt,
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _write_db(tmp: Path, content: _Content, documents: list[tuple], meta: dict) -> None:
    for leftover in (tmp, tmp.with_name(tmp.name + "-journal")):
        leftover.unlink(missing_ok=True)
    conn = sqlite3.connect(str(tmp))
    try:
        conn.execute("PRAGMA journal_mode=DELETE")
        conn.executescript(_export_ddl())

        def _insert(table: str, cols: tuple[str, ...], rows: list[tuple]) -> None:
            if not rows:
                return
            sql = (
                f"INSERT INTO {table} ({', '.join(_q(c) for c in cols)}) "
                f"VALUES ({', '.join('?' for _ in cols)})"
            )
            conn.executemany(sql, rows)

        _insert("meta", ("key", "value"), [(k, meta[k]) for k in META_KEYS])
        _insert("shares", SHARE_COLUMNS, content.shares)
        _insert("share_documents", ("share_id", "document_id"), content.share_documents)
        _insert("documents", document_columns(), documents)
        for table in CHILD_TABLES:
            _insert(table, child_columns(table), content.children.get(table, []))
        _insert("document_sections", SECTION_COLUMNS, content.sections)
        _insert("document_links", LINK_COLUMNS, content.links)
        conn.commit()
    finally:
        conn.close()


def _publish(content: _Content, out_dir: Path, vault_root: Path) -> str:
    files_dir = out_dir / "files"
    db_file = out_dir / EXPORT_DB_NAME

    used_keys: set[tuple[str, int, int]] = set()
    sources: dict[str, tuple[Path, str]] = {}
    doc_cols = document_columns()
    documents: list[tuple] = []
    for doc_id in sorted(content.documents):
        row = dict(content.documents[doc_id])
        file_path = content.file_paths.get(doc_id)
        ext = Path(file_path).suffix.lower() if file_path else ""
        has_file, file_ref = 0, None
        if file_path:
            try:
                src = safe_vault_join(vault_root, file_path)
            except UnsafePathError:
                src = None
            if src is not None and src.is_file():
                has_file = 1
                if ext in WATERMARKABLE_EXTS:
                    sha = _hash_cached(src, used_keys)
                    name = f"{doc_id}-{sha[:12]}{ext}"
                    sources[name] = (src, sha)
                    file_ref = f"files/{name}"
        row["has_file"] = has_file
        row["file_ref"] = file_ref
        row["file_ext"] = ext or None
        documents.append(tuple(row.get(c) for c in doc_cols))

    # Keep the hash cache to the files this build saw.
    for key in [k for k in _hash_cache if k not in used_keys]:
        _hash_cache.pop(key, None)

    digest = _digest(content, documents, content.translation_prompt)
    published = _read_published_meta(db_file)
    if published.get("digest") == digest and all((files_dir / name).is_file() for name in sources):
        return digest

    files_dir.mkdir(parents=True, exist_ok=True)
    for name, (src, sha) in sources.items():
        dest = files_dir / name
        if not dest.is_file():
            _copy_verified(src, dest, sha)

    try:
        export_version = int(published.get("export_version") or 0) + 1
    except ValueError:
        export_version = 1
    meta = {
        "export_version": str(export_version),
        "built_at": utcnow_iso(),
        "schema_version": str(EXPORT_SCHEMA_VERSION),
        "digest": digest,
        "translation_prompt": content.translation_prompt,
    }
    tmp = out_dir / _TMP_DB_NAME
    try:
        _write_db(tmp, content, documents, meta)
        _fsync_file(tmp)
        os.replace(tmp, db_file)
    finally:
        tmp.unlink(missing_ok=True)
    _fsync_dir(out_dir)

    referenced = set(sources)
    for entry in files_dir.iterdir():
        if entry.name not in referenced and entry.is_file():
            entry.unlink(missing_ok=True)

    logger.info(
        "Share export published: version %d, %d shares, %d documents, %d files, digest %s",
        export_version,
        len(content.shares),
        len(documents),
        len(sources),
        digest[:12],
    )
    return digest


# ── Serialization ────────────────────────────────────────────────────

# Process-wide, so it holds across event loops (tests make several) and
# across threads (the publish phase runs in a worker thread). Acquired by
# polling from async code so the event loop never blocks on it.
_BUILD_LOCK = threading.Lock()
_LOCK_POLL_SECONDS = 0.02


async def _acquire_build_lock() -> None:
    while not _BUILD_LOCK.acquire(blocking=False):
        await asyncio.sleep(_LOCK_POLL_SECONDS)


def _publish_and_release(content: _Content, out_dir: Path, vault_root: Path) -> str:
    try:
        return _publish(content, out_dir, vault_root)
    finally:
        _BUILD_LOCK.release()


# ── Public API ───────────────────────────────────────────────────────


async def build_export(
    db_path: str | None = None,
    *,
    out_dir: Path | None = None,
    vault_root: Path | None = None,
) -> str:
    """Build the export from the core DB and publish it if it changed.

    Returns the digest of the export content. Serialized against every
    other build in the process. A cancelled caller never leaves a half
    written export: once the publish phase has started in its worker
    thread it runs to the end and releases the lock itself.
    """
    target_dir = Path(out_dir) if out_dir is not None else export_dir()
    root = Path(vault_root) if vault_root is not None else Path(get_config().vault.root_path)
    path = db_path or get_db_path()

    await _acquire_build_lock()
    handed_off = False
    try:
        async with open_db(path) as db:
            # One read transaction: a WAL snapshot, so the shares, their
            # documents and child rows come from the same instant.
            await db.execute("BEGIN")
            try:
                content = await _collect(db, utcnow_iso())
            finally:
                await db.rollback()
        target_dir.mkdir(parents=True, exist_ok=True)
        loop = asyncio.get_running_loop()
        fut = loop.run_in_executor(None, _publish_and_release, content, target_dir, root)
        handed_off = True
        # Shielded: cancelling the caller must not cancel the executor job
        # before it starts, or the lock would never be released.
        return await asyncio.shield(fut)
    except _SourceChanged:
        logger.info("Share export deferred: a shared file changed during the build")
        published = _read_published_meta(target_dir / EXPORT_DB_NAME)
        return published.get("digest") or ""
    finally:
        if not handed_off:
            _BUILD_LOCK.release()


def remove_export() -> None:
    """Delete the published ``export.sqlite`` (fail closed).

    With no export the share side answers every share as invalid. The next
    successful build publishes a fresh one. ``files/`` is left for that
    build's sweep.
    """
    db_file = export_db_path()
    db_file.unlink(missing_ok=True)
    db_file.with_name(db_file.name + "-journal").unlink(missing_ok=True)
    _fsync_dir(db_file.parent)


def published_digest() -> str | None:
    """Digest of the published export, or None when there is none."""
    return _read_published_meta(export_db_path()).get("digest")


def _describe(exc: BaseException) -> str:
    """Exception summary safe to log: class name and errno only. Messages
    can carry vault paths or row values."""
    name = type(exc).__name__
    errno = getattr(exc, "errno", None)
    return f"{name} (errno {errno})" if errno is not None else name


async def run_reconcile_loop() -> None:
    """Every :data:`RECONCILE_INTERVAL_SECONDS`: ingest the share state
    store into core, then rebuild the export.

    Ingestion runs first so a share that revoked itself is left out of the
    build in the same tick. The digest compare makes an unchanged build a
    no-op. Every exception is caught and logged so the loop never dies;
    only cancellation stops it.
    """
    from asclepius.share.ingest import run_ingestion

    while True:
        try:
            await run_ingestion()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # the loop must survive anything
            logger.error("Share state ingestion failed: %s", _describe(exc))
        try:
            await build_export()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # the loop must survive anything
            logger.error("Share export build failed: %s", _describe(exc))
        # share-settings.yaml for the share container; never raises.
        from asclepius.share.share_settings import reconcile_share_settings

        await reconcile_share_settings()
        await asyncio.sleep(RECONCILE_INTERVAL_SECONDS)
