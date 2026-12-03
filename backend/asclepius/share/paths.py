"""Locations of the share export and the share state store.

The export directory is written by core only and read by the share
container (read-only mount). The state directory is written by both. Both
come from the environment; when unset they default to siblings of the
directory holding the core database, which in the container is
``/data/share-export`` and ``/data/share-state``.
"""

from __future__ import annotations

import os
from pathlib import Path

from asclepius.config import get_config

EXPORT_DIR_ENV = "ASCLEPIUS_SHARE_EXPORT_DIR"
STATE_DIR_ENV = "ASCLEPIUS_SHARE_STATE_DIR"


def _from_env_or_default(env: str, default_name: str) -> Path:
    raw = os.environ.get(env, "").strip()
    if raw:
        return Path(raw).resolve()
    return Path(get_config().database.path).resolve().parent.parent / default_name


def export_dir() -> Path:
    """Directory holding ``export.sqlite`` and ``files/``."""
    return _from_env_or_default(EXPORT_DIR_ENV, "share-export")


def state_dir() -> Path:
    """Directory holding ``state.sqlite`` and ``thumbnails/``."""
    return _from_env_or_default(STATE_DIR_ENV, "share-state")


def export_db_path() -> Path:
    return export_dir() / "export.sqlite"


def export_files_dir() -> Path:
    return export_dir() / "files"


def state_db_path() -> Path:
    return state_dir() / "state.sqlite"


def state_thumbnails_dir() -> Path:
    return state_dir() / "thumbnails"
