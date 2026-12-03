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


async def test_m1_existing_user_backfilled_then_bound_on_sub(
    unauthed_client, oidc_idp, db_path
):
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
