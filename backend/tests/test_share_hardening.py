"""Regression tests for the doctor-share hardening pass.

Each test pins one property of the internet-facing share surface:

- API docs (``/openapi.json``, ``/docs``, ``/redoc``) are never served by
  the share container, and only outside production by core.
- The legacy whole-document translate endpoint (it wrote core data) is
  gone.
- Lab / medication / vaccination rows are returned through a column
  allow-list, so internal keys and new columns never reach a doctor.
- Region translations are scoped to the share that asked for them, never
  return the raw OCR text, and are size-capped.
- Share secrets at rest: the URL token and manual OTP are encrypted, the
  OTP hash is keyed, and session cookies are stored hashed.

The share surface keeps its OTPs, sessions and region rows in the share
state store (``state.sqlite``), so those tests read and seed that file.
"""

from __future__ import annotations

import hashlib
import sqlite3

import pytest
from fastapi.testclient import TestClient

from tests.test_share_e2e import _create_share, _seed_minimal, _state_db

CSRF = {"X-Requested-With": "XMLHttpRequest"}


def _admin(seed: dict) -> dict:
    return {"asclepius_session": seed["admin_cookie"]}


def _db(db_path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    return conn


def _login_doctor(client: TestClient, seed: dict, *, label: str = "phone") -> dict:
    """Create a manual share for the seeded doc and log ``client`` in as its
    doctor. Returns ``{share_id, token, cookie}``."""
    res = _create_share(client, seed, otp_delivery="manual", contact=label)
    assert res.status_code == 200, res.text
    share_id = res.json()["share_id"]
    token = res.json()["share_url"].rsplit("/", 1)[-1]
    assert client.post(f"/api/share/{token}/request-otp", headers=CSRF).status_code == 204
    code = client.get(f"/api/shares/{share_id}/active-otp", cookies=_admin(seed)).json()[
        "active_otp"
    ]["code"]
    res = client.post(f"/api/share/{token}/verify-otp", json={"code": code}, headers=CSRF)
    assert res.status_code == 200, res.text
    return {"share_id": share_id, "token": token, "cookie": res.cookies["asclepius_share"]}


# ── X3: API docs ─────────────────────────────────────────────────


@pytest.mark.parametrize(
    "mode,env,served",
    [
        ("share", "development", False),
        ("share", "production", False),
        ("core", "production", False),
        ("core", "development", True),
    ],
)
def test_api_docs_exposure(share_app, monkeypatch, mode, env, served):
    from asclepius.config import get_config
    from asclepius.main import create_app

    monkeypatch.setenv("ASCLEPIUS_MODE", mode)
    monkeypatch.setenv("ASCLEPIUS_ENV", env)
    # Production refuses to start without secure cookies.
    monkeypatch.setenv("ASCLEPIUS_COOKIE_SECURE", "1" if env == "production" else "0")
    if mode == "share":
        # Share mode refuses to start in production with the core key.
        monkeypatch.delenv("ASCLEPIUS_SECRET_KEY", raising=False)
    get_config.cache_clear()
    assert get_config().server.environment == env
    client = TestClient(create_app())
    for path in ("/openapi.json", "/docs", "/redoc"):
        res = client.get(path)
        if served:
            assert res.status_code == 200, path
        else:
            assert res.status_code == 404, path
            assert "openapi" not in res.text.lower(), path


# ── S5: legacy translate endpoint ───────────────────────────────


def test_legacy_share_translate_endpoint_removed(share_app):
    from asclepius.share.doctor_routes import router

    app, vault, db_path = share_app
    paths = {r.path for r in router.routes}
    assert "/documents/{doc_id}/translate" not in paths
    assert "/documents/{doc_id}/translate-region" in paths

    with TestClient(app) as client:
        seed = _seed_minimal(db_path, vault)
        _login_doctor(client, seed)
        res = client.post(f"/api/share/documents/{seed['doc_id']}/translate", json={}, headers=CSRF)
        assert res.status_code in (404, 405)


# ── M5: child-table column allow-list ────────────────────────────


def test_child_rows_are_allowlisted(share_app):
    from asclepius.share.allowlist import DOCTOR_CHILD_FIELDS

    app, vault, db_path = share_app
    with TestClient(app) as client:
        seed = _seed_minimal(db_path, vault)
        conn = _db(db_path)
        try:
            args = (seed["doc_id"], seed["patient_id"])
            conn.execute(
                "INSERT INTO lab_results (document_id, patient_id, test_name_original, value)"
                " VALUES (?, ?, 'Hb', 13.5)",
                args,
            )
            conn.execute(
                "INSERT INTO medications (document_id, patient_id, brand_name, dosage)"
                " VALUES (?, ?, 'Aspirin', '100 mg')",
                args,
            )
            conn.execute(
                "INSERT INTO vaccinations (document_id, patient_id, vaccine_name,"
                " manufacturer, lot_number) VALUES (?, ?, 'MMR', 'Acme', 'LOT-SECRET-1')",
                args,
            )
            conn.commit()
        finally:
            conn.close()

        _login_doctor(client, seed)
        res = client.get(f"/api/share/documents/{seed['doc_id']}", headers=CSRF)
        assert res.status_code == 200, res.text
        body = res.json()

        for table in ("lab_results", "medications", "vaccinations"):
            assert len(body[table]) == 1, table
            row = body[table][0]
            assert set(row) <= DOCTOR_CHILD_FIELDS[table], (table, set(row))
            assert "patient_id" not in row
            assert "document_id" not in row
        assert body["lab_results"][0]["test_name_original"] == "Hb"
        assert body["medications"][0]["brand_name"] == "Aspirin"
        assert body["vaccinations"][0]["vaccine_name"] == "MMR"
        assert "LOT-SECRET-1" not in res.text


# ── S8: region translations ─────────────────────────────────────


def test_region_rows_scoped_to_share_without_ocr_text(share_app):
    app, vault, db_path = share_app
    with TestClient(app) as client:
        seed = _seed_minimal(db_path, vault)
        a = _login_doctor(client, seed, label="phone-a")
        b = _login_doctor(TestClient(app), seed, label="phone-b")

        from asclepius.share.paths import state_dir

        # Share rows and their thumbnails live in the state store; the
        # admin-made row lives in core (with a vault thumbnail).
        ids = {}
        state = _state_db()
        try:
            for key, share_id in (("a", a["share_id"]), ("b", b["share_id"])):
                thumb = state_dir() / "thumbnails" / str(share_id) / str(seed["doc_id"]) / "t.png"
                thumb.parent.mkdir(parents=True)
                thumb.write_bytes(b"\x89PNG\r\n\x1a\n")
                cur = state.execute(
                    """INSERT INTO region_translations
                          (document_id, share_id, page, bbox_x, bbox_y, bbox_w, bbox_h,
                           ocr_text, translated_text, thumbnail_path)
                       VALUES (?, ?, 1, 0, 0, 0.2, 0.2, ?, ?, ?)""",
                    (
                        seed["doc_id"],
                        share_id,
                        f"OCR-{key}",
                        f"TR-{key}",
                        thumb.relative_to(state_dir()).as_posix(),
                    ),
                )
                ids[key] = cur.lastrowid
            state.commit()
        finally:
            state.close()

        admin_thumb = vault / "region_translations" / str(seed["doc_id"]) / "t.png"
        admin_thumb.parent.mkdir(parents=True)
        admin_thumb.write_bytes(b"\x89PNG\r\n\x1a\n")
        conn = _db(db_path)
        try:
            cur = conn.execute(
                """INSERT INTO region_translations
                      (document_id, share_id, page, bbox_x, bbox_y, bbox_w, bbox_h,
                       ocr_text, translated_text, thumbnail_path)
                   VALUES (?, NULL, 1, 0, 0, 0.2, 0.2, 'OCR-admin', 'TR-admin', ?)""",
                (seed["doc_id"], admin_thumb.relative_to(vault).as_posix()),
            )
            ids["admin"] = cur.lastrowid
            conn.commit()
        finally:
            conn.close()

        client.cookies.set("asclepius_share", a["cookie"])
        res = client.get(f"/api/share/documents/{seed['doc_id']}", headers=CSRF)
        assert res.status_code == 200, res.text
        rows = res.json()["region_translations"]
        assert [r["id"] for r in rows] == [ids["a"]]
        assert rows[0]["translated_text"] == "TR-a"
        assert "ocr_text" not in rows[0]
        assert "OCR-" not in res.text

        base = f"/api/share/documents/{seed['doc_id']}/region-translations"
        assert client.get(f"{base}/{ids['a']}/thumbnail").status_code == 200
        assert client.get(f"{base}/{ids['b']}/thumbnail").status_code == 410
        # Admin-made rows live only in core, which the share side never
        # reads: their text is absent above, and region ids it does not
        # hold answer 410.
        assert "TR-admin" not in res.text
        assert client.get(f"{base}/{ids['b'] + 100}/thumbnail").status_code == 410


@pytest.mark.parametrize(
    "bbox,too_large",
    [
        ({"x": 0, "y": 0, "w": 1, "h": 1}, True),
        ({"x": 0, "y": 0, "w": 0.75, "h": 0.75}, True),
        ({"x": 0, "y": 0, "w": 0.5, "h": 0.5}, False),
    ],
)
def test_region_size_cap(share_app, bbox, too_large):
    app, vault, db_path = share_app
    with TestClient(app) as client:
        seed = _seed_minimal(db_path, vault)
        _login_doctor(client, seed)
        res = client.post(
            f"/api/share/documents/{seed['doc_id']}/translate-region",
            json={"page": 1, "bbox": bbox},
            headers=CSRF,
        )
        if too_large:
            assert res.status_code == 422, res.text
            assert "too large" in res.json()["detail"]
        else:
            # Past the cap check; may still stop later (no worker in tests).
            assert res.status_code != 422, res.text

        me = client.get("/api/share/me", headers=CSRF).json()
        assert me["region_max_area_fraction"] == 0.5


def test_region_rows_record_share_id(share_app, monkeypatch):
    import asclepius.pipeline.watcher as watcher

    app, vault, db_path = share_app
    jobs = []
    monkeypatch.setattr(
        watcher, "enqueue_job", lambda queue, kind, payload, **kw: jobs.append((kind, payload))
    )
    with TestClient(app) as client:
        seed = _seed_minimal(db_path, vault)
        doc = _login_doctor(client, seed)
        app.state.pipeline_queue = object()  # any non-None queue
        res = client.post(
            f"/api/share/documents/{seed['doc_id']}/translate-region",
            json={"page": 1, "bbox": {"x": 0, "y": 0, "w": 0.3, "h": 0.3}},
            headers=CSRF,
        )
        assert res.status_code == 200, res.text
        region_id = res.json()["region_id"]
        conn = _state_db()
        try:
            row = conn.execute(
                "SELECT share_id FROM region_translations WHERE id = ?", (region_id,)
            ).fetchone()
        finally:
            conn.close()
        assert row["share_id"] == doc["share_id"]
        assert jobs and jobs[0][1]["share_id"] == doc["share_id"]


# ── S7: share secrets at rest ───────────────────────────────────


def test_share_secrets_not_stored_in_clear(share_app):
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

        conn = _db(db_path)
        try:
            share = conn.execute(
                "SELECT token_clear FROM document_shares WHERE id = ?", (share_id,)
            ).fetchone()
        finally:
            conn.close()
        state = _state_db()
        try:
            otp = state.execute(
                "SELECT otp_hash, otp_clear FROM otps WHERE share_id = ? AND consumed_at IS NULL",
                (share_id,),
            ).fetchone()
        finally:
            state.close()
        assert share["token_clear"].startswith("enc:v1:")
        assert token not in share["token_clear"]
        assert otp["otp_clear"].startswith("enc:v1:")
        assert code not in otp["otp_clear"]
        assert otp["otp_hash"] != hashlib.sha256(code.encode()).hexdigest()

        # The admin list still gives a working link.
        rows = client.get(
            "/api/shares", params={"patient_id": seed["patient_id"]}, cookies=_admin(seed)
        ).json()
        mine = next(r for r in rows if r["id"] == share_id)
        assert mine["token_clear"] == token
        assert mine["share_url"].endswith(token)

        res = client.post(f"/api/share/{token}/verify-otp", json={"code": code}, headers=CSRF)
        assert res.status_code == 200, res.text
        cookie = res.cookies["asclepius_share"]
        state = _state_db()
        try:
            ids = [
                r["id"]
                for r in state.execute("SELECT id FROM sessions WHERE share_id = ?", (share_id,))
            ]
        finally:
            state.close()
        assert ids == [hashlib.sha256(cookie.encode()).hexdigest()]
        assert client.get("/api/share/me", headers=CSRF).status_code == 200
        assert client.post("/api/share/heartbeat", headers=CSRF).json()["active"] is True


async def test_secrets_migration_upgrades_legacy_rows(share_app):
    """The one-shot migration encrypts a legacy plaintext token, burns
    unconsumed legacy OTPs, revokes raw-id sessions and backfills the
    share of a region row from the audit log."""
    import json

    import aiosqlite

    from asclepius.db.init import _migration_share_secrets_and_region_scope
    from asclepius.share.atrest import decrypt_secret

    app, vault, db_path = share_app
    with TestClient(app) as client:
        seed = _seed_minimal(db_path, vault)
        share_id = _create_share(client, seed, otp_delivery="manual", contact="p").json()[
            "share_id"
        ]

    conn = _db(db_path)
    try:
        conn.execute(
            "UPDATE document_shares SET token_clear = 'legacy-token' WHERE id = ?", (share_id,)
        )
        conn.execute(
            "INSERT INTO document_share_otps (share_id, otp_hash, otp_clear, expires_at)"
            " VALUES (?, ?, '123456', '2999-01-01T00:00:00')",
            (share_id, hashlib.sha256(b"123456").hexdigest()),
        )
        conn.execute(
            "INSERT INTO document_share_sessions (id, share_id, expires_at)"
            " VALUES ('raw-cookie', ?, '2999-01-01T00:00:00')",
            (share_id,),
        )
        cur = conn.execute(
            "INSERT INTO region_translations (document_id, page, bbox_x, bbox_y, bbox_w, bbox_h)"
            " VALUES (?, 1, 0, 0, 0.1, 0.1)",
            (seed["doc_id"],),
        )
        region_id = cur.lastrowid
        conn.execute(
            "INSERT INTO document_share_audit (share_id, action, detail) VALUES (?, 'translate', ?)",
            (share_id, json.dumps({"kind": "region", "region_id": region_id})),
        )
        conn.commit()
    finally:
        conn.close()

    async with aiosqlite.connect(str(db_path)) as db:
        await _migration_share_secrets_and_region_scope(db)
        await _migration_share_secrets_and_region_scope(db)  # idempotent

    conn = _db(db_path)
    try:
        token_clear = conn.execute(
            "SELECT token_clear FROM document_shares WHERE id = ?", (share_id,)
        ).fetchone()[0]
        live_otps = conn.execute(
            "SELECT COUNT(*) FROM document_share_otps WHERE share_id = ? AND consumed_at IS NULL",
            (share_id,),
        ).fetchone()[0]
        clear_otps = conn.execute(
            "SELECT COUNT(*) FROM document_share_otps WHERE otp_clear IS NOT NULL"
        ).fetchone()[0]
        revoked = conn.execute(
            "SELECT revoked_at FROM document_share_sessions WHERE id = 'raw-cookie'"
        ).fetchone()[0]
        region_share = conn.execute(
            "SELECT share_id FROM region_translations WHERE id = ?", (region_id,)
        ).fetchone()[0]
    finally:
        conn.close()
    assert decrypt_secret(token_clear) == "legacy-token"
    assert live_otps == 0
    assert clear_otps == 0
    assert revoked is not None
    assert region_share == share_id


# ── settings API for the new share keys ─────────────────────────


def test_share_hardening_settings_roundtrip(share_app):
    app, vault, db_path = share_app
    with TestClient(app) as client:
        seed = _seed_minimal(db_path, vault)
        admin = _admin(seed)
        share = client.get("/api/settings", cookies=admin).json()["share"]
        assert share["share_lockout_minutes"] == 15
        assert share["share_revoke_after_failed"] == 10
        assert share["region_max_area_fraction"] == 0.5

        res = client.patch(
            "/api/settings",
            json={
                "share_lockout_minutes": 30,
                "share_revoke_after_failed": 6,
                "share_region_max_area_fraction": 0.3,
            },
            cookies=admin,
            headers=CSRF,
        )
        assert res.status_code == 200, res.text
        share = client.get("/api/settings", cookies=admin).json()["share"]
        assert share["share_lockout_minutes"] == 30
        assert share["share_revoke_after_failed"] == 6
        assert share["region_max_area_fraction"] == 0.3

        for bad in (
            {"share_region_max_area_fraction": 1.5},
            {"share_region_max_area_fraction": 0},
            {"share_lockout_minutes": 0},
        ):
            res = client.patch("/api/settings", json=bad, cookies=admin, headers=CSRF)
            assert res.status_code == 422, (bad, res.text)
