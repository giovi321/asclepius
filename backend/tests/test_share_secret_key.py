"""The share secret key (``ASCLEPIUS_SHARE_SECRET_KEY``).

- Core needs both keys and they must differ; production refuses to start
  without the share key, development falls back with a warning.
- Share mode needs the share key and refuses the core key, whether it
  comes from the environment or from the settings file.
- The URL token stays under the core key; the OTP hash and the manual
  OTP use the share key.
- A pending OTP made under another key is never served to the admin and
  is burned on verify: no 500, no match.
"""

from __future__ import annotations

import logging
import secrets

import pytest
from fastapi.testclient import TestClient

from tests.test_share_e2e import _create_share, _seed_minimal, _state_db
from tests.test_share_hardening import CSRF, _admin, _db

CORE = "ASCLEPIUS_SECRET_KEY"
SHARE = "ASCLEPIUS_SHARE_SECRET_KEY"


def _cfg(env: str = "production", secret: str | None = None):
    from asclepius.config.models import AppConfig

    cfg = AppConfig()
    cfg.server.environment = env
    cfg.auth.cookie_secure = True
    if secret is not None:
        cfg.auth.secret_key = secret
    return cfg


def _validate(cfg) -> None:
    from asclepius.config.resolver import _validate_production_config

    _validate_production_config(cfg)


# ── Validation: core mode ────────────────────────────────────────────


def test_core_production_accepts_two_distinct_keys(monkeypatch):
    monkeypatch.delenv("ASCLEPIUS_MODE", raising=False)
    monkeypatch.setenv(SHARE, secrets.token_urlsafe(48))
    _validate(_cfg(secret=secrets.token_urlsafe(48)))


def test_core_production_refuses_missing_share_key(monkeypatch):
    monkeypatch.delenv("ASCLEPIUS_MODE", raising=False)
    monkeypatch.delenv(SHARE, raising=False)
    with pytest.raises(RuntimeError, match=SHARE):
        _validate(_cfg(secret=secrets.token_urlsafe(48)))


@pytest.mark.parametrize("bad", ["REPLACE_ME_WITH_A_RANDOM_48_CHAR_STRING", "short-but-real"])
def test_core_production_refuses_weak_share_key(monkeypatch, bad):
    monkeypatch.delenv("ASCLEPIUS_MODE", raising=False)
    monkeypatch.setenv(SHARE, bad)
    with pytest.raises(RuntimeError, match=SHARE):
        _validate(_cfg(secret=secrets.token_urlsafe(48)))


def test_core_production_refuses_share_key_equal_to_core_key(monkeypatch):
    key = secrets.token_urlsafe(48)
    monkeypatch.delenv("ASCLEPIUS_MODE", raising=False)
    monkeypatch.setenv(SHARE, key)
    with pytest.raises(RuntimeError, match="must differ"):
        _validate(_cfg(secret=key))


def test_core_development_warns_and_falls_back(monkeypatch, caplog):
    from asclepius.config import get_config, get_share_secret_key

    monkeypatch.delenv("ASCLEPIUS_MODE", raising=False)
    monkeypatch.delenv(SHARE, raising=False)
    with caplog.at_level(logging.WARNING, logger="asclepius.config.resolver"):
        _validate(_cfg(env="development", secret=secrets.token_urlsafe(48)))
    assert SHARE in caplog.text

    get_config.cache_clear()
    try:
        fallback = get_share_secret_key()
        assert fallback
        assert fallback != get_config().auth.secret_key
        assert get_share_secret_key() == fallback  # stable across calls
    finally:
        get_config.cache_clear()


def test_get_share_secret_key_refuses_production_without_key(monkeypatch):
    from asclepius.config import get_config, get_share_secret_key

    monkeypatch.delenv(SHARE, raising=False)
    get_config.cache_clear()
    cfg = get_config()
    monkeypatch.setattr(cfg.server, "environment", "production")
    try:
        with pytest.raises(RuntimeError, match=SHARE):
            get_share_secret_key()
    finally:
        get_config.cache_clear()


# ── Validation: share mode ───────────────────────────────────────────


def test_share_production_accepts_share_key_only(monkeypatch):
    monkeypatch.setenv("ASCLEPIUS_MODE", "share")
    monkeypatch.delenv(CORE, raising=False)
    monkeypatch.setenv(SHARE, secrets.token_urlsafe(48))
    # auth.secret_key keeps the model default: share mode never needs it.
    _validate(_cfg())


def test_share_production_refuses_core_key_in_env(monkeypatch):
    monkeypatch.setenv("ASCLEPIUS_MODE", "share")
    monkeypatch.setenv(CORE, secrets.token_urlsafe(48))
    monkeypatch.setenv(SHARE, secrets.token_urlsafe(48))
    with pytest.raises(RuntimeError, match=f"{CORE} is set in share mode"):
        _validate(_cfg())


def test_share_production_refuses_core_key_in_settings_file(monkeypatch):
    monkeypatch.setenv("ASCLEPIUS_MODE", "share")
    monkeypatch.delenv(CORE, raising=False)
    monkeypatch.setenv(SHARE, secrets.token_urlsafe(48))
    with pytest.raises(RuntimeError, match="auth.secret_key is present"):
        _validate(_cfg(secret=secrets.token_urlsafe(48)))


def test_share_production_refuses_missing_share_key(monkeypatch):
    monkeypatch.setenv("ASCLEPIUS_MODE", "share")
    monkeypatch.delenv(CORE, raising=False)
    monkeypatch.delenv(SHARE, raising=False)
    with pytest.raises(RuntimeError, match=SHARE):
        _validate(_cfg())


def test_share_mode_refusal_reaches_get_config(monkeypatch, tmp_path):
    """A stale .env that still passes the core key stops the share
    container at its first config load."""
    from asclepius.config import get_config

    monkeypatch.setenv("ASCLEPIUS_MODE", "share")
    monkeypatch.setenv("ASCLEPIUS_ENV", "production")
    monkeypatch.setenv("ASCLEPIUS_COOKIE_SECURE", "1")
    monkeypatch.setenv("ASCLEPIUS_CONFIG_PATH", str(tmp_path / "share-settings.yaml"))
    monkeypatch.setenv(CORE, secrets.token_urlsafe(48))
    monkeypatch.setenv(SHARE, secrets.token_urlsafe(48))
    get_config.cache_clear()
    try:
        with pytest.raises(RuntimeError, match=f"{CORE} is set in share mode"):
            get_config()
        monkeypatch.delenv(CORE)
        get_config.cache_clear()
        assert get_config().server.environment == "production"
    finally:
        get_config.cache_clear()


# ── Key separation in atrest ─────────────────────────────────────────


def test_token_uses_core_key_and_otp_uses_share_key(monkeypatch):
    from asclepius.config import get_config
    from asclepius.share import atrest

    monkeypatch.setenv(CORE, "c" * 48)
    monkeypatch.setenv(SHARE, "s" * 48)
    get_config.cache_clear()
    try:
        token = atrest.encrypt_secret("the-url-token")
        otp = atrest.encrypt_otp_clear("123456")
        digest = atrest.otp_digest("123456")
        assert atrest.otp_digest_is_current(digest)

        # Rotating the share key leaves the token readable and kills the OTP.
        monkeypatch.setenv(SHARE, "t" * 48)
        assert atrest.decrypt_secret(token) == "the-url-token"
        assert atrest.decrypt_otp_clear(otp) is None
        assert not atrest.otp_digest_is_current(digest)

        # Rotating the core key leaves the OTP readable and kills the token.
        monkeypatch.setenv(SHARE, "s" * 48)
        monkeypatch.setenv(CORE, "d" * 48)
        get_config.cache_clear()
        assert atrest.decrypt_otp_clear(otp) == "123456"
        assert atrest.otp_digest_is_current(digest)
        assert atrest.decrypt_secret(token) is None
    finally:
        get_config.cache_clear()


def test_otp_values_do_not_cross_over(monkeypatch):
    """An OTP ciphertext never decrypts as a token and vice versa."""
    from asclepius.share import atrest

    monkeypatch.setenv(SHARE, "s" * 48)
    assert atrest.decrypt_secret(atrest.encrypt_otp_clear("123456")) is None
    assert atrest.decrypt_otp_clear(atrest.encrypt_secret("tok")) is None


@pytest.mark.parametrize("stored", [None, "", "abc", "deadbeef" * 8, "zzzzzzzz:" + "0" * 64])
def test_foreign_digests_are_not_current(stored):
    from asclepius.share.atrest import otp_digest_is_current

    assert not otp_digest_is_current(stored)


# ── Pending OTP after a key change: degrade, never 500 ───────────────


def _pending_otp(share_id):
    """Newest OTP row of the share in the state store."""
    state = _state_db()
    try:
        return state.execute(
            "SELECT id, otp_clear, consumed_at FROM otps"
            " WHERE share_id = ? ORDER BY id DESC LIMIT 1",
            (share_id,),
        ).fetchone()
    finally:
        state.close()


def _active_otp(client, seed, share_id):
    res = client.get(f"/api/shares/{share_id}/active-otp", cookies=_admin(seed))
    assert res.status_code == 200, res.text
    return res.json()["active_otp"]


def test_pending_manual_otp_is_burned_after_share_key_change(share_app, monkeypatch):
    app, vault, db_path = share_app
    monkeypatch.setenv(SHARE, "old-share-key-" + "a" * 40)
    with TestClient(app) as client:
        seed = _seed_minimal(db_path, vault)
        res = _create_share(client, seed, otp_delivery="manual", contact="phone")
        share_id = res.json()["share_id"]
        token = res.json()["share_url"].rsplit("/", 1)[-1]
        assert client.post(f"/api/share/{token}/request-otp", headers=CSRF).status_code == 204
        code = _active_otp(client, seed, share_id)["code"]

        monkeypatch.setenv(SHARE, "new-share-key-" + "b" * 40)

        # Admin read-back: no code, no error.
        assert _active_otp(client, seed, share_id) is None
        res = client.get(
            f"/api/shares/{share_id}/audit",
            params={"include_active_otp": True},
            cookies=_admin(seed),
        )
        assert res.status_code == 200, res.text
        assert res.json()["active_otp"] is None

        # Verify with the right old code: a form error, and the row is burned.
        res = client.post(f"/api/share/{token}/verify-otp", json={"code": code}, headers=CSRF)
        assert res.status_code == 422, res.text
        assert _pending_otp(share_id)["consumed_at"] is not None

        # A fresh code under the new key works.
        assert client.post(f"/api/share/{token}/request-otp", headers=CSRF).status_code == 204
        new_code = _active_otp(client, seed, share_id)["code"]
        res = client.post(f"/api/share/{token}/verify-otp", json={"code": new_code}, headers=CSRF)
        assert res.status_code == 200, res.text


def _legacy_otp_values(code: str) -> tuple[str, str]:
    """``(otp_hash, otp_clear)`` as the code before the share key wrote
    them: an unprefixed HMAC under the core key and ``otp_clear`` under the
    core-key Fernet."""
    import hashlib
    import hmac

    from asclepius.share.atrest import encrypt_secret

    return (
        hmac.new(b"x" * 64, code.encode(), hashlib.sha256).hexdigest(),
        encrypt_secret(code),
    )


def test_legacy_core_key_otp_row_is_burned(share_app):
    """A pending row in the state store written under the core key is
    treated as no code."""
    app, vault, db_path = share_app
    with TestClient(app) as client:
        seed = _seed_minimal(db_path, vault)
        res = _create_share(client, seed, otp_delivery="manual", contact="phone")
        share_id = res.json()["share_id"]
        token = res.json()["share_url"].rsplit("/", 1)[-1]

        legacy_hash, legacy_clear = _legacy_otp_values("654321")
        state = _state_db()
        try:
            state.execute(
                "INSERT INTO otps (share_id, otp_hash, otp_clear, expires_at)"
                " VALUES (?, ?, ?, '2999-01-01T00:00:00')",
                (share_id, legacy_hash, legacy_clear),
            )
            state.commit()
        finally:
            state.close()

        assert _active_otp(client, seed, share_id) is None
        res = client.post(f"/api/share/{token}/verify-otp", json={"code": "654321"}, headers=CSRF)
        assert res.status_code == 422, res.text
        row = _pending_otp(share_id)
        assert row["consumed_at"] is not None
        assert row["otp_clear"] is None


def test_upgrade_copies_legacy_otp_which_then_burns(share_app):
    """Upgrade path end to end: a pending manual OTP in the core table,
    keyed with the core key, goes through the one-time state copy; the
    admin then sees no code and the doctor's correct old code burns with
    422, never a 500."""
    import asyncio

    from asclepius.db.connection import open_db
    from asclepius.db.init import _run_once
    from asclepius.share.core_sync import LEGACY_STATE_COPY_KEY, copy_legacy_state

    app, vault, db_path = share_app
    with TestClient(app) as client:
        seed = _seed_minimal(db_path, vault)
        res = _create_share(client, seed, otp_delivery="manual", contact="phone")
        share_id = res.json()["share_id"]
        token = res.json()["share_url"].rsplit("/", 1)[-1]

    legacy_hash, legacy_clear = _legacy_otp_values("135790")
    core = _db(db_path)
    try:
        core.execute(
            "INSERT INTO document_share_otps (share_id, otp_hash, otp_clear, expires_at)"
            " VALUES (?, ?, ?, '2999-01-01T00:00:00')",
            (share_id, legacy_hash, legacy_clear),
        )
        core.execute("DELETE FROM schema_migrations WHERE key = ?", (LEGACY_STATE_COPY_KEY,))
        core.commit()
    finally:
        core.close()

    async def _copy():
        async with open_db(str(db_path)) as db:
            await _run_once(db, LEGACY_STATE_COPY_KEY, copy_legacy_state)

    asyncio.run(_copy())
    copied = _pending_otp(share_id)
    assert copied is not None and copied["consumed_at"] is None

    with TestClient(app) as client:
        assert _active_otp(client, seed, share_id) is None
        res = client.post(f"/api/share/{token}/verify-otp", json={"code": "135790"}, headers=CSRF)
        assert res.status_code == 422, res.text
        row = _pending_otp(share_id)
        assert row["consumed_at"] is not None and row["otp_clear"] is None
        # The doctor asks again and gets in.
        assert client.post(f"/api/share/{token}/request-otp", headers=CSRF).status_code == 204
        code = _active_otp(client, seed, share_id)["code"]
        res = client.post(f"/api/share/{token}/verify-otp", json={"code": code}, headers=CSRF)
        assert res.status_code == 200, res.text
