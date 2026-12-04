"""Deployment files for the isolated share container (plan 3.1, 3.7, 4.2).

Static checks on ``docker-compose.yml``, ``docker/entrypoint.sh`` and
``.env.example``: the share container mounts only the export (read-only)
and the state directory, holds no core secret, no core DB or vault path,
sits on its own network, and keeps every hardening option.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]


def _services() -> dict:
    return yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))["services"]


def _env(service: dict) -> dict[str, str]:
    out = {}
    for item in service["environment"]:
        name, _, value = item.partition("=")
        out[name] = value
    return out


def _targets(service: dict) -> dict[str, str]:
    """Container path -> mode ("rw" or "ro") for each bind mount."""
    out = {}
    for vol in service["volumes"]:
        parts = vol.split(":")
        # host:container[:mode]; the host side may hold ${VAR:-default}.
        if parts[-1] in ("ro", "rw"):
            out[parts[-2]] = parts[-1]
        else:
            out[parts[-1]] = "rw"
    return out


def test_share_mounts_only_export_ro_and_state():
    share = _services()["asclepius-share"]
    assert _targets(share) == {"/data/share-export": "ro", "/data/share-state": "rw"}
    for vol in share["volumes"]:
        assert "ASCLEPIUS_SHARE_EXPORT_PATH" in vol or "ASCLEPIUS_SHARE_STATE_PATH" in vol
        assert "VAULT" not in vol and "DATA_PATH" not in vol
        # Directories, never a single file.
        assert not vol.split(":")[0].endswith((".sqlite", ".yaml", ".yml"))


def test_share_env_has_no_core_secret_or_paths():
    env = _env(_services()["asclepius-share"])
    for gone in ("ASCLEPIUS_SECRET_KEY", "ASCLEPIUS_DB_PATH", "ASCLEPIUS_VAULT_PATH"):
        assert gone not in env, gone
    assert not any("${SECRET_KEY" in v for v in env.values())
    assert env["ASCLEPIUS_SHARE_SECRET_KEY"].startswith("${SHARE_SECRET_KEY:?")
    assert env["ASCLEPIUS_SHARE_EXPORT_DIR"] == "/data/share-export"
    assert env["ASCLEPIUS_SHARE_STATE_DIR"] == "/data/share-state"
    assert env["ASCLEPIUS_CONFIG_PATH"] == "/data/share-export/share-settings.yaml"
    assert env["ASCLEPIUS_MODE"] == "share"
    # SHARE_* provider overrides stay.
    assert env["ASCLEPIUS_ANTHROPIC_API_KEY"].startswith("${SHARE_ANTHROPIC_API_KEY-")
    assert env["ASCLEPIUS_GOOGLE_VISION_KEY"].startswith("${SHARE_GOOGLE_VISION_KEY-")


def test_core_gets_both_dirs_and_both_keys():
    core = _services()["asclepius-core"]
    targets = _targets(core)
    assert targets["/data/share-export"] == "rw"
    assert targets["/data/share-state"] == "rw"
    env = _env(core)
    assert env["ASCLEPIUS_SECRET_KEY"].startswith("${SECRET_KEY:?")
    assert env["ASCLEPIUS_SHARE_SECRET_KEY"].startswith("${SHARE_SECRET_KEY:?")
    assert env["ASCLEPIUS_SHARE_EXPORT_DIR"] == "/data/share-export"
    assert env["ASCLEPIUS_SHARE_STATE_DIR"] == "/data/share-state"


def test_share_has_its_own_network_and_core_is_not_on_it():
    doc = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    services = doc["services"]
    assert services["asclepius-share"]["networks"] == ["share_net"]
    assert "share_net" in doc["networks"]
    core_nets = services["asclepius-core"].get("networks", ["default"])
    assert "share_net" not in core_nets


def test_hardening_is_kept():
    services = _services()
    share = services["asclepius-share"]
    assert share["read_only"] is True
    assert "/tmp" in share["tmpfs"]
    assert share["cap_drop"] == ["ALL"]
    assert "cap_add" not in share
    assert "no-new-privileges:true" in share["security_opt"]
    assert share["user"] == "${PUID:-1000}:${PGID:-1000}"
    core = services["asclepius-core"]
    assert core["cap_drop"] == ["ALL"]
    assert set(core["cap_add"]) == {"CHOWN", "DAC_OVERRIDE", "FOWNER", "SETUID", "SETGID"}
    assert "no-new-privileges:true" in core["security_opt"]
    for svc in (core, share):
        for port in svc["ports"]:
            assert port.startswith("${ASCLEPIUS_HOST_IP:-127.0.0.1}:"), port
        assert "ASCLEPIUS_TRUSTED_PROXY_COUNT" in _env(svc)


def test_entrypoint_creates_and_chowns_share_dirs():
    text = (ROOT / "docker" / "entrypoint.sh").read_text(encoding="utf-8")
    loop = text[text.index("for sub in") : text.index("done", text.index("for sub in"))]
    for d in ("/data/share-export", "/data/share-state"):
        assert d in loop, d
        assert text.index(d) < text.index("for sub in")  # mkdir -p first


def _dotenv() -> dict[str, str]:
    out = {}
    for line in (ROOT / ".env.example").read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, _, v = line.partition("=")
            out[k] = v
    return out


def test_env_example_documents_share_key_and_paths():
    env = _dotenv()
    assert env["ASCLEPIUS_SHARE_EXPORT_PATH"] == "./share-export"
    assert env["ASCLEPIUS_SHARE_STATE_PATH"] == "./share-state"
    assert env["SHARE_SECRET_KEY"] != env["SECRET_KEY"]


@pytest.mark.parametrize("name", ["SECRET_KEY", "SHARE_SECRET_KEY"])
def test_env_example_placeholders_are_refused(name):
    from asclepius.config.resolver import _is_placeholder_secret

    assert _is_placeholder_secret(_dotenv()[name])
