"""The share surface on the export plus the state store.

Pins the behaviour of the switch-over (plan sections 3.3 to 3.8):

- revocation reaches the doctor in the revoke request itself, through the
  state store's revocation row and a synchronous export rebuild, and a
  failed rebuild fails closed
- admin views (active OTP, sessions, queue, audit) read and write the
  state store live
- core ingests audit rows, region translations and self-revocations, and
  rejects forged state rows without logging their content
- a missing export answers the constant-shape "invalid share" responses
- the one-time copy of existing share state
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import sqlite3

import pytest
from fastapi.testclient import TestClient

from tests.test_share_e2e import (
    _build_export,
    _create_share,
    _ingest_and_build,
    _insert_doc,
    _seed_minimal,
    _state_db,
)
from tests.test_share_hardening import CSRF, _admin, _login_doctor

ENDED = "ended"


@pytest.fixture(autouse=True)
def _no_background_ticks(monkeypatch):
    """No reconcile loop in the app, so every rebuild and ingestion in these
    tests is one the request or the test itself runs."""
    import asclepius.share.export as export_mod

    async def _idle():
        await asyncio.Event().wait()

    monkeypatch.setattr(export_mod, "run_reconcile_loop", _idle)


def _png_bytes() -> bytes:
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (4, 4), (200, 10, 10)).save(buf, format="PNG")
    return buf.getvalue()


def _core(db_path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    return conn


def _assert_ended(res) -> None:
    assert res.status_code == 410, (res.status_code, res.text)
    assert res.headers.get("x-share-session") == ENDED


def _export_share_ids() -> set[int]:
    from asclepius.share.paths import export_db_path

    conn = sqlite3.connect(export_db_path().resolve().as_uri() + "?mode=ro", uri=True)
    try:
        return {r[0] for r in conn.execute("SELECT id FROM shares")}
    finally:
        conn.close()


# ── Revocation reaches the doctor in the request ─────────────────


def test_revoke_ends_the_next_doctor_request(share_app):
    app, vault, db_path = share_app
    with TestClient(app) as client:
        seed = _seed_minimal(db_path, vault)
        login = _login_doctor(client, seed)
        assert client.get("/api/share/me", headers=CSRF).status_code == 200

        res = client.delete(f"/api/shares/{login['share_id']}", cookies=_admin(seed), headers=CSRF)
        assert res.status_code == 200, res.text

        _assert_ended(client.get("/api/share/me", headers=CSRF))
        _assert_ended(client.get(f"/api/share/documents/{seed['doc_id']}", headers=CSRF))
        assert client.post("/api/share/heartbeat", headers=CSRF).json() == {"active": False}
        assert login["share_id"] not in _export_share_ids()

        state = _state_db()
        try:
            assert (
                state.execute(
                    "SELECT COUNT(*) FROM core_revocations WHERE share_id = ?", (login["share_id"],)
                ).fetchone()[0]
                == 1
            )
            assert (
                state.execute(
                    "SELECT COUNT(*) FROM sessions WHERE share_id = ? AND revoked_at IS NULL",
                    (login["share_id"],),
                ).fetchone()[0]
                == 0
            )
        finally:
            state.close()


def test_core_revocation_row_alone_blocks_the_share(share_app):
    """The state store's revocation row is an independent channel: with the
    share still in the export, the share is dead."""
    from asclepius.share import core_sync

    app, vault, db_path = share_app
    with TestClient(app) as client:
        seed = _seed_minimal(db_path, vault)
        login = _login_doctor(client, seed)
        asyncio.run(core_sync.record_core_revocation(login["share_id"]))
        assert login["share_id"] in _export_share_ids()

        _assert_ended(client.get("/api/share/me", headers=CSRF))
        res = client.post(
            f"/api/share/{login['token']}/verify-otp", json={"code": "123456"}, headers=CSRF
        )
        assert res.status_code == 410
        assert client.get(f"/api/share/{login['token']}/info").json() == {"delivery": "manual"}


def test_failed_rebuild_on_revoke_fails_closed(share_app, monkeypatch):
    import asclepius.share.core_sync as core_sync
    from asclepius.share.paths import export_db_path

    app, vault, db_path = share_app
    with TestClient(app) as client:
        seed = _seed_minimal(db_path, vault)
        login = _login_doctor(client, seed)
        # A second share whose doctor must also lose access.
        other = _create_share(client, seed, otp_delivery="manual", contact="other")
        other_token = other.json()["share_url"].rsplit("/", 1)[-1]

        async def _boom(*a, **kw):
            raise OSError(28, "No space left on device")

        monkeypatch.setattr(core_sync, "build_export", _boom)
        res = client.delete(f"/api/shares/{login['share_id']}", cookies=_admin(seed), headers=CSRF)
        assert res.status_code == 500
        assert not export_db_path().exists()

        _assert_ended(client.get("/api/share/me", headers=CSRF))
        assert client.post(f"/api/share/{other_token}/request-otp", headers=CSRF).status_code == 204
        assert (
            client.post(
                f"/api/share/{other_token}/verify-otp", json={"code": "123456"}, headers=CSRF
            ).status_code
            == 410
        )


def test_expired_share_in_export_ends_the_session(share_app):
    from asclepius.share.paths import export_db_path

    app, vault, db_path = share_app
    with TestClient(app) as client:
        seed = _seed_minimal(db_path, vault)
        login = _login_doctor(client, seed)
        # Expiry is time based on the share side: no rebuild needed.
        conn = sqlite3.connect(str(export_db_path()))
        try:
            conn.execute(
                "UPDATE shares SET expires_at = '2000-01-01T00:00:00' WHERE id = ?",
                (login["share_id"],),
            )
            conn.commit()
        finally:
            conn.close()
        _assert_ended(client.get("/api/share/me", headers=CSRF))


def test_missing_export_answers_constant_shape(share_app):
    from asclepius.share.export import remove_export

    app, vault, db_path = share_app
    with TestClient(app) as client:
        seed = _seed_minimal(db_path, vault)
        login = _login_doctor(client, seed)
        remove_export()

        _assert_ended(client.get("/api/share/me", headers=CSRF))
        _assert_ended(client.get(f"/api/share/documents/{seed['doc_id']}/file", headers=CSRF))
        assert client.get(f"/api/share/{login['token']}/info").json() == {"delivery": "manual"}
        assert (
            client.post(f"/api/share/{login['token']}/request-otp", headers=CSRF).status_code == 204
        )
        res = client.post(
            f"/api/share/{login['token']}/verify-otp", json={"code": "123456"}, headers=CSRF
        )
        assert res.status_code == 410
        assert client.post("/api/share/heartbeat", headers=CSRF).json() == {"active": False}

        # The next good build brings the share back.
        _build_export(db_path)
        assert client.get("/api/share/me", headers=CSRF).status_code == 200


# ── Admin views on the state store ───────────────────────────────


def test_admin_reads_manual_otp_from_state(share_app):
    app, vault, db_path = share_app
    with TestClient(app) as client:
        seed = _seed_minimal(db_path, vault)
        res = _create_share(client, seed, otp_delivery="manual", contact="phone")
        share_id = res.json()["share_id"]
        token = res.json()["share_url"].rsplit("/", 1)[-1]
        assert client.post(f"/api/share/{token}/request-otp", headers=CSRF).status_code == 204

        code = client.get(f"/api/shares/{share_id}/active-otp", cookies=_admin(seed)).json()[
            "active_otp"
        ]["code"]
        audit = client.get(
            f"/api/shares/{share_id}/audit",
            params={"include_active_otp": True},
            cookies=_admin(seed),
        ).json()
        assert audit["active_otp"]["code"] == code
        # The doctor's request shows up at once, before any ingestion.
        assert "otp_request" in [e["action"] for e in audit["events"]]

        core = _core(db_path)
        try:
            assert core.execute("SELECT COUNT(*) FROM document_share_otps").fetchone()[0] == 0
        finally:
            core.close()


def test_admin_terminate_session_and_drop_queue(share_app):
    app, vault, db_path = share_app
    with TestClient(app) as client_a, TestClient(app) as client_b:
        seed = _seed_minimal(db_path, vault)
        login = _login_doctor(client_a, seed)
        share_id = login["share_id"]
        token = login["token"]

        # Device B queues behind A.
        client_b.post(f"/api/share/{token}/request-otp", headers=CSRF)
        code = client_b.get(f"/api/shares/{share_id}/active-otp", cookies=_admin(seed)).json()[
            "active_otp"
        ]["code"]
        res = client_b.post(f"/api/share/{token}/verify-otp", json={"code": code}, headers=CSRF)
        assert res.status_code == 202, res.text

        live = client_a.get(f"/api/shares/{share_id}/sessions", cookies=_admin(seed)).json()
        assert len(live["active"]) == 1 and len(live["queued"]) == 1

        queue_rowid = live["queued"][0]["rowid"]
        res = client_a.delete(
            f"/api/shares/{share_id}/queue/{queue_rowid}", cookies=_admin(seed), headers=CSRF
        )
        assert res.json() == {"deleted": True}
        assert client_b.post("/api/share/claim", headers=CSRF).status_code == 410

        session_rowid = live["active"][0]["rowid"]
        res = client_a.delete(
            f"/api/shares/{share_id}/sessions/{session_rowid}", cookies=_admin(seed), headers=CSRF
        )
        assert res.json() == {"revoked": True}
        _assert_ended(client_a.get("/api/share/me", headers=CSRF))
        live = client_a.get(f"/api/shares/{share_id}/sessions", cookies=_admin(seed)).json()
        assert live == {"active": [], "queued": []}


def test_audit_listing_merges_pending_and_ingested_rows(share_app):
    app, vault, db_path = share_app
    with TestClient(app) as client:
        seed = _seed_minimal(db_path, vault)
        login = _login_doctor(client, seed)
        client.get(f"/api/share/documents/{seed['doc_id']}", headers=CSRF)

    url = f"/api/shares/{login['share_id']}/audit"
    _ingest_and_build(db_path)
    with TestClient(app) as client:
        client.cookies.set("asclepius_share", login["cookie"])
        client.get(f"/api/share/documents/{seed['doc_id']}", headers=CSRF)
        events = client.get(url, cookies=_admin(seed)).json()["events"]
        actions = [e["action"] for e in events]
        # Newest first: the pending view_doc (negative id) before the
        # ingested rows; nothing listed twice.
        assert actions[0] == "view_doc" and events[0]["id"] < 0
        assert actions.count("view_doc") == 2
        assert actions.count("otp_verify_ok") == 1
        ids = [e["id"] for e in events]
        assert len(ids) == len(set(ids))


# ── Ingestion ────────────────────────────────────────────────────


def _setup_share(share_app) -> tuple[dict, dict]:
    app, vault, db_path = share_app
    with TestClient(app) as client:
        seed = _seed_minimal(db_path, vault)
        login = _login_doctor(client, seed)
    return seed, login


def test_ingestion_copies_valid_rows_and_rejects_forged_ones(share_app, caplog):
    from asclepius.share.paths import state_dir

    app, vault, db_path = share_app
    seed, login = _setup_share(share_app)
    share_id, doc_id = login["share_id"], seed["doc_id"]
    unshared = _insert_doc(db_path, patient_id=seed["patient_id"], filename="other.pdf")
    canary = "CANARY-INGEST-7731"

    png = _png_bytes()
    thumbs = state_dir() / "thumbnails" / str(share_id) / str(doc_id)
    thumbs.mkdir(parents=True)
    good_name = "a" * 32
    (thumbs / f"{good_name}.png").write_bytes(png)
    bad_name = "b" * 32
    (thumbs / f"{bad_name}.png").write_bytes(b"GIF89a" + canary.encode())
    outside = state_dir() / "secret.png"
    outside.write_bytes(png)

    state = _state_db()
    try:
        state.execute("DELETE FROM audit")
        audit_rows = [
            (share_id, "view_doc", doc_id, None),  # valid
            (999_999, "view_doc", None, None),  # share core does not know
            (share_id, f"drop_table_{canary}", None, None),  # unknown action
            (share_id, "translate", None, json.dumps({"x": canary * 100_000})),  # ~1.8 MB
            (share_id, "view_doc", unshared, None),  # document not in the share
            (share_id, "view_file", doc_id, "not json " + canary),  # bad detail
        ]
        state.executemany(
            "INSERT INTO audit (share_id, action, document_id, detail) VALUES (?, ?, ?, ?)",
            audit_rows,
        )
        region_sql = """INSERT INTO region_translations
               (share_id, document_id, page, bbox_x, bbox_y, bbox_w, bbox_h,
                ocr_text, translated_text, thumbnail_path, finished_at)
            VALUES (?, ?, 1, 0.1, 0.1, 0.2, 0.2, ?, ?, ?, CURRENT_TIMESTAMP)"""
        rel = f"thumbnails/{share_id}/{doc_id}"
        regions = {
            "good": (share_id, doc_id, "ocr", "Translated", f"{rel}/{good_name}.png"),
            "unshared": (share_id, unshared, canary, canary, None),
            "not_png": (share_id, doc_id, "ocr", "t", f"{rel}/{bad_name}.png"),
            "traversal": (share_id, doc_id, "ocr", "t", f"{rel}/../../../secret.png"),
            "absolute": (share_id, doc_id, "ocr", "t", str(outside)),
            "too_long": (share_id, doc_id, "ocr", "x" * 60_000, None),
        }
        region_ids = {}
        for key, values in regions.items():
            region_ids[key] = state.execute(region_sql, values).lastrowid
        # Not finished yet: left alone.
        pending = state.execute(
            """INSERT INTO region_translations
                  (share_id, document_id, page, bbox_x, bbox_y, bbox_w, bbox_h)
               VALUES (?, ?, 1, 0, 0, 0.1, 0.1)""",
            (share_id, doc_id),
        ).lastrowid
        state.commit()
    finally:
        state.close()

    caplog.set_level(logging.INFO)
    from asclepius.share.ingest import run_ingestion

    result = asyncio.run(run_ingestion(str(db_path)))
    assert result.audit_copied == 1
    assert dict(result.audit_rejected) == {
        "unknown_share": 1,
        "unknown_action": 1,
        "detail_too_large": 1,
        "document_not_in_share": 1,
        "bad_detail": 1,
    }
    assert result.regions_copied == 1
    assert dict(result.regions_rejected) == {
        "document_not_in_share": 1,
        "thumbnail_not_png": 1,
        "bad_thumbnail_path": 2,
        "translation_too_long": 1,
    }
    assert canary not in caplog.text

    core = _core(db_path)
    try:
        copied = core.execute(
            "SELECT action, document_id FROM document_share_audit WHERE share_id = ?",
            (share_id,),
        ).fetchall()
        assert [tuple(r) for r in copied if r["action"] == "view_doc"] == [("view_doc", doc_id)]
        assert (
            core.execute(
                "SELECT COUNT(*) FROM document_share_audit WHERE detail LIKE ?", (f"%{canary}%",)
            ).fetchone()[0]
            == 0
        )
        rows = core.execute(
            "SELECT id, share_id, document_id, translated_text, thumbnail_path"
            " FROM region_translations"
        ).fetchall()
        cursor = core.execute(
            "SELECT last_id FROM share_ingest_cursor WHERE name = 'audit'"
        ).fetchone()
    finally:
        core.close()
    assert len(rows) == 1
    core_region = dict(rows[0])
    assert core_region["share_id"] == share_id and core_region["document_id"] == doc_id
    assert core_region["thumbnail_path"].startswith(f"region_translations/{doc_id}/")
    assert (vault / core_region["thumbnail_path"]).read_bytes() == png

    state = _state_db()
    try:
        core_ids = dict(state.execute("SELECT id, core_id FROM region_translations").fetchall())
        max_audit = state.execute("SELECT MAX(id) FROM audit").fetchone()[0]
    finally:
        state.close()
    assert core_ids[region_ids["good"]] == core_region["id"]
    for key in ("unshared", "not_png", "traversal", "absolute", "too_long"):
        assert core_ids[region_ids[key]] == -1, key
    assert core_ids[pending] is None
    # The cursor moved past the rejected rows too.
    assert cursor[0] == max_audit

    # A second run copies nothing again.
    again = asyncio.run(run_ingestion(str(db_path)))
    assert again.audit_copied == 0 and again.regions_copied == 0


def test_ingested_region_visible_to_doctor_and_admin(share_app):
    from asclepius.share.paths import state_dir

    app, vault, db_path = share_app
    seed, login = _setup_share(share_app)
    share_id, doc_id = login["share_id"], seed["doc_id"]
    png = _png_bytes()
    name = "c" * 32
    thumb = state_dir() / "thumbnails" / str(share_id) / str(doc_id) / f"{name}.png"
    thumb.parent.mkdir(parents=True)
    thumb.write_bytes(png)
    state = _state_db()
    try:
        region_id = state.execute(
            """INSERT INTO region_translations
                  (share_id, document_id, page, bbox_x, bbox_y, bbox_w, bbox_h,
                   ocr_text, translated_text, thumbnail_path, finished_at)
               VALUES (?, ?, 1, 0, 0, 0.2, 0.2, 'testo', 'Text', ?, CURRENT_TIMESTAMP)""",
            (share_id, doc_id, thumb.relative_to(state_dir()).as_posix()),
        ).lastrowid
        state.commit()
    finally:
        state.close()

    with TestClient(app) as client:
        client.cookies.set("asclepius_share", login["cookie"])
        detail = client.get(f"/api/share/documents/{doc_id}", headers=CSRF).json()
        assert [r["id"] for r in detail["region_translations"]] == [region_id]
        base = f"/api/share/documents/{doc_id}/region-translations/{region_id}"
        assert client.get(f"{base}/thumbnail").content == png

    _ingest_and_build(db_path)
    with TestClient(app) as client:
        admin_doc = client.get(f"/api/documents/{doc_id}", cookies=_admin(seed)).json()
        rows = admin_doc["region_translations"]
        assert len(rows) == 1 and rows[0]["translated_text"] == "Text"
        res = client.get(
            f"/api/documents/{doc_id}/region-translations/{rows[0]['id']}/thumbnail",
            cookies=_admin(seed),
        )
        assert res.status_code == 200 and res.content == png
        # The doctor still reads its own row from the state store.
        client.cookies.set("asclepius_share", login["cookie"])
        detail = client.get(f"/api/share/documents/{doc_id}", headers=CSRF).json()
        assert [r["id"] for r in detail["region_translations"]] == [region_id]


def test_ingested_audit_rows_kept_25_hours_for_the_email_cap(share_app):
    app, vault, db_path = share_app
    seed, login = _setup_share(share_app)
    state = _state_db()
    try:
        state.execute("DELETE FROM audit")
        for age in ("-30 hours", "-2 hours"):
            state.execute(
                "INSERT INTO audit (share_id, action, created_at)"
                " VALUES (?, 'otp_email_sent', datetime('now', ?))",
                (login["share_id"], age),
            )
        state.commit()
    finally:
        state.close()

    _ingest_and_build(db_path)
    state = _state_db()
    try:
        left = state.execute("SELECT COUNT(*) FROM audit").fetchone()[0]
    finally:
        state.close()
    assert left == 1
    core = _core(db_path)
    try:
        assert (
            core.execute(
                "SELECT COUNT(*) FROM document_share_audit WHERE action = 'otp_email_sent'"
            ).fetchone()[0]
            == 2
        )
    finally:
        core.close()


def test_forged_self_revocation_of_unknown_share_is_ignored(share_app):
    app, vault, db_path = share_app
    seed, login = _setup_share(share_app)
    state = _state_db()
    try:
        state.execute(
            "INSERT INTO share_state (share_id, self_revoked_at) VALUES (424242, '2026-01-01')"
        )
        state.commit()
    finally:
        state.close()
    result = _ingest_and_build(db_path)
    assert result.self_revoked == []
    assert login["share_id"] in _export_share_ids()
    state = _state_db()
    try:
        assert (
            state.execute(
                "SELECT self_revoke_ingested_at FROM share_state WHERE share_id = 424242"
            ).fetchone()[0]
            is not None
        )
    finally:
        state.close()


# ── Synchronous rebuilds on document changes ─────────────────────


def test_deleting_a_shared_document_rebuilds_the_export(share_app):
    app, vault, db_path = share_app
    with TestClient(app) as client:
        seed = _seed_minimal(db_path, vault)
        _login_doctor(client, seed)
        assert client.get(f"/api/share/documents/{seed['doc_id']}", headers=CSRF).status_code == 200

        res = client.delete(f"/api/documents/{seed['doc_id']}", cookies=_admin(seed), headers=CSRF)
        assert res.status_code == 200, res.text
        res = client.get(f"/api/share/documents/{seed['doc_id']}", headers=CSRF)
        assert res.status_code == 410
        assert "x-share-session" not in res.headers
        assert client.get("/api/share/me", headers=CSRF).json()["documents"] == []


def test_moving_a_shared_document_rebuilds_the_export(share_app):
    app, vault, db_path = share_app
    with TestClient(app) as client:
        seed = _seed_minimal(db_path, vault)
        _login_doctor(client, seed)
        core = _core(db_path)
        try:
            other = core.execute(
                "INSERT INTO patients (slug, display_name) VALUES ('q', 'Q')"
            ).lastrowid
            core.commit()
        finally:
            core.close()
        res = client.post(
            f"/api/documents/{seed['doc_id']}/move",
            json={"patient_id": other},
            cookies=_admin(seed),
            headers=CSRF,
        )
        assert res.status_code == 200, res.text
        assert client.get(f"/api/share/documents/{seed['doc_id']}", headers=CSRF).status_code == 410


# ── One-time copy of pre-split share state ───────────────────────


def test_legacy_state_copied_once(share_app):
    from asclepius.db.connection import open_db
    from asclepius.db.init import _run_once
    from asclepius.share.atrest import otp_digest
    from asclepius.share.core_sync import LEGACY_STATE_COPY_KEY, copy_legacy_state

    app, vault, db_path = share_app
    with TestClient(app) as client:
        seed = _seed_minimal(db_path, vault)
        res = _create_share(client, seed, otp_delivery="manual", contact="phone")
        share_id = res.json()["share_id"]
        token = res.json()["share_url"].rsplit("/", 1)[-1]

    core = _core(db_path)
    try:
        core.execute(
            "UPDATE document_shares SET consecutive_otp_failures = 2 WHERE id = ?", (share_id,)
        )
        core.execute(
            "INSERT INTO document_share_otps (share_id, otp_hash, expires_at)"
            " VALUES (?, ?, '2999-01-01T00:00:00')",
            (share_id, otp_digest("246810")),
        )
        core.execute(
            "INSERT INTO document_share_sessions (id, share_id, expires_at)"
            " VALUES ('legacy-session', ?, '2999-01-01T00:00:00')",
            (share_id,),
        )
        core.execute(
            "INSERT INTO document_share_session_queue (id, share_id, expires_at)"
            " VALUES ('legacy-queue', ?, '2999-01-01T00:00:00')",
            (share_id,),
        )
        core.execute("DELETE FROM schema_migrations WHERE key = ?", (LEGACY_STATE_COPY_KEY,))
        core.commit()
    finally:
        core.close()

    async def _copy_twice():
        async with open_db(str(db_path)) as db:
            await _run_once(db, LEGACY_STATE_COPY_KEY, copy_legacy_state)
            await _run_once(db, LEGACY_STATE_COPY_KEY, copy_legacy_state)

    asyncio.run(_copy_twice())

    state = _state_db()
    try:
        assert (
            state.execute(
                "SELECT consecutive_otp_failures FROM share_state WHERE share_id = ?", (share_id,)
            ).fetchone()[0]
            == 2
        )
        assert state.execute("SELECT COUNT(*) FROM otps").fetchone()[0] == 1
        assert [r[0] for r in state.execute("SELECT id FROM sessions")] == ["legacy-session"]
        assert [r[0] for r in state.execute("SELECT id FROM session_queue")] == ["legacy-queue"]
    finally:
        state.close()

    # The copied OTP still verifies (the OTP key is unchanged in this step).
    with TestClient(app) as client:
        res = client.post(f"/api/share/{token}/verify-otp", json={"code": "246810"}, headers=CSRF)
        # The copied live session holds the single slot, so the doctor queues.
        assert res.status_code == 202, res.text
