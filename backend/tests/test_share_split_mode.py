"""The share app in share mode, with no core database (plan 3.10, 4.1, 4.3).

Core builds the export and ``share-settings.yaml`` from its DB; then the
core DB file is moved away and the app starts in share mode with only the
export and state directories, the share secret key and the generated
settings file, as the share container does. Every doctor endpoint works,
nothing can open a core database, HTTP errors land in the state store with
tokens redacted, and once core is back its ingestion copies the doctor's
audit rows and the error rows into the core DB.
"""

from __future__ import annotations

import asyncio
import json
import secrets
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tests.test_share_e2e import _create_share, _seed_minimal, _state_db
from tests.test_share_hardening import CSRF

PDF_BYTES = (
    b"%PDF-1.4\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n"
    b"2 0 obj<</Type/Pages/Kids[3 0 R]/Count 1>>endobj\n"
    b"3 0 obj<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]>>endobj\n"
    b"trailer<</Root 1 0 R>>\n%%EOF\n"
)
CUSTOM_PROMPT = "SPLIT-MODE-PROMPT translate {ocr_text} into {target_language}"


@pytest.fixture(autouse=True)
def _no_background_ticks(monkeypatch):
    import asclepius.share.export as export_mod

    async def _idle():
        await asyncio.Event().wait()

    monkeypatch.setattr(export_mod, "run_reconcile_loop", _idle)


@pytest.fixture
def split(share_app, tmp_path, monkeypatch):
    """Core phase, then the switch to share mode. Yields a context dict;
    ``ctx['core_back']()`` restores core mode and its DB."""
    from asclepius.config import get_config
    from asclepius.share.export import build_export
    from asclepius.share.paths import EXPORT_DIR_ENV, STATE_DIR_ENV
    from asclepius.share.share_settings import (
        _forget_inputs,
        reconcile_share_settings,
        share_settings_path,
    )

    export = tmp_path / "share-export"
    state = tmp_path / "share-state"
    monkeypatch.setenv(EXPORT_DIR_ENV, str(export))
    monkeypatch.setenv(STATE_DIR_ENV, str(state))

    app, vault, db_path = share_app
    with TestClient(app) as client:
        seed = _seed_minimal(db_path, vault)
        (vault / "patients" / "p" / "a.pdf").write_bytes(PDF_BYTES)
        res = _create_share(client, seed, otp_delivery="manual", contact="phone")
        assert res.status_code == 200, res.text
        share_id = res.json()["share_id"]
        token = res.json()["share_url"].rsplit("/", 1)[-1]
    core = sqlite3.connect(str(db_path))
    try:
        core.execute(
            "INSERT INTO custom_prompts (prompt_key, prompt_text) VALUES ('translation', ?)",
            (CUSTOM_PROMPT,),
        )
        core.commit()
    finally:
        core.close()
    _forget_inputs()
    asyncio.run(build_export(str(db_path)))
    assert asyncio.run(reconcile_share_settings(str(db_path))) is True
    _forget_inputs()

    # Core goes away: its DB is moved, every core-only setting removed.
    offline = db_path.with_name("core-offline.sqlite")
    db_path.rename(offline)
    novault = tmp_path / "no-vault-here"
    monkeypatch.setenv("ASCLEPIUS_MODE", "share")
    monkeypatch.delenv("ASCLEPIUS_SECRET_KEY", raising=False)
    monkeypatch.delenv("ASCLEPIUS_DB_PATH", raising=False)
    monkeypatch.setenv("ASCLEPIUS_VAULT_PATH", str(novault))
    monkeypatch.setenv("ASCLEPIUS_CONFIG_PATH", str(share_settings_path(export)))
    get_config.cache_clear()

    def core_back():
        assert not db_path.exists(), "share mode created a core database"
        offline.rename(db_path)
        monkeypatch.delenv("ASCLEPIUS_MODE", raising=False)
        monkeypatch.setenv("ASCLEPIUS_SECRET_KEY", "x" * 64)
        monkeypatch.setenv("ASCLEPIUS_DB_PATH", str(db_path))
        monkeypatch.setenv("ASCLEPIUS_VAULT_PATH", str(vault))
        monkeypatch.setenv("ASCLEPIUS_CONFIG_PATH", str(tmp_path / "no_such_config.yaml"))
        get_config.cache_clear()

    yield {
        "seed": seed,
        "share_id": share_id,
        "token": token,
        "db_path": db_path,
        "export": export,
        "state": state,
        "novault": novault,
        "core_back": core_back,
    }
    get_config.cache_clear()


def _share_app():
    from asclepius.main import create_app
    from asclepius.share.rate_limit import _reset_otp_buckets

    _reset_otp_buckets()
    return create_app()


def _read_code(share_id: int) -> str:
    """What the admin would read back through core: the manual OTP in the
    state store, decrypted with the share key."""
    from asclepius.share.otp import get_active_otp_clear
    from asclepius.share.state import open_state_db

    async def _get():
        async with open_state_db() as state:
            return await get_active_otp_clear(state, share_id)

    active = asyncio.run(_get())
    assert active is not None
    return active["code"]


def _login(client, ctx) -> None:
    token = ctx["token"]
    assert client.post(f"/api/share/{token}/request-otp", headers=CSRF).status_code == 204
    res = client.post(
        f"/api/share/{token}/verify-otp",
        json={"code": _read_code(ctx["share_id"])},
        headers=CSRF,
    )
    assert res.status_code == 200, res.text


# ── No core database ─────────────────────────────────────────────────


def test_core_database_cannot_be_opened_in_share_mode(split):
    from asclepius.db.connection import NoCoreDatabaseError, get_db_path, open_db

    with pytest.raises(NoCoreDatabaseError):
        get_db_path()

    async def _open():
        async with open_db():
            pass

    with pytest.raises(NoCoreDatabaseError):
        asyncio.run(_open())


def test_share_settings_is_the_config_in_share_mode(split):
    from asclepius.config import get_config
    from asclepius.config.models import DEFAULT_SECRET_PLACEHOLDER

    cfg = get_config()
    assert cfg.auth.secret_key == DEFAULT_SECRET_PLACEHOLDER
    assert cfg.oidc.client_secret == ""


def test_doctor_flow_runs_on_export_and_state_only(split):
    ctx = split
    app = _share_app()
    with TestClient(app) as client:
        assert client.get("/health").json() == {"status": "ok", "mode": "share"}
        assert client.get("/api/auth/login").status_code == 404
        assert client.get(f"/api/share/{ctx['token']}/info").json() == {"delivery": "manual"}
        _login(client, ctx)

        me = client.get("/api/share/me", headers=CSRF)
        assert me.status_code == 200, me.text
        doc_id = ctx["seed"]["doc_id"]
        assert doc_id in [d["id"] for d in me.json()["documents"]]
        res = client.get(f"/api/share/documents/{doc_id}", headers=CSRF)
        assert res.status_code == 200, res.text
        res = client.get(f"/api/share/documents/{doc_id}/file", headers=CSRF)
        assert res.status_code == 200, res.text
        assert "no-store" in res.headers["cache-control"]
        assert client.post("/api/share/heartbeat", headers=CSRF).json()["active"] is True

    # Share mode created no vault directories (read-only root in the
    # container) and no core database.
    assert not ctx["novault"].exists()
    assert not ctx["db_path"].exists()


def test_missing_export_answers_constant_shape_in_share_mode(split):
    from asclepius.share.paths import export_db_path

    ctx = split
    export_db_path().unlink()
    app = _share_app()
    with TestClient(app) as client:
        token = ctx["token"]
        assert client.get(f"/api/share/{token}/info").json() == {"delivery": "manual"}
        assert client.post(f"/api/share/{token}/request-otp", headers=CSRF).status_code == 204
        res = client.post(
            f"/api/share/{token}/verify-otp", json={"code": "123456"}, headers=CSRF
        )
        assert res.status_code == 410
        assert client.post("/api/share/heartbeat", headers=CSRF).json() == {"active": False}


def test_translate_job_uses_export_prompt_and_state(split, monkeypatch):
    """The share translate job runs with no core DB: prompt from
    ``ex.meta.translation_prompt``, row and thumbnail in the state store, no
    stage events."""
    import asclepius.pipeline.region_translator as rt
    import asclepius.pipeline.watcher as watcher
    from asclepius.config import get_config

    ctx = split
    jobs = []
    monkeypatch.setattr(
        watcher, "enqueue_job", lambda queue, kind, payload, **kw: jobs.append((kind, payload))
    )
    app = _share_app()
    with TestClient(app) as client:
        _login(client, ctx)
        res = client.post(
            f"/api/share/documents/{ctx['seed']['doc_id']}/translate-region",
            json={"page": 1, "bbox": {"x": 0, "y": 0, "w": 0.3, "h": 0.3}},
            headers=CSRF,
        )
        assert res.status_code == 200, res.text
    assert len(jobs) == 1
    kind, payload = jobs[0]
    assert kind == "translate_region" and payload["share_id"] == ctx["share_id"]

    prompts = []

    class _Llm:
        model = "stub-model"

        async def chat(self, messages, system_prompt=None):
            prompts.append(messages[0]["content"])
            return "Hello"

    async def _ocr(img, config, provider):
        return "Ciao", "stub"

    def _no_stage(*a, **k):
        raise AssertionError("stage events must not be written in share mode")

    monkeypatch.setattr(rt, "_ocr_pil_image", _ocr)
    monkeypatch.setattr(rt, "get_llm_provider", lambda config: _Llm())
    monkeypatch.setattr(rt, "_build_llm_provider", lambda entry: _Llm())
    import asclepius.pipeline.stage_events as se

    real_stage = se.stage

    def _stage(db, *a, **k):
        if db is not None:
            _no_stage()
        return real_stage(db, *a, **k)

    monkeypatch.setattr(rt, "stage", _stage)

    result = asyncio.run(
        rt.translate_region(
            payload["doc_id"],
            get_config(),
            region_row_id=payload["region_row_id"],
            page=payload["page"],
            bbox=payload["bbox"],
            ocr_provider_id=payload.get("ocr_provider_id"),
            llm_provider_id=payload.get("llm_provider_id"),
            target_language=payload.get("target_language"),
            share_id=payload["share_id"],
        )
    )
    assert "error" not in result, result
    assert prompts and prompts[0].startswith("SPLIT-MODE-PROMPT translate Ciao")

    state = _state_db()
    try:
        row = state.execute(
            "SELECT translated_text, thumbnail_path, finished_at FROM region_translations"
            " WHERE id = ?",
            (payload["region_row_id"],),
        ).fetchone()
    finally:
        state.close()
    assert row["translated_text"] == "Hello"
    assert row["finished_at"] is not None
    assert (ctx["state"] / row["thumbnail_path"]).is_file()
    assert not ctx["db_path"].exists()


def test_translate_prompt_falls_back_to_default(split):
    """No custom prompt in the export: the built-in default is used."""
    from asclepius.llm.prompt_manager import get_default_prompt
    from asclepius.share.read_store import get_translation_prompt
    from asclepius.share.state import open_share_db

    ctx = split
    # Rewrite the export's meta row in a copy: the published file is
    # immutable for readers, so publish a modified copy by rename.
    export_file = ctx["export"] / "export.sqlite"
    tmp = ctx["export"] / "export.edit.sqlite"
    tmp.write_bytes(export_file.read_bytes())
    conn = sqlite3.connect(str(tmp))
    try:
        conn.execute("UPDATE meta SET value = NULL WHERE key = 'translation_prompt'")
        conn.commit()
    finally:
        conn.close()
    tmp.replace(export_file)

    async def _get():
        async with open_share_db() as db:
            return await get_translation_prompt(db)

    assert asyncio.run(_get()) == get_default_prompt("translation")


# ── HTTP errors and core down ───────────────────────────────────────


def test_http_errors_go_to_state_with_tokens_redacted(split):
    ctx = split
    fake = secrets.token_urlsafe(32)
    app = _share_app()
    with TestClient(app) as client:
        res = client.post(f"/api/share/{fake}/verify-otp", json={"code": "1"}, headers=CSRF)
        assert 400 <= res.status_code < 500
        res = client.post(
            f"/api/share/{ctx['token']}/verify-otp", json={"code": "000000"}, headers=CSRF
        )
        assert res.status_code in (410, 422)
    state = _state_db()
    try:
        rows = [dict(r) for r in state.execute("SELECT method, path, status FROM http_errors")]
    finally:
        state.close()
    assert len(rows) >= 2
    blob = json.dumps(rows)
    assert fake not in blob and ctx["token"] not in blob
    assert all(r["path"].startswith("/api/share/{token}/") for r in rows)
    assert all(r["method"] == "POST" and 400 <= r["status"] <= 599 for r in rows)
    assert not ctx["db_path"].exists()


def test_core_down_then_ingestion_after_restart(split):
    """Plan 4.3 "core down": the doctor works while core is away; when
    core is back its ingestion copies the audit and error rows."""
    from asclepius.share.ingest import run_ingestion

    ctx = split
    app = _share_app()
    with TestClient(app) as client:
        _login(client, ctx)
        doc_id = ctx["seed"]["doc_id"]
        assert client.get(f"/api/share/documents/{doc_id}", headers=CSRF).status_code == 200
        assert client.get("/api/share/documents/999999", headers=CSRF).status_code >= 400

    ctx["core_back"]()
    result = asyncio.run(run_ingestion(str(ctx["db_path"])))
    assert result.audit_copied >= 3
    assert result.http_errors_copied >= 1

    core = sqlite3.connect(str(ctx["db_path"]))
    try:
        actions = {
            r[0]
            for r in core.execute(
                "SELECT action FROM document_share_audit WHERE share_id = ?", (ctx["share_id"],)
            )
        }
        errors = core.execute(
            "SELECT user_id, details FROM audit_log"
            " WHERE action = 'http.error' AND resource_type = 'share-http'"
        ).fetchall()
        cursors = dict(core.execute("SELECT name, last_id FROM share_ingest_cursor"))
    finally:
        core.close()
    assert {"otp_request", "otp_verify_ok", "view_doc"} <= actions
    assert errors and all(user is None for user, _ in errors)
    assert all(json.loads(d)["path"].startswith("/api/share/") for _, d in errors)
    assert cursors["audit"] > 0 and cursors["http_errors"] > 0


# ── Ingestion of http_errors and the core cursor ────────────────────


def _core_ready(share_app, tmp_path, monkeypatch):
    from asclepius.share.paths import EXPORT_DIR_ENV, STATE_DIR_ENV

    monkeypatch.setenv(EXPORT_DIR_ENV, str(tmp_path / "share-export"))
    monkeypatch.setenv(STATE_DIR_ENV, str(tmp_path / "share-state"))
    app, vault, db_path = share_app
    with TestClient(app):
        pass
    return db_path


def _insert_errors(rows: list[tuple]) -> None:
    state = _state_db()
    try:
        state.executemany(
            "INSERT INTO http_errors (method, path, status, client_ip, created_at)"
            " VALUES (?, ?, ?, ?, ?)",
            rows,
        )
        state.commit()
    finally:
        state.close()


def _share_http_rows(db_path) -> list[dict]:
    core = sqlite3.connect(str(db_path))
    try:
        return [
            {"details": json.loads(r[0]), "ip": r[1], "created_at": r[2]}
            for r in core.execute(
                "SELECT details, ip_address, created_at FROM audit_log"
                " WHERE resource_type = 'share-http' ORDER BY id"
            )
        ]
    finally:
        core.close()


def test_forged_http_error_rows_are_rejected(share_app, tmp_path, monkeypatch, caplog):
    from asclepius.share.ingest import HTTP_ERROR_PATH_MAX, run_ingestion

    db_path = _core_ready(share_app, tmp_path, monkeypatch)
    ts = "2026-12-04 01:02:03"
    canary = "CANARY-HTTP-ERROR-7a7a"
    _insert_errors(
        [
            ("GET", "/api/share/me", 410, "203.0.113.5", ts),  # good
            ("GET", "/api/share/me", 200, None, ts),  # not an error
            ("GET", "/api/share/me", 600, None, ts),  # out of range
            ("BREW", "/api/share/me", 418, None, ts),  # unknown method
            ("GET", "no-slash-" + canary, 404, None, ts),  # bad path
            ("GET", "/api/x\n" + canary, 404, None, ts),  # control char
            ("GET", "/api/share/me", 404, "x" * 65, ts),  # ip too long
            ("GET", "/api/share/me", 404, None, "yesterday " + canary),  # bad timestamp
            ("POST", "/api/" + "a/" * 400, 404, None, ts),  # long path, truncated
        ]
    )
    result = asyncio.run(run_ingestion(str(db_path)))
    assert result.http_errors_copied == 2
    assert sum(result.http_errors_rejected.values()) == 7
    rows = _share_http_rows(db_path)
    assert rows[0] == {
        "details": {"method": "GET", "path": "/api/share/me", "status": 410},
        "ip": "203.0.113.5",
        "created_at": ts,
    }
    assert len(rows[1]["details"]["path"]) <= HTTP_ERROR_PATH_MAX
    assert canary not in caplog.text
    # Ingested rows are gone from the state store.
    state = _state_db()
    try:
        assert state.execute("SELECT COUNT(*) FROM http_errors").fetchone()[0] == 0
    finally:
        state.close()


def test_http_error_ingestion_is_capped_per_run(share_app, tmp_path, monkeypatch):
    import asclepius.share.ingest as ingest

    db_path = _core_ready(share_app, tmp_path, monkeypatch)
    monkeypatch.setattr(ingest, "HTTP_ERROR_BATCH", 2)
    monkeypatch.setattr(ingest, "HTTP_ERROR_MAX_PER_RUN", 4)
    _insert_errors([("GET", f"/api/share/x{i}", 404, None, "2026-12-04 01:02:03") for i in range(7)])
    assert asyncio.run(ingest.run_ingestion(str(db_path))).http_errors_copied == 4
    assert asyncio.run(ingest.run_ingestion(str(db_path))).http_errors_copied == 3
    assert len(_share_http_rows(db_path)) == 7


def test_rewinding_the_state_cursor_changes_nothing(share_app, tmp_path, monkeypatch):
    """The cursors live in core: a compromised share container that
    rewinds the state store's ``ingest_cursor`` table cannot make core
    copy rows again."""
    from asclepius.share.ingest import run_ingestion

    db_path = _core_ready(share_app, tmp_path, monkeypatch)
    app, vault, _ = share_app
    with TestClient(app) as client:
        seed = _seed_minimal(db_path, vault)
        res = _create_share(client, seed, otp_delivery="manual", contact="phone")
        token = res.json()["share_url"].rsplit("/", 1)[-1]
        assert client.post(f"/api/share/{token}/request-otp", headers=CSRF).status_code == 204
    _insert_errors([("GET", "/api/share/me", 410, None, "2026-12-04 01:02:03")])

    first = asyncio.run(run_ingestion(str(db_path)))
    assert first.audit_copied >= 1 and first.http_errors_copied == 1

    def _counts():
        core = sqlite3.connect(str(db_path))
        try:
            return (
                core.execute("SELECT COUNT(*) FROM document_share_audit").fetchone()[0],
                core.execute(
                    "SELECT COUNT(*) FROM audit_log WHERE resource_type = 'share-http'"
                ).fetchone()[0],
            )
        finally:
            core.close()

    before = _counts()
    state = _state_db()
    try:
        state.execute(
            "INSERT OR REPLACE INTO ingest_cursor (name, last_id) VALUES ('audit', 0),"
            " ('http_errors', 0)"
        )
        state.commit()
    finally:
        state.close()
    again = asyncio.run(run_ingestion(str(db_path)))
    assert again.audit_copied == 0 and again.http_errors_copied == 0
    assert _counts() == before


def test_recreated_state_store_is_ingested_from_the_start(share_app, tmp_path, monkeypatch):
    """A wiped state directory restarts the row ids; the core cursor is
    reset so the new rows are not skipped."""
    from asclepius.share.ingest import run_ingestion
    from asclepius.share.paths import state_db_path

    db_path = _core_ready(share_app, tmp_path, monkeypatch)
    rows = [("GET", f"/api/share/a{i}", 404, None, "2026-12-04 01:02:03") for i in range(3)]
    _insert_errors(rows)
    assert asyncio.run(run_ingestion(str(db_path))).http_errors_copied == 3

    from asclepius.share.state import _schema_ready

    for suffix in ("", "-wal", "-shm"):
        Path(str(state_db_path()) + suffix).unlink(missing_ok=True)
    _schema_ready.clear()
    asyncio.run(_recreate_state())
    _insert_errors([("GET", "/api/share/new", 404, None, "2026-12-04 01:02:03")])
    assert asyncio.run(run_ingestion(str(db_path))).http_errors_copied == 1
    assert _share_http_rows(db_path)[-1]["details"]["path"] == "/api/share/new"


async def _recreate_state():
    from asclepius.share.state import ensure_state_schema

    await ensure_state_schema()
