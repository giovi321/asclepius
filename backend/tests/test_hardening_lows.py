"""Regression tests for the branch-3 hardening items of the 2026-12 audit.

Each test fails on the code before the fix. Grouped by audit id (M1, M2,
M7, M11, M12, X5 and the low-severity items).
"""

import base64
import json
import time
from urllib.parse import parse_qs, urlparse

import aiosqlite
import pytest

ISSUER = "https://idp.example.test/application/o/asclepius/"
CLIENT_ID = "asclepius-client"


async def _exec(db_path, sql, params=()):
    async with aiosqlite.connect(db_path) as conn:
        await conn.execute("PRAGMA foreign_keys=ON")
        cur = await conn.execute(sql, params)
        await conn.commit()
        return cur.lastrowid


async def _fetchone(db_path, sql, params=()):
    async with aiosqlite.connect(db_path) as conn:
        cur = await conn.execute(sql, params)
        return await cur.fetchone()


# ── M1: OIDC state / PKCE / nonce / (iss, sub) binding ───────────────────


def _jwt(claims: dict) -> str:
    def enc(obj):
        raw = json.dumps(obj).encode()
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()

    return f"{enc({'alg': 'RS256', 'typ': 'JWT'})}.{enc(claims)}.sig"


class _FakeResp:
    def __init__(self, data):
        self._data = data

    def json(self):
        return self._data


class _FakeOidcClient:
    """Stands in for authlib's client in the callback; records the call."""

    def __init__(self, idp):
        self.idp = idp

    def create_authorization_url(self, url, **kwargs):
        from authlib.integrations.httpx_client import AsyncOAuth2Client

        real = AsyncOAuth2Client(client_id=CLIENT_ID, code_challenge_method="S256")
        return real.create_authorization_url(url, **kwargs)

    async def fetch_token(self, url, **kwargs):
        self.idp["fetch_kwargs"] = kwargs
        claims = {
            "iss": ISSUER,
            "aud": CLIENT_ID,
            "exp": int(time.time()) + 300,
            "iat": int(time.time()),
            "sub": self.idp["sub"],
            "nonce": self.idp.get("nonce_override") or self.idp["nonce"],
        }
        return {"access_token": "at", "id_token": _jwt(claims)}

    async def get(self, url):
        return _FakeResp(
            {
                "sub": self.idp["sub"],
                "preferred_username": self.idp["username"],
                "name": self.idp["username"],
                "groups": self.idp.get("groups", []),
            }
        )


@pytest.fixture
def oidc_idp(app, monkeypatch):
    from asclepius.auth import oidc
    from asclepius.config import get_config

    cfg = get_config()
    cfg.oidc.enabled = True
    cfg.oidc.provider_url = ISSUER
    cfg.oidc.client_id = CLIENT_ID
    cfg.oidc.client_secret = "secret"

    idp = {"sub": "sub-admin", "username": "admin"}

    async def fake_metadata(_url):
        return {
            "issuer": ISSUER,
            "authorization_endpoint": "https://idp.example.test/authorize",
            "token_endpoint": "https://idp.example.test/token",
            "userinfo_endpoint": "https://idp.example.test/userinfo",
        }

    monkeypatch.setattr(oidc, "_fetch_oidc_metadata", fake_metadata)
    monkeypatch.setattr(oidc, "_get_oidc_client", lambda: _FakeOidcClient(idp))
    return idp


async def _oidc_start(ac, idp):
    resp = await ac.get("/api/auth/oidc/login")
    assert resp.status_code == 307, resp.text
    q = parse_qs(urlparse(resp.headers["location"]).query)
    idp["nonce"] = q["nonce"][0]
    return q


async def test_m1_login_sends_pkce_and_nonce(unauthed_client, oidc_idp):
    q = await _oidc_start(unauthed_client, oidc_idp)
    assert q["code_challenge_method"] == ["S256"]
    assert q["code_challenge"][0]
    assert q["nonce"][0] and q["state"][0]


async def test_m1_callback_rejects_foreign_state(unauthed_client, oidc_idp):
    await _oidc_start(unauthed_client, oidc_idp)
    # Attacker-authorised callback URL: valid cookie, different state.
    resp = await unauthed_client.get("/api/auth/oidc/callback?code=c&state=attacker-state")
    assert resp.status_code == 400
    assert "asclepius_session" not in resp.cookies


async def test_m1_callback_rejects_nonce_mismatch(unauthed_client, oidc_idp):
    q = await _oidc_start(unauthed_client, oidc_idp)
    oidc_idp["nonce_override"] = "replayed-nonce"
    resp = await unauthed_client.get(f"/api/auth/oidc/callback?code=c&state={q['state'][0]}")
    assert resp.status_code == 400


async def test_m1_existing_user_backfilled_then_bound_on_sub(unauthed_client, oidc_idp, db_path):
    q = await _oidc_start(unauthed_client, oidc_idp)
    resp = await unauthed_client.get(f"/api/auth/oidc/callback?code=c&state={q['state'][0]}")
    assert resp.status_code == 307, resp.text
    assert oidc_idp["fetch_kwargs"]["code_verifier"]
    assert oidc_idp["fetch_kwargs"]["state"] == q["state"][0]
    row = await _fetchone(
        db_path, "SELECT oidc_issuer, oidc_sub FROM users WHERE username = 'admin'"
    )
    assert row == (ISSUER, "sub-admin")
    me = await unauthed_client.get("/api/auth/me")
    assert me.status_code == 200 and me.json()["username"] == "admin"

    # The IdP username changes: the bound sub still maps to the same user.
    unauthed_client.cookies.clear()
    oidc_idp["username"] = "renamed-at-idp"
    q = await _oidc_start(unauthed_client, oidc_idp)
    resp = await unauthed_client.get(f"/api/auth/oidc/callback?code=c&state={q['state'][0]}")
    assert resp.status_code == 307
    me = await unauthed_client.get("/api/auth/me")
    assert me.json()["username"] == "admin"


async def test_m1_other_identity_claiming_bound_username_is_refused(
    unauthed_client, oidc_idp, db_path
):
    await _exec(
        db_path,
        "UPDATE users SET oidc_issuer = ?, oidc_sub = 'sub-admin' WHERE username = 'admin'",
        (ISSUER,),
    )
    oidc_idp["sub"] = "sub-attacker"
    q = await _oidc_start(unauthed_client, oidc_idp)
    resp = await unauthed_client.get(f"/api/auth/oidc/callback?code=c&state={q['state'][0]}")
    assert resp.status_code == 403


def _sync_admin_group():
    from asclepius.config import get_config

    cfg = get_config().oidc
    cfg.sync_roles = True
    cfg.admin_roles = ["asclepius-admins"]
    cfg.editor_roles = ["asclepius-editors"]


async def test_m1_bound_account_refuses_new_subject_without_admin_group(
    unauthed_client, oidc_idp, db_path
):
    _sync_admin_group()
    await _exec(
        db_path,
        "UPDATE users SET oidc_issuer = ?, oidc_sub = 'sub-admin' WHERE username = 'admin'",
        (ISSUER,),
    )
    oidc_idp["sub"] = "sub-recreated"
    oidc_idp["groups"] = ["asclepius-editors"]
    q = await _oidc_start(unauthed_client, oidc_idp)
    resp = await unauthed_client.get(f"/api/auth/oidc/callback?code=c&state={q['state'][0]}")
    assert resp.status_code == 403


async def test_m1_admin_group_relinks_recreated_idp_user(unauthed_client, oidc_idp, db_path):
    _sync_admin_group()
    await _exec(
        db_path,
        "UPDATE users SET oidc_issuer = ?, oidc_sub = 'sub-admin' WHERE username = 'admin'",
        (ISSUER,),
    )
    oidc_idp["sub"] = "sub-recreated"
    oidc_idp["groups"] = ["asclepius-admins"]
    q = await _oidc_start(unauthed_client, oidc_idp)
    resp = await unauthed_client.get(f"/api/auth/oidc/callback?code=c&state={q['state'][0]}")
    assert resp.status_code in (302, 303, 307), resp.text
    import aiosqlite

    async with aiosqlite.connect(db_path) as db:
        row = await (
            await db.execute("SELECT oidc_sub, role FROM users WHERE username = 'admin'")
        ).fetchone()
    assert row == ("sub-recreated", "admin")


# ── M2: X-Forwarded-For is trusted only for the configured proxy hops ────


def test_m2_client_ip_uses_rightmost_trusted_hop():
    from asclepius.audit.service import client_ip_from

    # One proxy (default): Apache appends the real peer on the right.
    assert client_ip_from("6.6.6.6, 203.0.113.9", "10.0.0.2", 1) == "203.0.113.9"
    assert client_ip_from("203.0.113.9", "10.0.0.2", 1) == "203.0.113.9"
    # Two proxies.
    assert client_ip_from("6.6.6.6, 203.0.113.9, 10.0.0.5", "10.0.0.2", 2) == "203.0.113.9"
    # No header, or proxies disabled: the TCP peer.
    assert client_ip_from(None, "10.0.0.2", 1) == "10.0.0.2"
    assert client_ip_from("6.6.6.6", "10.0.0.2", 0) == "10.0.0.2"


async def test_m2_rotating_forwarded_for_does_not_reset_login_limit(unauthed_client):
    from asclepius.config import get_config

    attempts = get_config().auth.login_max_attempts
    for i in range(attempts):
        resp = await unauthed_client.post(
            "/api/auth/login",
            json={"username": "admin", "password": "wrong-password"},
            headers={"X-Forwarded-For": f"198.51.100.{i}, 203.0.113.9"},
        )
        assert resp.status_code == 401
    resp = await unauthed_client.post(
        "/api/auth/login",
        json={"username": "admin", "password": "wrong-password"},
        headers={"X-Forwarded-For": "198.51.100.250, 203.0.113.9"},
    )
    assert resp.status_code == 429


# ── M11: secret keys copied from the repo examples are refused ───────────


@pytest.mark.parametrize(
    "key",
    [
        "REPLACE_ME_WITH_A_RANDOM_48_CHAR_STRING",
        "change-me-in-production",
        "replace_me_with_something_long_enough_1234567890",
    ],
)
def test_m11_placeholder_secret_rejected_in_production(key):
    from asclepius.config.models import AppConfig
    from asclepius.config.resolver import _validate_production_config

    cfg = AppConfig()
    cfg.server.environment = "production"
    cfg.auth.cookie_secure = True
    cfg.auth.secret_key = key
    with pytest.raises(RuntimeError):
        _validate_production_config(cfg)


def test_m11_real_secret_accepted_in_production():
    import secrets

    from asclepius.config.models import AppConfig
    from asclepius.config.resolver import _validate_production_config

    cfg = AppConfig()
    cfg.server.environment = "production"
    cfg.auth.cookie_secure = True
    cfg.auth.secret_key = secrets.token_urlsafe(48)
    _validate_production_config(cfg)


# ── X5: core container hardening in docker-compose.yml ───────────────────


def _compose():
    from pathlib import Path

    import yaml

    return yaml.safe_load((Path(__file__).resolve().parents[2] / "docker-compose.yml").read_text())


def test_x5_core_drops_capabilities_and_blocks_privilege_regain():
    core = _compose()["services"]["asclepius-core"]
    assert "no-new-privileges:true" in core.get("security_opt", [])
    assert core.get("cap_drop") == ["ALL"]
    # Only what the root entrypoint prelude needs before gosu drops to UID 1000.
    assert set(core.get("cap_add", [])) <= {"CHOWN", "DAC_OVERRIDE", "FOWNER", "SETUID", "SETGID"}


def test_x5_published_ports_default_to_loopback_but_stay_configurable():
    services = _compose()["services"]
    for name in ("asclepius-core", "asclepius-share"):
        for port in services[name]["ports"]:
            assert port.startswith("${ASCLEPIUS_HOST_IP:-127.0.0.1}:"), port
        env = services[name]["environment"]
        assert any(e.startswith("ASCLEPIUS_TRUSTED_PROXY_COUNT=") for e in env)


# ── M7: provider / SMTP test endpoints ───────────────────────────────────


async def _save_llm_provider(client, **fields):
    entry = {
        "id": "llm-a",
        "name": "OpenAI",
        "type": "openai",
        "base_url": "https://api.openai.example/v1",
        "api_key": "sk-stored-secret",
        "model": "gpt",
        "enabled": True,
    }
    entry.update(fields)
    resp = await client.put("/api/settings/llm-providers", json=[entry])
    return resp


@pytest.mark.parametrize(
    "url",
    [
        "http://169.254.169.254/latest/meta-data",
        "http://metadata.google.internal/computeMetadata/v1",
        "file:///etc/passwd",
        "http://[fe80::1]/",
        "http://0.0.0.0:11434",
    ],
)
async def test_m7_provider_base_url_rejects_metadata_and_odd_schemes(client, url):
    resp = await _save_llm_provider(client, id="llm-new", base_url=url)
    assert resp.status_code == 400
    resp = await client.post(
        "/api/settings/test-llm-provider",
        json={"provider": {"id": "x", "name": "x", "type": "openai", "base_url": url}},
    )
    assert resp.status_code == 400


async def test_m7_lan_and_loopback_providers_still_allowed(client):
    resp = await _save_llm_provider(
        client, id="llm-lan", type="ollama", base_url="http://192.168.1.20:11434", api_key=""
    )
    assert resp.status_code == 200
    resp = await _save_llm_provider(
        client, id="llm-lo", type="ollama", base_url="http://127.0.0.1:11434", api_key=""
    )
    assert resp.status_code == 200


async def test_m7_stored_key_not_sent_to_new_base_url(client, monkeypatch):
    from asclepius.settings import provider_routes

    assert (await _save_llm_provider(client)).status_code == 200
    sent = []

    async def fake_probe(eff_type, base_url, api_key, model, **kw):
        sent.append((base_url, api_key))
        return {"ok": True}

    monkeypatch.setattr(provider_routes, "_probe_metadata", fake_probe)
    # Inline test with the saved id, blank key, attacker URL.
    resp = await client.post(
        "/api/settings/test-llm-provider",
        json={
            "provider": {
                "id": "llm-a",
                "name": "OpenAI",
                "type": "openai",
                "base_url": "https://attacker.example/v1",
                "api_key": "",
                "model": "gpt",
            }
        },
    )
    assert all(key != "sk-stored-secret" for _url, key in sent), sent
    # Same URL: the stored key is reused.
    resp = await client.post(
        "/api/settings/test-llm-provider",
        json={
            "provider": {
                "id": "llm-a",
                "type": "openai",
                "base_url": "https://api.openai.example/v1/",
                "model": "gpt",
            }
        },
    )
    assert resp.status_code == 200
    assert sent[-1] == ("https://api.openai.example/v1/", "sk-stored-secret")


async def test_m7_credential_key_not_sent_to_inline_base_url(client, monkeypatch):
    from asclepius.settings import provider_routes

    resp = await client.put(
        "/api/settings/credentials",
        json=[
            {
                "id": "cred-1",
                "name": "OpenAI",
                "type": "openai",
                "base_url": "",
                "api_key": "sk-cred-secret",
            }
        ],
    )
    assert resp.status_code == 200, resp.text
    sent = []

    async def fake_probe(eff_type, base_url, api_key, model, **kw):
        sent.append((base_url, api_key))
        return {"ok": True}

    monkeypatch.setattr(provider_routes, "_probe_metadata", fake_probe)
    resp = await client.post(
        "/api/settings/test-llm-provider",
        json={
            "provider": {
                "id": "brand-new",
                "name": "x",
                "type": "openai",
                "credential_id": "cred-1",
                "base_url": "https://attacker.example/v1",
            }
        },
    )
    assert resp.status_code == 400
    assert sent == []


async def test_m7_saving_new_base_url_requires_the_key(client):
    assert (await _save_llm_provider(client)).status_code == 200
    resp = await _save_llm_provider(client, base_url="https://attacker.example/v1", api_key="")
    assert resp.status_code == 400
    resp = await _save_llm_provider(
        client, base_url="https://other.example/v1", api_key="sk-typed-again"
    )
    assert resp.status_code == 200


async def test_m7_probe_error_does_not_echo_response_body(monkeypatch):
    import httpx

    from asclepius.settings import provider_routes

    def handler(request):
        return httpx.Response(500, text="INTERNAL-SECRET-BODY")

    real_client = httpx.AsyncClient

    def fake_client(*a, **kw):
        kw["transport"] = httpx.MockTransport(handler)
        return real_client(*a, **kw)

    monkeypatch.setattr(provider_routes.httpx, "AsyncClient", fake_client)
    out = await provider_routes._probe_metadata("openai", "https://x.example/v1", "k", "m")
    assert out["ok"] is False
    assert "INTERNAL-SECRET-BODY" not in out["error"]


async def test_m7_smtp_host_change_requires_password_and_timeout_is_capped(client):
    resp = await client.patch(
        "/api/settings", json={"smtp_host": "mail.example.test", "smtp_password": "smtp-pw"}
    )
    assert resp.status_code == 200
    resp = await client.patch("/api/settings", json={"smtp_host": "attacker.example"})
    assert resp.status_code == 400
    resp = await client.patch("/api/settings", json={"smtp_timeout_seconds": 100000})
    assert resp.status_code == 422

    from asclepius.email.sender import SMTP_MAX_TIMEOUT_SECONDS, _smtp_timeout

    assert _smtp_timeout(100000) == SMTP_MAX_TIMEOUT_SECONDS
    assert _smtp_timeout(0) == 1.0


async def test_m7_oidc_provider_url_change_requires_client_secret(client):
    resp = await client.patch(
        "/api/settings",
        json={"oidc_provider_url": "https://idp.example.test/", "oidc_client_secret": "cs"},
    )
    assert resp.status_code == 200
    resp = await client.patch("/api/settings", json={"oidc_provider_url": "https://evil.test/"})
    assert resp.status_code == 400


# ── PATCH /settings must not echo submitted secrets ──────────────────────


async def test_patch_settings_does_not_echo_secrets(client):
    resp = await client.patch(
        "/api/settings",
        json={"smtp_host": "mail.example.test", "smtp_password": "very-secret-pw"},
    )
    assert resp.status_code == 200
    assert "very-secret-pw" not in resp.text
    assert set(resp.json()["changes"]) == {"smtp_host", "smtp_password"}


# ── Over-broad reads ─────────────────────────────────────────────────────


async def test_reads_non_admin_gets_no_provider_urls_or_credentials(client, make_user_client):
    assert (await _save_llm_provider(client)).status_code == 200
    viewer, _ = await make_user_client("viewer-reads", role="editor")

    resp = await viewer.get("/api/settings/llm-providers")
    assert resp.status_code == 200
    (entry,) = resp.json()
    assert entry["id"] == "llm-a" and entry["name"] == "OpenAI"
    assert "base_url" not in entry and "has_api_key" not in entry

    for path in (
        "/api/settings/credentials",
        "/api/settings/general-llm",
        "/api/settings/translation-defaults",
    ):
        assert (await viewer.get(path)).status_code == 403, path

    settings = (await viewer.get("/api/settings")).json()
    assert set(settings) == {"smtp"}
    assert set(settings["smtp"]) == {"enabled"}


async def test_reads_user_access_is_self_or_admin(client, make_user_client):
    a, uid_a = await make_user_client("reader-a")
    _b, uid_b = await make_user_client("reader-b")
    assert (await a.get(f"/api/settings/users/{uid_b}/access")).status_code == 403
    assert (await a.get(f"/api/settings/users/{uid_a}/access")).status_code == 200
    assert (await client.get(f"/api/settings/users/{uid_b}/access")).status_code == 200


async def test_reads_pipeline_status_hides_other_filenames(client, make_user_client):
    from asclepius.pipeline.processor import pipeline_status

    viewer, _ = await make_user_client("pipe-viewer")
    saved = dict(pipeline_status)
    try:
        pipeline_status["processing"] = "bob-hiv-result.pdf"
        pipeline_status["last_processed"] = "bob-hiv-result.pdf"
        pipeline_status["recent_errors"] = [{"file": "bob-hiv-result.pdf", "error": "x"}]
        pipeline_status["queued_files"] = [{"filename": "bob-hiv-result.pdf", "size": 1}]
        resp = await viewer.get("/api/pipeline/status")
        assert resp.status_code == 200
        assert "bob-hiv-result" not in resp.text
        admin_resp = await client.get("/api/pipeline/status")
        assert "bob-hiv-result" in admin_resp.text
    finally:
        pipeline_status.clear()
        pipeline_status.update(saved)


async def test_reads_normalization_hides_other_patients_entries(client, db_path, make_user_client):
    pa = await _exec(db_path, "INSERT INTO patients (slug, display_name) VALUES ('na', 'A')")
    pb = await _exec(db_path, "INSERT INTO patients (slug, display_name) VALUES ('nb', 'B')")
    d_a = await _exec(
        db_path,
        "INSERT INTO documents (patient_id, file_path, original_filename, status) "
        "VALUES (?, 'a.pdf', 'a.pdf', 'done')",
        (pa,),
    )
    d_b = await _exec(
        db_path,
        "INSERT INTO documents (patient_id, file_path, original_filename, status) "
        "VALUES (?, 'b.pdf', 'b.pdf', 'done')",
        (pb,),
    )
    n_a = await _exec(
        db_path,
        "INSERT INTO norm_diagnoses (canonical_code, canonical_display) VALUES ('t-rhin', 'Seasonal rhinitis')",
    )
    n_b = await _exec(
        db_path,
        "INSERT INTO norm_diagnoses (canonical_code, canonical_display) VALUES ('t-sec', 'Secret diagnosis')",
    )
    for did, pid, nid in ((d_a, pa, n_a), (d_b, pb, n_b)):
        await _exec(
            db_path,
            "INSERT INTO encounters (document_id, patient_id, norm_diagnosis_id) VALUES (?, ?, ?)",
            (did, pid, nid),
        )
    viewer, _ = await make_user_client("norm-viewer", patient_grants={pa: "viewer"})
    names = {
        e["canonical_display"] for e in (await viewer.get("/api/normalization/diagnoses")).json()
    }
    assert "Seasonal rhinitis" in names and "Secret diagnosis" not in names
    assert (await viewer.get(f"/api/normalization/diagnoses/{n_b}")).status_code == 404
    assert (await viewer.get(f"/api/normalization/diagnoses/{n_a}")).status_code == 200
    admin_names = {
        e["canonical_display"] for e in (await client.get("/api/normalization/diagnoses")).json()
    }
    assert "Secret diagnosis" in admin_names


# ── Backup download: private temp file, deleted, audited ─────────────────


async def test_backup_download_is_private_deleted_and_audited(client, db_path, monkeypatch):
    import os
    import tempfile

    from asclepius.backup import db as backup_db

    seen = {}
    real_snapshot = backup_db.snapshot_db

    def spy(src, dest):
        seen["dest"] = dest
        real_snapshot(src, dest)

    monkeypatch.setattr(backup_db, "snapshot_db", spy)
    resp = await client.get("/api/settings/backup")
    assert resp.status_code == 200
    dest = seen["dest"]
    # Not the predictable shared tempdir path, and gone after the response.
    assert os.path.dirname(dest) != tempfile.gettempdir()
    assert not os.path.exists(dest)
    assert not os.path.exists(os.path.dirname(dest))
    row = await _fetchone(
        db_path, "SELECT COUNT(*) FROM audit_log WHERE action = 'backup.download'"
    )
    assert row[0] == 1


# ── DELETE /patients/{id} with dependent records ─────────────────────────


async def test_delete_patient_with_lab_results_and_events_succeeds(client, db_path):
    pid = await _exec(db_path, "INSERT INTO patients (slug, display_name) VALUES ('del', 'Del')")
    ev = await _exec(
        db_path,
        "INSERT INTO medical_events (patient_id, title, event_type) VALUES (?, 'E', 'other')",
        (pid,),
    )
    did = await _exec(
        db_path,
        "INSERT INTO documents (patient_id, event_id, file_path, original_filename, status) "
        "VALUES (?, ?, 'd.pdf', 'd.pdf', 'done')",
        (pid, ev),
    )
    await _exec(
        db_path,
        "INSERT INTO lab_results (document_id, patient_id, test_name_original, value) "
        "VALUES (?, ?, 'Hb', 14.0)",
        (did, pid),
    )
    await _exec(
        db_path,
        "INSERT INTO vaccinations (document_id, patient_id, vaccine_name) VALUES (?, ?, 'X')",
        (did, pid),
    )
    resp = await client.delete(f"/api/patients/{pid}")
    assert resp.status_code == 200, resp.text
    assert (await _fetchone(db_path, "SELECT COUNT(*) FROM patients WHERE id = ?", (pid,)))[0] == 0
    assert (
        await _fetchone(db_path, "SELECT COUNT(*) FROM lab_results WHERE patient_id = ?", (pid,))
    )[0] == 0
    doc = await _fetchone(
        db_path, "SELECT patient_id, event_id FROM documents WHERE id = ?", (did,)
    )
    assert doc == (None, None)


# ── delete_event?delete_documents=true never removes a raw DB path ───────


async def test_delete_event_documents_does_not_remove_paths_outside_vault(
    client, db_path, tmp_path, tmp_vault
):
    outside = tmp_path / "outside-secret.txt"
    outside.write_text("keep me")
    inside = tmp_vault / "patients" / "ev" / "2024" / "doc.pdf"
    inside.parent.mkdir(parents=True)
    inside.write_bytes(b"%PDF-1.4")
    pid = await _exec(db_path, "INSERT INTO patients (slug, display_name) VALUES ('ev', 'Ev')")
    ev = await _exec(
        db_path,
        "INSERT INTO medical_events (patient_id, title, event_type) VALUES (?, 'E', 'other')",
        (pid,),
    )
    d_out = await _exec(
        db_path,
        "INSERT INTO documents (patient_id, event_id, file_path, original_filename, status) "
        "VALUES (?, ?, ?, 'x.txt', 'done')",
        (pid, ev, str(outside)),
    )
    d_in = await _exec(
        db_path,
        "INSERT INTO documents (patient_id, event_id, file_path, original_filename, status) "
        "VALUES (?, ?, 'patients/ev/2024/doc.pdf', 'doc.pdf', 'done')",
        (pid, ev),
    )
    resp = await client.delete(f"/api/events/{ev}?delete_documents=true")
    assert resp.status_code == 200, resp.text
    assert outside.exists()
    assert not inside.exists()
    for did in (d_out, d_in):
        row = await _fetchone(db_path, "SELECT COUNT(*) FROM documents WHERE id = ?", (did,))
        assert row[0] == 0


async def test_delete_event_documents_needs_write_on_every_document(
    client, db_path, make_user_client
):
    pid = await _exec(db_path, "INSERT INTO patients (slug, display_name) VALUES ('ew', 'Ew')")
    ev = await _exec(
        db_path,
        "INSERT INTO medical_events (patient_id, title, event_type) VALUES (?, 'E', 'other')",
        (pid,),
    )
    did = await _exec(
        db_path,
        "INSERT INTO documents (patient_id, event_id, file_path, original_filename, status) "
        "VALUES (?, ?, 'patients/ew/a.pdf', 'a.pdf', 'done')",
        (pid, ev),
    )
    viewer, _ = await make_user_client("ev-viewer", patient_grants={pid: "viewer"})
    resp = await viewer.delete(f"/api/events/{ev}?delete_documents=true")
    assert resp.status_code == 403
    row = await _fetchone(db_path, "SELECT COUNT(*) FROM documents WHERE id = ?", (did,))
    assert row[0] == 1


# ── Vault move: folder names with LIKE wildcards ─────────────────────────


async def test_vault_move_does_not_drag_rows_matching_like_wildcards(client, db_path, tmp_vault):
    src = tmp_vault / "patients" / "p_1"
    src.mkdir(parents=True)
    (src / "a.pdf").write_bytes(b"%PDF")
    other = tmp_vault / "patients" / "pX1"
    other.mkdir(parents=True)
    (other / "b.pdf").write_bytes(b"%PDF")
    d_src = await _exec(
        db_path,
        "INSERT INTO documents (file_path, original_filename, status) "
        "VALUES ('patients/p_1/a.pdf', 'a.pdf', 'done')",
    )
    d_other = await _exec(
        db_path,
        "INSERT INTO documents (file_path, original_filename, status) "
        "VALUES ('patients/pX1/b.pdf', 'b.pdf', 'done')",
    )
    resp = await client.post(
        "/api/vault/move", json={"from_path": "patients/p_1", "to_path": "patients/moved"}
    )
    assert resp.status_code == 200, resp.text
    row = await _fetchone(db_path, "SELECT file_path FROM documents WHERE id = ?", (d_src,))
    assert row[0] == "patients/moved/a.pdf"
    row = await _fetchone(db_path, "SELECT file_path FROM documents WHERE id = ?", (d_other,))
    assert row[0] == "patients/pX1/b.pdf"


# ── M12: OCR / DICOM resource caps, CPU work off the event loop ──────────


def test_m12_huge_page_is_rendered_under_the_pixel_cap():
    import fitz

    from asclepius.pipeline.vision_io import MAX_RENDER_PIXELS, capped_dpi

    doc = fitz.open()
    page = doc.new_page(width=14000, height=14000)  # ~194 inch square
    dpi = capped_dpi(page, 300)
    assert (14000 * dpi / 72) ** 2 <= MAX_RENDER_PIXELS
    assert capped_dpi(doc.new_page(width=595, height=842), 300) == 300  # A4 untouched
    doc.close()


async def test_m12_ocr_caps_pages_and_runs_tesseract_off_the_loop(tmp_path, monkeypatch):
    import threading

    import fitz

    from asclepius.config.models import AppConfig
    from asclepius.pipeline import ocr

    pdf = tmp_path / "many.pdf"
    doc = fitz.open()
    for _ in range(5):
        doc.new_page(width=100, height=100)
    doc.save(str(pdf))
    doc.close()

    threads = []

    def fake_tesseract(img, lang=None):
        threads.append(threading.current_thread())
        return "text"

    monkeypatch.setattr(ocr.pytesseract, "image_to_string", fake_tesseract)
    cfg = AppConfig()
    cfg.ocr.engine = "tesseract"
    cfg.pipeline.max_ocr_pages = 2
    pages = await ocr.extract_text_per_page(str(pdf), cfg)
    assert pages == ["text", "text"]
    assert threads and all(t is not threading.main_thread() for t in threads)


def test_m12_oversized_dicom_frame_is_not_decoded(monkeypatch, tmp_path):
    from asclepius.imaging import routes as imaging_routes

    class HugeDs:
        Rows = 100_000
        Columns = 100_000

        @property
        def pixel_array(self):
            raise AssertionError("pixel data must not be decoded")

    monkeypatch.setattr(imaging_routes.pydicom, "dcmread", lambda *_a, **_k: HugeDs())
    assert imaging_routes._render_frame_png(tmp_path / "x.dcm", None, None, False, 1) is None


def test_m12_frame_upscale_output_is_capped(monkeypatch, tmp_path):
    import io

    import numpy as np
    from PIL import Image

    from asclepius.imaging import routes as imaging_routes

    class SmallDs:
        Rows = 50
        Columns = 50
        pixel_array = np.arange(2500, dtype=np.uint16).reshape(50, 50)

    monkeypatch.setattr(imaging_routes.pydicom, "dcmread", lambda *_a, **_k: SmallDs())
    monkeypatch.setattr(imaging_routes, "MAX_FRAME_OUTPUT_PIXELS", 10_000)
    png = imaging_routes._render_frame_png(tmp_path / "x.dcm", None, None, False, 8)
    img = Image.open(io.BytesIO(png))
    assert img.width * img.height <= 10_000


# ── Setup wizard: bootstrap token + atomic first-admin creation ──────────


def _setup_body(token, username="first-admin"):
    return {
        "username": username,
        "password": "a-long-enough-password",
        "display_name": "First",
        "patient_name": "Pat",
        "setup_token": token,
    }


async def test_setup_requires_the_bootstrap_token(unauthed_client, db_path, monkeypatch):
    from asclepius.setup.routes import setup_token

    monkeypatch.delenv("ASCLEPIUS_SETUP_TOKEN", raising=False)
    await _exec(db_path, "DELETE FROM users")
    resp = await unauthed_client.post("/api/setup/complete", json=_setup_body("wrong"))
    assert resp.status_code == 403
    assert (await _fetchone(db_path, "SELECT COUNT(*) FROM users"))[0] == 0
    resp = await unauthed_client.post("/api/setup/complete", json=_setup_body(setup_token()))
    assert resp.status_code == 200, resp.text
    row = await _fetchone(db_path, "SELECT username, role FROM users")
    assert row == ("first-admin", "admin")


async def test_setup_env_token_and_populated_db(unauthed_client, db_path, monkeypatch):
    monkeypatch.setenv("ASCLEPIUS_SETUP_TOKEN", "operator-chosen-token")
    # Populated DB: refused as before, whatever the token.
    resp = await unauthed_client.post(
        "/api/setup/complete", json=_setup_body("operator-chosen-token")
    )
    assert resp.status_code == 400
    await _exec(db_path, "DELETE FROM users")
    resp = await unauthed_client.post(
        "/api/setup/complete", json=_setup_body("operator-chosen-token")
    )
    assert resp.status_code == 200


async def test_setup_concurrent_requests_create_one_admin(app, db_path, monkeypatch):
    import asyncio

    from httpx import ASGITransport, AsyncClient

    monkeypatch.setenv("ASCLEPIUS_SETUP_TOKEN", "race-token")
    await _exec(db_path, "DELETE FROM users")
    clients = [
        AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
            headers={"X-Requested-With": "XMLHttpRequest"},
        )
        for _ in range(4)
    ]
    try:
        results = await asyncio.gather(
            *(
                c.post("/api/setup/complete", json=_setup_body("race-token", f"racer{i}"))
                for i, c in enumerate(clients)
            )
        )
    finally:
        for c in clients:
            await c.aclose()
    assert sorted(r.status_code for r in results).count(200) == 1
    assert (await _fetchone(db_path, "SELECT COUNT(*) FROM users"))[0] == 1
