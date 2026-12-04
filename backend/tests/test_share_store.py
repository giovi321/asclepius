"""Seams between the doctor-share routes and the share stores.

The doctor and public share routes read shared content only through
``asclepius.share.read_store`` and write region rows only through
``asclepius.share.regions``. These tests pin that: no SQL in the route
modules, no direct use of the core document service, and the read
store's document shape stays inside the allowlist.
"""

from __future__ import annotations

import asyncio
import re
from pathlib import Path

from fastapi.testclient import TestClient

from asclepius.share.allowlist import DOCTOR_DOC_FIELDS, DOCTOR_LIST_FIELDS
from tests.test_share_e2e import _seed_minimal
from tests.test_share_hardening import CSRF, _login_doctor

_SHARE_DIR = Path(__file__).resolve().parents[1] / "asclepius" / "share"
_SQL = re.compile(r"\b(SELECT|INSERT|UPDATE)\b")


def test_route_modules_hold_no_sql_and_no_document_service():
    for name in ("doctor_routes.py", "public_routes.py"):
        source = (_SHARE_DIR / name).read_text(encoding="utf-8")
        assert not _SQL.search(source), f"SQL keyword in {name}"
        assert "documents.service" not in source, f"documents.service import in {name}"


def test_shared_document_keys_within_allowlist(share_app):
    from asclepius.share import read_store
    from asclepius.share.state import open_share_db

    app, vault, db_path = share_app
    with TestClient(app) as client:
        seed = _seed_minimal(db_path, vault)
        login = _login_doctor(client, seed)

        async def _read():
            async with open_share_db() as db:
                shared = await read_store.get_shared_document(db, login["share_id"], seed["doc_id"])
                missing = await read_store.get_shared_document(
                    db, login["share_id"], seed["doc_id"] + 999
                )
                return shared, missing

        doc, missing = asyncio.run(_read())

    assert missing is None
    assert doc is not None
    assert set(doc) <= DOCTOR_DOC_FIELDS | {"has_file", "file_ref", "file_ext"}
    assert doc["has_file"] is True
    # The export's copy, never the vault path.
    assert doc["file_ref"].startswith(f"files/{seed['doc_id']}-")
    assert doc["file_ref"].endswith(".pdf")
    assert doc["file_ext"] == ".pdf"


def test_detail_never_returns_internal_file_keys(share_app):
    app, vault, db_path = share_app
    with TestClient(app) as client:
        seed = _seed_minimal(db_path, vault)
        _login_doctor(client, seed)
        res = client.get(f"/api/share/documents/{seed['doc_id']}", headers=CSRF)
        assert res.status_code == 200, res.text
        body = res.json()

    assert "file_path" not in body
    assert "file_ref" not in body
    assert "file_ext" not in body
    assert body["has_file"] is True
    nested = {
        "lab_results",
        "medications",
        "vaccinations",
        "sections",
        "region_translations",
        "links",
    }
    assert set(body) <= DOCTOR_DOC_FIELDS | {"has_file"} | nested


def test_me_documents_keep_list_shape(share_app):
    app, vault, db_path = share_app
    with TestClient(app) as client:
        seed = _seed_minimal(db_path, vault)
        _login_doctor(client, seed)
        res = client.get("/api/share/me", headers=CSRF)
        assert res.status_code == 200, res.text
        docs = res.json()["documents"]

    assert len(docs) == 1
    assert list(docs[0]) == list(DOCTOR_LIST_FIELDS)
    assert docs[0]["id"] == seed["doc_id"]
