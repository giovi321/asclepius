"""Record what a merge changed, list past merges, and undo them.

A merge deletes the source rows and repoints everything at the target, so the
original state cannot be derived afterwards. ``MergeRecord`` collects it while
``NormService`` merges, and ``norm_merges`` keeps it as local JSON: the source
rows, the ids of the aliases and records that moved, and the rows the merge
added. Undo only touches records that still point at the target. Anything
changed or deleted since is left alone and reported.
"""

import json
import sqlite3
from dataclasses import dataclass, field

import aiosqlite

# Columns copied from a document to its child rows by triggers (db/init.py).
# Updating documents.<col> changes them too, whatever they held before.
_TRIGGER_COPIES = {
    "doctor_id": ("encounters", "imaging_studies"),
    "facility_id": ("encounters", "imaging_studies"),
    "norm_specialty_id": ("encounters",),
}

# Foreign keys on doctor rows, checked before a deleted doctor is restored.
_MAIN_ROW_REFS = {"norm_specialty_id": "norm_specialties", "facility_id": "facilities"}

# Column that names a record in the undo report.
_LABEL_COLUMNS = {
    "doctors": "name",
    "lab_results": "test_name_original",
    "medical_events": "title",
}

HISTORY_LIMIT = 100


class UndoError(Exception):
    """The merge cannot be undone. The message is shown to the user."""


@dataclass
class MergeRecord:
    sources: list[dict] = field(default_factory=list)
    added_alias_ids: list[int] = field(default_factory=list)
    correction_ids: list[int] = field(default_factory=list)
    # (table, column, row id) -> value before the merge. The first one wins: in
    # a batch, a row can be touched more than once.
    links: dict[tuple[str, str, int], int | None] = field(default_factory=dict)
    # Set when the merge created its target: the row and its first aliases.
    created_target: dict | None = None

    def add_link(self, table: str, col: str, row_id: int, old: int | None) -> None:
        self.links.setdefault((table, col, row_id), old)

    def to_json(self) -> str:
        return json.dumps(
            {
                "sources": self.sources,
                "added_alias_ids": self.added_alias_ids,
                "correction_ids": self.correction_ids,
                "links": [[t, c, i, old] for (t, c, i), old in self.links.items()],
                "created_target": self.created_target,
            },
            default=str,
        )


async def _rows(db: aiosqlite.Connection, sql: str, params: tuple = ()) -> list[dict]:
    cursor = await db.execute(sql, params)
    names = [d[0] for d in cursor.description]
    return [dict(zip(names, tuple(r), strict=True)) for r in await cursor.fetchall()]


async def capture_source(
    db: aiosqlite.Connection,
    record: MergeRecord,
    *,
    main_table: str,
    alias_table: str,
    fk_col: str,
    ref_tables: list[tuple[str, str]],
    source_id: int,
    target_id: int,
) -> bool:
    """Record one source before it is merged. False if the source does not exist."""
    rows = await _rows(db, f"SELECT * FROM {main_table} WHERE id = ?", (source_id,))
    if not rows:
        return False
    aliases = await _rows(
        db, f"SELECT id, alias FROM {alias_table} WHERE {fk_col} = ?", (source_id,)
    )
    record.sources.append({"row": rows[0], "aliases": aliases})
    for table, col in ref_tables:
        for r in await _rows(db, f"SELECT id FROM {table} WHERE {col} = ?", (source_id,)):
            record.add_link(table, col, r["id"], source_id)
        if table != "documents":
            continue
        for child in _TRIGGER_COPIES.get(col, ()):
            children = await _rows(
                db,
                f"SELECT id, {col} AS old FROM {child} "
                f"WHERE document_id IN (SELECT id FROM documents WHERE {col} = ?) "
                f"AND {col} IS NOT ?",
                (source_id, target_id),
            )
            for r in children:
                record.add_link(child, col, r["id"], r["old"])
    return True


async def save(
    db: aiosqlite.Connection,
    record: MergeRecord,
    *,
    norm_type: str,
    main_table: str,
    target_id: int,
    user_id: int | None,
) -> int | None:
    """Store the record in the merge's own transaction. Returns the merge id."""
    if not record.sources:
        return None
    target = await _rows(
        db, f"SELECT canonical_display FROM {main_table} WHERE id = ?", (target_id,)
    )
    cursor = await db.execute(
        "INSERT INTO norm_merges (norm_type, target_id, target_display, snapshot, created_by) "
        "VALUES (?, ?, ?, ?, ?)",
        (
            norm_type,
            target_id,
            target[0]["canonical_display"] if target else None,
            record.to_json(),
            user_id,
        ),
    )
    return cursor.lastrowid


async def _exists(db: aiosqlite.Connection, table: str, row_id: int) -> bool:
    cursor = await db.execute(f"SELECT 1 FROM {table} WHERE id = ?", (row_id,))
    return await cursor.fetchone() is not None


async def _blocked_reason(db: aiosqlite.Connection, merge: dict, main_table: str) -> str | None:
    if await _exists(db, main_table, merge["target_id"]):
        return None
    later = await _rows(
        db,
        "SELECT snapshot FROM norm_merges WHERE norm_type = ? AND id > ? AND undone_at IS NULL",
        (merge["norm_type"], merge["id"]),
    )
    for m in later:
        if any(s["row"]["id"] == merge["target_id"] for s in json.loads(m["snapshot"])["sources"]):
            return "The merged entry was itself merged later. Undo that merge first."
    return "The entry these were merged into no longer exists."


async def _visible(
    db: aiosqlite.Connection, merge: dict, snapshot: dict, user_id: int, allowed: set[int] | None
) -> bool:
    """Non-admins see their own merges and those that only touch their patients."""
    if allowed is None or merge["created_by"] == user_id:
        return True
    by_table: dict[str, list[int]] = {}
    for table, _col, row_id, _old in snapshot["links"]:
        if table != "doctors":  # shared vocabulary, not a patient record
            by_table.setdefault(table, []).append(row_id)
    for table, ids in by_table.items():
        rows = await _rows(
            db,
            f"SELECT DISTINCT patient_id FROM {table} "
            "WHERE id IN (SELECT value FROM json_each(?))",
            (json.dumps(ids),),
        )
        if any(r["patient_id"] not in allowed for r in rows):
            return False
    return True


def _public_report(raw: str | None, allowed: set[int] | None) -> dict | None:
    """The undo report, with records of other patients reduced to a count."""
    if not raw:
        return None
    report = json.loads(raw)
    skipped = report.pop("skipped")
    shown = [s for s in skipped if allowed is None or s["patient_id"] in allowed]
    report["skipped"] = [
        {k: s[k] for k in ("table", "document_id", "reason", "label")} for s in shown
    ]
    report["skipped_hidden"] = len(skipped) - len(shown)
    return report


async def list_merges(
    db: aiosqlite.Connection,
    *,
    norm_type: str,
    main_table: str,
    user_id: int,
    allowed: set[int] | None,
) -> list[dict]:
    """Past merges of one type, newest first."""
    merges = await _rows(
        db,
        "SELECT m.*, c.username AS created_by_name, u.username AS undone_by_name "
        "FROM norm_merges m LEFT JOIN users c ON c.id = m.created_by "
        "LEFT JOIN users u ON u.id = m.undone_by "
        "WHERE m.norm_type = ? ORDER BY m.id DESC LIMIT ?",
        (norm_type, HISTORY_LIMIT),
    )
    result = []
    for m in merges:
        snapshot = json.loads(m["snapshot"])
        if not await _visible(db, m, snapshot, user_id, allowed):
            continue
        blocked = None if m["undone_at"] else await _blocked_reason(db, m, main_table)
        result.append(
            {
                "id": m["id"],
                "created_at": m["created_at"],
                "created_by": m["created_by_name"],
                "target_id": m["target_id"],
                "target_display": m["target_display"],
                "sources": [
                    {
                        "id": s["row"]["id"],
                        "canonical_code": s["row"].get("canonical_code"),
                        "canonical_display": s["row"].get("canonical_display")
                        or s["row"].get("name"),
                    }
                    for s in snapshot["sources"]
                ],
                "alias_count": sum(len(s["aliases"]) for s in snapshot["sources"]),
                "record_count": len(snapshot["links"]),
                "undone_at": m["undone_at"],
                "undone_by": m["undone_by_name"],
                "blocked_reason": blocked,
                "report": _public_report(m["undo_report"], allowed),
            }
        )
    return result


async def undo(
    db: aiosqlite.Connection,
    merge_id: int,
    *,
    norm_type: str,
    main_table: str,
    alias_table: str,
    fk_col: str,
    ref_tables: list[tuple[str, str]],
    user_id: int,
    allowed: set[int] | None,
) -> dict | None:
    """Undo one merge in a single transaction. None if it is not there or not visible."""
    if not db.in_transaction:
        # Take the write lock first, so two undo requests cannot both pass the check.
        await db.execute("BEGIN IMMEDIATE")
    try:
        report = await _undo(
            db,
            merge_id,
            norm_type,
            main_table,
            alias_table,
            fk_col,
            ref_tables,
            user_id,
            allowed,
        )
        await db.commit()
    except BaseException:
        await db.rollback()
        raise
    return _public_report(report, allowed)


async def _undo(
    db, merge_id, norm_type, main_table, alias_table, fk_col, ref_tables, user_id, allowed
) -> str | None:
    found = await _rows(
        db, "SELECT * FROM norm_merges WHERE id = ? AND norm_type = ?", (merge_id, norm_type)
    )
    if not found:
        return None
    merge = found[0]
    snapshot = json.loads(merge["snapshot"])
    if not await _visible(db, merge, snapshot, user_id, allowed):
        return None
    if merge["undone_at"]:
        raise UndoError("This merge was already undone.")
    blocked = await _blocked_reason(db, merge, main_table)
    if blocked:
        raise UndoError(blocked)
    target_id = merge["target_id"]
    skipped: list[dict] = []

    # 1. The source entries, with their original ids.
    for source in snapshot["sources"]:
        await _restore_row(db, main_table, source["row"], skipped)

    # 2. Aliases, and the rows the merge added.
    aliases_restored = 0
    for source in snapshot["sources"]:
        for alias in source["aliases"]:
            cursor = await db.execute(
                f"UPDATE {alias_table} SET {fk_col} = ? WHERE id = ? AND {fk_col} = ?",
                (source["row"]["id"], alias["id"], target_id),
            )
            if cursor.rowcount:
                aliases_restored += 1
            else:
                skipped.append(_skip("alias", None, None, "deleted", alias["alias"]))
    for alias_id in snapshot["added_alias_ids"]:
        await db.execute(
            f"DELETE FROM {alias_table} WHERE id = ? AND {fk_col} = ?", (alias_id, target_id)
        )
    for correction_id in snapshot["correction_ids"]:
        await db.execute("DELETE FROM extraction_corrections WHERE id = ?", (correction_id,))

    # 3. The links.
    records_restored = await _restore_links(db, snapshot["links"], main_table, target_id, skipped)

    # 4. A target the merge created, unless it is in use by now.
    target_removed = await _remove_created_target(
        db, snapshot["created_target"], main_table, alias_table, fk_col, ref_tables
    )

    report = json.dumps(
        {
            "aliases_restored": aliases_restored,
            "records_restored": records_restored,
            "target_removed": target_removed,
            "skipped": skipped,
        }
    )
    await db.execute(
        "UPDATE norm_merges SET undone_at = CURRENT_TIMESTAMP, undone_by = ?, undo_report = ? "
        "WHERE id = ?",
        (user_id, report, merge_id),
    )
    return report


def _skip(
    table: str, document_id: int | None, patient_id: int | None, reason: str, label: str | None
) -> dict:
    return {
        "table": table,
        "document_id": document_id,
        "patient_id": patient_id,
        "reason": reason,
        "label": label,
    }


async def _restore_row(
    db: aiosqlite.Connection, main_table: str, row: dict, skipped: list[dict]
) -> None:
    columns = {r["name"] for r in await _rows(db, f"PRAGMA table_info({main_table})")}
    values = {k: v for k, v in row.items() if k in columns}
    for col, table in _MAIN_ROW_REFS.items():
        if values.get(col) is not None and not await _exists(db, table, values[col]):
            values[col] = None
            skipped.append(_skip(main_table, None, None, "deleted", f"{row.get('name')}: {col}"))
    try:
        await db.execute(
            f"INSERT INTO {main_table} ({', '.join(values)}) "
            f"VALUES ({', '.join('?' * len(values))})",
            tuple(values.values()),
        )
    except sqlite3.IntegrityError as e:
        name = row.get("canonical_display") or row.get("name")
        raise UndoError(
            f'"{name}" cannot be restored: another entry now uses the code '
            f"'{row.get('canonical_code') or row.get('slug')}'. Change that code, then try again."
        ) from e


async def _restore_links(
    db: aiosqlite.Connection,
    links: list[list],
    main_table: str,
    target_id: int,
    skipped: list[dict],
) -> int:
    # Documents first: updating them fires the triggers that overwrite their
    # child rows. The values those rows hold now are put back after each update,
    # so that only the recorded links below change them.
    ordered = sorted(links, key=lambda link: link[0] != "documents")
    known: dict[int, bool] = {}
    restored = 0
    for table, col, row_id, old in ordered:
        rows = await _rows(db, f"SELECT * FROM {table} WHERE id = ?", (row_id,))
        if not rows:
            skipped.append(_skip(table, None, None, "deleted", None))
            continue
        row = rows[0]
        if old is not None and old not in known:
            known[old] = await _exists(db, main_table, old)
        if row[col] != target_id or (old is not None and not known[old]):
            document_id = row_id if table == "documents" else row.get("document_id")
            label = row.get(_LABEL_COLUMNS.get(table, ""))
            skipped.append(_skip(table, document_id, row.get("patient_id"), "changed", label))
            continue
        children = []
        if table == "documents":
            for child in _TRIGGER_COPIES.get(col, ()):
                for c in await _rows(
                    db, f"SELECT id, {col} AS now FROM {child} WHERE document_id = ?", (row_id,)
                ):
                    children.append((child, c["id"], c["now"]))
        await db.execute(f"UPDATE {table} SET {col} = ? WHERE id = ?", (old, row_id))
        for child, child_id, now in children:
            await db.execute(f"UPDATE {child} SET {col} = ? WHERE id = ?", (now, child_id))
        restored += 1
    return restored


async def _remove_created_target(
    db: aiosqlite.Connection,
    created: dict | None,
    main_table: str,
    alias_table: str,
    fk_col: str,
    ref_tables: list[tuple[str, str]],
) -> bool:
    if not created:
        return False
    target_id = created["row"]["id"]
    if await _rows(db, f"SELECT * FROM {main_table} WHERE id = ?", (target_id,)) != [
        created["row"]
    ]:
        return False
    aliases = await _rows(db, f"SELECT id FROM {alias_table} WHERE {fk_col} = ?", (target_id,))
    if {a["id"] for a in aliases} - set(created["alias_ids"]):
        return False
    for table, col in ref_tables:
        if await _rows(db, f"SELECT 1 AS x FROM {table} WHERE {col} = ? LIMIT 1", (target_id,)):
            return False
    await db.execute("SAVEPOINT remove_target")
    try:
        await db.execute(f"DELETE FROM {alias_table} WHERE {fk_col} = ?", (target_id,))
        await db.execute(f"DELETE FROM {main_table} WHERE id = ?", (target_id,))
    except sqlite3.IntegrityError:
        await db.execute("ROLLBACK TO remove_target")
        return False
    finally:
        await db.execute("RELEASE remove_target")
    return True
