"""``share-settings.yaml`` (plan sections 3.7 and 4.1).

Core writes the config subset the share container runs on. A canary
planted in every secret that must stay in core (core secret key, OIDC
client secret, backup config, unused providers and credentials, vision
providers, legacy global OCR keys, DB and vault paths) never appears in
the file; the values the share translate path needs do, and the file
loads back into a config whose ladder picks the same providers.
"""

from __future__ import annotations

import os
import sqlite3
import sys
import time

import pytest
import yaml

from asclepius.config.models import (
    AppConfig,
    CredentialEntry,
    LlmProviderEntry,
    OcrProviderEntry,
    VisionLlmProviderEntry,
)
from asclepius.share import share_settings as ss

CANARIES = {
    "core_secret": "CANARY-CORE-SECRET-KEY-1a2b3c4d5e6f7a8b9c0d1e2f",
    "oidc_secret": "CANARY-OIDC-CLIENT-SECRET-3c4d",
    "oidc_client": "CANARY-OIDC-CLIENT-ID-5e6f",
    "backup_dir": "/CANARY-BACKUP-DIR-7a8b",
    "unused_cred_key": "CANARY-UNUSED-CRED-KEY-9c0d",
    "unused_inline_key": "CANARY-UNUSED-INLINE-KEY-1e2f",
    "disabled_cred_key": "CANARY-DISABLED-CRED-KEY-3a4b",
    "unused_ocr_key": "CANARY-UNUSED-OCR-GV-KEY-5c6d",
    "vision_key": "CANARY-VISION-PROVIDER-KEY-7e8f",
    "global_gv_key": "CANARY-GLOBAL-GOOGLE-VISION-9a0b",
    "global_remote_key": "CANARY-GLOBAL-REMOTE-OCR-1c2d",
    "db_path": "/CANARY-DB-PATH-3e4f/asclepius.sqlite",
    "vault": "/CANARY-VAULT-ROOT-5a6b",
}

USED_LLM_KEY = "expected-llm-key-used-by-first-provider"
USED_OCR_KEY = "expected-ocr-key-used-by-share-default"
SMTP_PASSWORD = "expected-smtp-password"


def _config() -> AppConfig:
    c = CANARIES
    cfg = AppConfig()
    cfg.auth.secret_key = c["core_secret"]
    cfg.oidc.enabled = True
    cfg.oidc.client_secret = c["oidc_secret"]
    cfg.oidc.client_id = c["oidc_client"]
    cfg.backup.enabled = True
    cfg.backup.directory = c["backup_dir"]
    cfg.database.path = c["db_path"]
    cfg.vault.root_path = c["vault"]
    cfg.vault.inbox_path = c["vault"] + "/inbox"
    cfg.smtp.enabled = True
    cfg.smtp.host = "smtp.example.org"
    cfg.smtp.password = SMTP_PASSWORD
    cfg.ocr.google_vision_key = c["global_gv_key"]
    cfg.ocr.remote_api_key = c["global_remote_key"]
    cfg.ocr.language = "ita"
    cfg.llm.translation_allowed_languages = ["English", "Italian"]
    cfg.credentials = [
        CredentialEntry(id="cred-llm", name="main", type="claude", api_key=USED_LLM_KEY),
        CredentialEntry(id="cred-ocr", name="ocr", type="claude", api_key=USED_OCR_KEY),
        CredentialEntry(id="cred-unused", name="u", type="openai", api_key=c["unused_cred_key"]),
        CredentialEntry(
            id="cred-disabled", name="d", type="openai", api_key=c["disabled_cred_key"]
        ),
        CredentialEntry(id="cred-vision", name="v", type="claude", api_key=c["vision_key"]),
    ]
    cfg.llm.providers = [
        LlmProviderEntry(
            id="llm-first", type="claude", priority=1, credential_id="cred-llm", model="m1"
        ),
        LlmProviderEntry(
            id="llm-unused",
            type="openai",
            priority=5,
            credential_id="cred-unused",
            api_key=c["unused_inline_key"],
        ),
        LlmProviderEntry(
            id="llm-disabled",
            type="openai",
            enabled=False,
            priority=2,
            credential_id="cred-disabled",
        ),
    ]
    cfg.ocr.providers = [
        OcrProviderEntry(id="tess", type="tesseract", priority=1),
        OcrProviderEntry(
            id="ocr-share", type="llm_vision", priority=3, credential_id="cred-ocr"
        ),
        OcrProviderEntry(
            id="ocr-unused",
            type="google_vision",
            priority=4,
            google_vision_key=c["unused_ocr_key"],
        ),
    ]
    cfg.vision.providers = [
        VisionLlmProviderEntry(id="vis", type="claude", credential_id="cred-vision")
    ]
    # As core holds it after its own credential migration.
    cfg.llm.general.credential_id = "cred-llm"
    cfg.llm.general.type = "claude"
    return cfg


SHARE_DEFAULTS = frozenset({("ocr-share", "llm-disabled"), (None, None)})


def _loaded(path, monkeypatch) -> AppConfig:
    from asclepius.config.resolver import load_config

    for env in (
        "ASCLEPIUS_SECRET_KEY",
        "ASCLEPIUS_SMTP_PASSWORD",
        "ASCLEPIUS_ANTHROPIC_API_KEY",
        "ASCLEPIUS_GOOGLE_VISION_KEY",
        "ASCLEPIUS_DB_PATH",
        "ASCLEPIUS_VAULT_PATH",
    ):
        monkeypatch.delenv(env, raising=False)
    monkeypatch.setenv("ASCLEPIUS_CONFIG_PATH", str(path))
    return load_config()


# ── Content ──────────────────────────────────────────────────────────


def test_canaries_never_reach_share_settings():
    content = ss.render_share_settings(_config(), SHARE_DEFAULTS).decode("utf-8")
    for name, canary in CANARIES.items():
        assert canary not in content, name
    for forbidden in ("secret_key", "oidc", "backup", "database", "vault", "vision:"):
        assert forbidden not in content, forbidden


def test_share_settings_holds_what_the_share_side_needs():
    data = yaml.safe_load(ss.render_share_settings(_config(), SHARE_DEFAULTS))
    assert set(data) == {"server", "auth", "share", "smtp", "llm", "ocr", "credentials"}
    assert set(data["auth"]) == {"cookie_secure"}
    assert data["smtp"]["password"] == SMTP_PASSWORD
    assert data["ocr"]["language"] == "ita"
    assert data["llm"]["translation_allowed_languages"] == ["English", "Italian"]
    assert "remote_api_key" not in data["ocr"]
    assert "google_vision_key" not in data["ocr"]
    assert [p["id"] for p in data["ocr"]["providers"]] == ["tess", "ocr-share"]
    assert [p["id"] for p in data["llm"]["providers"]] == ["llm-first"]
    assert sorted(c["id"] for c in data["credentials"]) == ["cred-llm", "cred-ocr"]
    assert {c["api_key"] for c in data["credentials"]} == {USED_LLM_KEY, USED_OCR_KEY}


def test_system_translation_defaults_are_included():
    cfg = _config()
    cfg.llm.translation_provider_id = "llm-unused"
    cfg.ocr.translation_provider_id = "ocr-unused"
    ocr, llm = ss.select_providers(cfg, frozenset())
    assert [p.id for p in ocr] == ["tess", "ocr-unused"]
    assert [p.id for p in llm] == ["llm-first", "llm-unused"]


def test_no_active_share_keeps_only_first_enabled():
    ocr, llm = ss.select_providers(_config(), frozenset())
    assert [p.id for p in ocr] == ["tess"]
    assert [p.id for p in llm] == ["llm-first"]


def test_vision_ocr_without_key_brings_a_keyed_llm_of_its_type():
    """``pipeline/ocr.py`` borrows the API key of an LLM entry of the same
    type when the vision OCR entry has none."""
    cfg = _config()
    cfg.ocr.providers.append(
        OcrProviderEntry(id="ocr-openai", type="llm_vision", priority=6, llm_provider="openai")
    )
    ocr, llm = ss.select_providers(cfg, frozenset({("ocr-openai", None)}))
    assert "ocr-openai" in [p.id for p in ocr]
    # llm-disabled is the first openai entry but holds no inline key, and is
    # disabled; llm-unused is enabled and holds one.
    assert [p.id for p in llm] == ["llm-first", "llm-unused"]


def test_round_trip_loads_without_writing_and_resolves_the_same(tmp_path, monkeypatch):
    from asclepius.config import first_enabled_provider
    from asclepius.config.models import DEFAULT_SECRET_PLACEHOLDER

    content = ss.render_share_settings(_config(), SHARE_DEFAULTS)
    assert ss.write_share_settings(content, tmp_path) is True
    path = ss.share_settings_path(tmp_path)
    before = (path.read_bytes(), path.stat().st_mtime_ns)

    loaded = _loaded(path, monkeypatch)
    assert (path.read_bytes(), path.stat().st_mtime_ns) == before  # no migration persist
    assert loaded.auth.secret_key == DEFAULT_SECRET_PLACEHOLDER
    assert loaded.oidc.client_secret == ""
    assert loaded.backup.enabled is False
    assert loaded.smtp.password == SMTP_PASSWORD
    assert first_enabled_provider(loaded.ocr.providers, "ocr-share").id == "ocr-share"
    assert first_enabled_provider(loaded.ocr.providers).id == "tess"
    assert first_enabled_provider(loaded.llm.providers, "llm-disabled").id == "llm-first"

    from asclepius.config import resolve_credential

    entry = next(p for p in loaded.ocr.providers if p.id == "ocr-share")
    assert resolve_credential(loaded, entry.credential_id).api_key == USED_OCR_KEY


def test_share_mode_never_writes_its_settings_file(tmp_path, monkeypatch):
    """A migration that would persist (here the general-LLM bootstrap)
    applies in memory only in share mode: the file is core's, on a
    read-only mount."""
    cfg = _config()
    cfg.llm.general.credential_id = ""
    content = ss.render_share_settings(cfg, SHARE_DEFAULTS)
    ss.write_share_settings(content, tmp_path)
    path = ss.share_settings_path(tmp_path)
    before = (path.read_bytes(), path.stat().st_mtime_ns)

    monkeypatch.setenv("ASCLEPIUS_MODE", "share")
    loaded = _loaded(path, monkeypatch)
    assert loaded.llm.general.credential_id  # migrated in memory
    assert (path.read_bytes(), path.stat().st_mtime_ns) == before


# ── Writing ──────────────────────────────────────────────────────────


def test_write_is_atomic_and_skips_identical_bytes(tmp_path):
    content = ss.render_share_settings(_config(), SHARE_DEFAULTS)
    assert ss.write_share_settings(content, tmp_path) is True
    path = ss.share_settings_path(tmp_path)
    assert path.read_bytes() == content
    assert ss.write_share_settings(content, tmp_path) is False
    assert sorted(p.name for p in tmp_path.iterdir()) == [ss.SHARE_SETTINGS_NAME]

    other = content + b"# changed\n"
    assert ss.write_share_settings(other, tmp_path) is True
    assert path.read_bytes() == other
    assert sorted(p.name for p in tmp_path.iterdir()) == [ss.SHARE_SETTINGS_NAME]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes")
def test_written_file_is_not_world_readable(tmp_path):
    ss.write_share_settings(b"x: 1\n", tmp_path)
    mode = os.stat(ss.share_settings_path(tmp_path)).st_mode & 0o777
    assert mode & 0o007 == 0
    assert mode & 0o137 == 0  # 0640 or tighter


def test_stale_tmp_file_does_not_block_a_write(tmp_path):
    (tmp_path / ".share-settings.yaml.tmp").write_bytes(b"leftover")
    assert ss.write_share_settings(b"x: 1\n", tmp_path) is True
    assert not (tmp_path / ".share-settings.yaml.tmp").exists()


# ── Reconcile ────────────────────────────────────────────────────────


def _iso(days: int) -> str:
    from datetime import datetime, timedelta

    return (datetime.utcnow() + timedelta(days=days)).isoformat(timespec="seconds")


def _add_share(db_path, *, ocr=None, llm=None, days=7, revoked=False) -> None:
    import secrets

    conn = sqlite3.connect(db_path)
    try:
        user = conn.execute("SELECT id FROM users LIMIT 1").fetchone()
        if user is None:
            user_id = conn.execute(
                "INSERT INTO users (username, password_hash, role) VALUES ('a', 'x', 'admin')"
            ).lastrowid
            patient_id = conn.execute(
                "INSERT INTO patients (slug, display_name) VALUES ('p', 'P')"
            ).lastrowid
        else:
            user_id = user[0]
            patient_id = conn.execute("SELECT id FROM patients LIMIT 1").fetchone()[0]
        conn.execute(
            """INSERT INTO document_shares
                  (token_hash, patient_id, created_by_user_id, recipient_label,
                   recipient_contact, otp_delivery, expires_at, revoked_at,
                   default_ocr_provider_id, default_llm_provider_id)
               VALUES (?, ?, ?, 'r', 'c', 'manual', ?, ?, ?, ?)""",
            (
                secrets.token_hex(32),
                patient_id,
                user_id,
                _iso(days),
                _iso(0) if revoked else None,
                ocr,
                llm,
            ),
        )
        conn.commit()
    finally:
        conn.close()


@pytest.fixture
async def core_db(db_path, monkeypatch):
    from asclepius.config import get_config
    from asclepius.db.init import initialize_database

    await initialize_database(db_path)
    cfg = _config()
    monkeypatch.setattr("asclepius.share.share_settings.get_config", lambda: cfg)
    ss._forget_inputs()
    yield db_path, cfg
    ss._forget_inputs()
    get_config.cache_clear()


async def test_active_share_defaults_filter(core_db):
    db_path, _cfg = core_db
    _add_share(db_path, ocr="ocr-share", llm="llm-unused")
    _add_share(db_path, ocr="ocr-unused", revoked=True)
    _add_share(db_path, llm="llm-disabled", days=-1)
    assert await ss.active_share_defaults(db_path) == frozenset({("ocr-share", "llm-unused")})


async def test_reconcile_rebuilds_on_provider_set_and_settings_change(
    core_db, tmp_path, monkeypatch
):
    db_path, cfg = core_db
    out = tmp_path / "share-export"
    path = ss.share_settings_path(out)
    mtime = {"v": 1.0}
    monkeypatch.setattr(ss, "_settings_mtime", lambda: mtime["v"])

    assert await ss.reconcile_share_settings(db_path, out_dir=out) is True
    assert [p["id"] for p in yaml.safe_load(path.read_bytes())["llm"]["providers"]] == [
        "llm-first"
    ]
    # Nothing changed: no render, no write.
    stamp = path.stat().st_mtime_ns
    assert await ss.reconcile_share_settings(db_path, out_dir=out) is False
    assert path.stat().st_mtime_ns == stamp

    # A revoked share does not change the provider set.
    _add_share(db_path, llm="llm-unused", revoked=True)
    assert await ss.reconcile_share_settings(db_path, out_dir=out) is False

    # An active share naming another provider does.
    _add_share(db_path, llm="llm-unused")
    assert await ss.reconcile_share_settings(db_path, out_dir=out) is True
    assert [p["id"] for p in yaml.safe_load(path.read_bytes())["llm"]["providers"]] == [
        "llm-first",
        "llm-unused",
    ]

    # settings.yaml changed on disk (SMTP edited in the UI).
    cfg.smtp.host = "smtp2.example.org"
    mtime["v"] = 2.0
    assert await ss.reconcile_share_settings(db_path, out_dir=out) is True
    assert yaml.safe_load(path.read_bytes())["smtp"]["host"] == "smtp2.example.org"

    # A deleted file is written again even with unchanged inputs.
    path.unlink()
    assert await ss.reconcile_share_settings(db_path, out_dir=out) is True
    assert path.is_file()


async def test_reconcile_never_raises(core_db, tmp_path, monkeypatch, caplog):
    db_path, _cfg = core_db

    def boom(*_a, **_k):
        raise OSError(13, "denied /secret/path")

    monkeypatch.setattr(ss, "write_share_settings", boom)
    assert await ss.reconcile_share_settings(db_path, out_dir=tmp_path) is False
    assert "(errno 13)" in caplog.text
    assert "/secret/path" not in caplog.text


def test_core_lifespan_writes_share_settings(share_app, monkeypatch):
    from fastapi.testclient import TestClient

    from asclepius.share import export as share_export
    from asclepius.share.paths import export_dir

    monkeypatch.delenv("ASCLEPIUS_MODE", raising=False)
    monkeypatch.setattr(share_export, "RECONCILE_INTERVAL_SECONDS", 0.05)
    ss._forget_inputs()
    app, _vault, _db_path = share_app
    try:
        with TestClient(app):
            path = ss.share_settings_path()
            assert path.parent == export_dir()
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline and not path.is_file():
                time.sleep(0.05)
            assert path.is_file()
            text = path.read_text(encoding="utf-8")
            assert "secret_key" not in text
            assert "x" * 64 not in text
    finally:
        ss._forget_inputs()
