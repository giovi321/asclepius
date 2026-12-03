"""Sanitize and execute LLM-generated SQL for chat RAG.

Security model for LLM-generated SQL. The SQL is attacker-influenced (the
chat message steers the model, and so can a planted document), so the
boundary is enforced by SQLite itself, not by matching text:

- :func:`sanitize_sql` is a cheap pre-filter only: it strips comments,
  rejects multi-statement input and write/DDL keywords, and caps ``LIMIT``.
  Text matching is not a security boundary (quoted identifiers, comma
  joins and ``OR 1=1`` all walked past the old checks).
- :func:`execute_safe_sql` runs the statement on a separate connection
  opened ``mode=ro`` and locked with ``PRAGMA query_only``.
- Patient scope: for a patient chat, every patient-bearing table is copied
  into a TEMP table of the same name holding only that patient's rows.
  Unqualified names resolve to TEMP first, so the model's SQL only ever
  sees the one patient, whatever its ``WHERE`` clause says.
- A ``sqlite3`` authorizer allows ``SELECT`` and reads of allowlisted
  tables only: the TEMP copies plus shared reference tables (facilities,
  doctors, normalization tables). Reading the real ``main`` copy of a
  patient table, ``users``, ``sessions`` or any other table is denied.
- A progress handler aborts statements that run longer than
  :data:`STATEMENT_TIMEOUT_SECONDS`, and results are capped at
  :data:`MAX_RESULT_ROWS`.
"""

import asyncio
import logging
import re
import sqlite3
import time

import aiosqlite

logger = logging.getLogger(__name__)

# Dangerous SQL patterns — block all write/DDL/engine operations. Checked
# after comment stripping so ``/*INSERT*/`` style attempts cannot hide.
FORBIDDEN_PATTERNS = re.compile(
    r"\b(INSERT|UPDATE|DELETE|DROP|ALTER|CREATE|TRUNCATE|GRANT|REVOKE|ATTACH|DETACH|REPLACE|PRAGMA|VACUUM|REINDEX|ANALYZE|EXPLAIN)\b",
    re.IGNORECASE,
)

# Match SQL line comments (``-- ...``) and block comments (``/* ... */``).
_COMMENT_RE = re.compile(r"(--[^\n]*|/\*.*?\*/)", re.DOTALL)


def _strip_comments(sql: str) -> str:
    """Remove SQL comments so keyword blocklists cannot be bypassed."""
    return _COMMENT_RE.sub(" ", sql)


# Whitelist of tables the LLM is allowed to query
ALLOWED_TABLES = {
    "documents",
    "patients",
    "facilities",
    "doctors",
    "document_links",
    "lab_results",
    "encounters",
    "medications",
    "vaccinations",
    "imaging_studies",
    "norm_lab_tests",
    "norm_lab_test_aliases",
    "norm_diagnoses",
    "norm_diagnosis_aliases",
    "norm_medications",
    "norm_medication_aliases",
    "norm_specialties",
    "norm_specialty_aliases",
    "medical_events",
    "document_event_links",
    "document_sections",
    "invoice_items",
}

# Maximum rows the LLM query can return
MAX_RESULT_ROWS = 100

# Wall-clock budget for one LLM-generated statement.
STATEMENT_TIMEOUT_SECONDS = 5.0

# Patient-bearing tables and how to cut them down to one patient. Each is
# staged as ``CREATE TEMP TABLE <name> AS <select>`` with the patient id bound
# as ``?`` (once per placeholder).
_DOCS_OF_PATIENT = "SELECT id FROM main.documents WHERE patient_id = ?"
PATIENT_SCOPED_TABLES: dict[str, str] = {
    "patients": "SELECT * FROM main.patients WHERE id = ?",
    "documents": "SELECT * FROM main.documents WHERE patient_id = ?",
    "lab_results": "SELECT * FROM main.lab_results WHERE patient_id = ?",
    "encounters": "SELECT * FROM main.encounters WHERE patient_id = ?",
    "medications": "SELECT * FROM main.medications WHERE patient_id = ?",
    "vaccinations": "SELECT * FROM main.vaccinations WHERE patient_id = ?",
    "imaging_studies": "SELECT * FROM main.imaging_studies WHERE patient_id = ?",
    "medical_events": "SELECT * FROM main.medical_events WHERE patient_id = ?",
    "invoice_items": f"SELECT * FROM main.invoice_items WHERE document_id IN ({_DOCS_OF_PATIENT})",
    "document_links": (
        "SELECT * FROM main.document_links "
        f"WHERE source_document_id IN ({_DOCS_OF_PATIENT}) "
        f"AND target_document_id IN ({_DOCS_OF_PATIENT})"
    ),
    "document_event_links": (
        f"SELECT * FROM main.document_event_links WHERE document_id IN ({_DOCS_OF_PATIENT})"
    ),
    "document_sections": (
        f"SELECT * FROM main.document_sections WHERE document_id IN ({_DOCS_OF_PATIENT})"
    ),
}

# Shared reference data, readable in every chat.
REFERENCE_TABLES = frozenset(ALLOWED_TABLES - set(PATIENT_SCOPED_TABLES))

# SQL functions the model may not call (file access, extension loading,
# unbounded allocations).
_DENIED_FUNCTIONS = frozenset(
    {
        "load_extension",
        "readfile",
        "writefile",
        "edit",
        "fts3_tokenizer",
        "randomblob",
        "zeroblob",
    }
)

_SQLITE_SELECT = sqlite3.SQLITE_SELECT
_SQLITE_READ = sqlite3.SQLITE_READ
_SQLITE_FUNCTION = getattr(sqlite3, "SQLITE_FUNCTION", 31)
_SQLITE_RECURSIVE = getattr(sqlite3, "SQLITE_RECURSIVE", 33)


def sanitize_sql(sql: str, patient_id: int | None) -> str | None:
    """Validate and sanitise an LLM-generated SQL query.

    Returns the sanitised SQL string, or ``None`` if the query is rejected.
    The return value is not yet parameterised — that happens in
    :func:`execute_safe_sql`, which is responsible for binding the patient
    id and enforcing the savepoint-scoped read.
    """
    if not sql or not sql.strip():
        return None

    sql = _strip_comments(sql).strip().rstrip(";")

    if FORBIDDEN_PATTERNS.search(sql):
        logger.warning("SQL blocked: contains forbidden pattern")
        return None

    upper = sql.upper().lstrip()
    if not (upper.startswith("SELECT") or upper.startswith("WITH")):
        logger.warning("SQL blocked: does not start with SELECT/WITH")
        return None

    if ";" in sql:
        logger.warning("SQL blocked: contains semicolon (multi-statement)")
        return None

    table_pattern = re.compile(r"\b(?:FROM|JOIN)\s+([A-Za-z_][A-Za-z0-9_]*)", re.IGNORECASE)
    referenced_tables = {t.lower() for t in table_pattern.findall(sql)}
    disallowed = referenced_tables - ALLOWED_TABLES
    if disallowed:
        logger.warning("SQL blocked: references disallowed tables: %s", disallowed)
        return None

    if re.search(r"\bsqlite_[a-z_]+\b", sql, re.IGNORECASE):
        logger.warning("SQL blocked: references sqlite_* internal table")
        return None

    if patient_id is not None and "patient_id" not in sql.lower():
        logger.warning("SQL blocked: missing patient_id filter for patient-scoped query")
        return None

    if "LIMIT" not in sql.upper():
        sql += f" LIMIT {MAX_RESULT_ROWS}"
    else:
        limit_match = re.search(r"LIMIT\s+(\d+)", sql, re.IGNORECASE)
        if limit_match:
            existing_limit = int(limit_match.group(1))
            if existing_limit > MAX_RESULT_ROWS:
                sql = sql[: limit_match.start(1)] + str(MAX_RESULT_ROWS) + sql[limit_match.end(1) :]

    return sql


def _make_authorizer(scoped: bool):
    """Authorizer: plain ``SELECT`` over allowlisted tables, nothing else."""
    temp_ok = frozenset(PATIENT_SCOPED_TABLES) if scoped else frozenset()
    main_ok = REFERENCE_TABLES if scoped else frozenset(ALLOWED_TABLES)

    def authorize(action, arg1, arg2, db_name, _source):
        if action == _SQLITE_SELECT or action == _SQLITE_RECURSIVE:
            return sqlite3.SQLITE_OK
        if action == _SQLITE_READ:
            table = (arg1 or "").lower()
            if db_name is None:
                # Column-less table access (``count(*)``, rowid probe) on an
                # unqualified name carries no schema. Resolve it the way
                # SQLite does: TEMP first, then main.
                db_name = "temp" if table in temp_ok else "main"
            if db_name == "temp" and table in temp_ok:
                return sqlite3.SQLITE_OK
            if db_name == "main" and table in main_ok:
                return sqlite3.SQLITE_OK
            return sqlite3.SQLITE_DENY
        if action == _SQLITE_FUNCTION:
            if (arg2 or "").lower() in _DENIED_FUNCTIONS:
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK
        return sqlite3.SQLITE_DENY

    return authorize


def _run_sandboxed(
    db_path: str,
    sql: str,
    params: list,
    patient_id: int | None,
    timeout_seconds: float,
) -> list[dict]:
    """Run ``sql`` on a read-only, patient-scoped, authorizer-guarded connection."""
    from asclepius.db.connection import connect_readonly

    conn = connect_readonly(db_path)
    try:
        scoped = patient_id is not None
        if scoped:
            pid = int(patient_id)
            for table, select in PATIENT_SCOPED_TABLES.items():
                conn.execute(
                    f"CREATE TEMP TABLE {table} AS {select}",
                    [pid] * select.count("?"),
                )
        conn.execute("PRAGMA query_only = ON")
        # Cap string/blob size for the model's statement (``printf`` /
        # ``replace`` blow-ups). Set after staging so long OCR texts still copy.
        if hasattr(conn, "setlimit"):
            conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 16_000_000)
        conn.set_authorizer(_make_authorizer(scoped))

        deadline = time.monotonic() + timeout_seconds
        conn.set_progress_handler(lambda: 1 if time.monotonic() > deadline else 0, 1000)

        cursor = conn.execute(sql, params)
        columns = [c[0] for c in (cursor.description or [])]
        rows = cursor.fetchmany(MAX_RESULT_ROWS)
        return [dict(zip(columns, row)) for row in rows]
    finally:
        conn.close()


async def _main_db_path(db: aiosqlite.Connection) -> str | None:
    """File path of ``db``'s main database (None for in-memory)."""
    cursor = await db.execute("PRAGMA database_list")
    for row in await cursor.fetchall():
        if row[1] == "main":
            return row[2] or None
    return None


async def execute_safe_sql(
    db: aiosqlite.Connection,
    sql: str,
    patient_id: int | None,
    *,
    allow_unscoped: bool = False,
    timeout_seconds: float = STATEMENT_TIMEOUT_SECONDS,
) -> list[dict] | None:
    """Execute LLM-generated SQL inside the read-only sandbox.

    With a ``patient_id`` the statement only ever sees that patient's rows
    (see module docstring). Without one it runs over the full allowlisted
    tables, which only an admin may do: callers pass ``allow_unscoped`` for
    that case, otherwise the query is refused. Returns ``None`` when the
    statement is refused, fails, or times out.
    """
    if patient_id is None and not allow_unscoped:
        logger.warning("Chat SQL refused: no patient scope for a non-admin caller")
        return None

    params: list = []
    if patient_id is not None:
        # Kept so model output written as ``patient_id = ?`` still binds.
        # Not a security control: the TEMP copies already hold one patient.
        sql = re.sub(
            r"patient_id\s*=\s*(?:'?\d+'?|\?)",
            "patient_id = ?",
            sql,
            flags=re.IGNORECASE,
        )
        params = [patient_id] * sql.lower().count("patient_id = ?")

    db_path = await _main_db_path(db)
    if not db_path:
        logger.warning("Chat SQL refused: database has no file path")
        return None
    try:
        return await asyncio.to_thread(
            _run_sandboxed, db_path, sql, params, patient_id, timeout_seconds
        )
    except Exception as e:
        logger.warning("Chat SQL execution failed: %s - Query: %s", e, sql[:200])
        return None
