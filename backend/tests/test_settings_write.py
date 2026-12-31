"""Saving settings.yaml while other threads read it."""

import os
import stat
import sys
import threading

import pytest
import yaml

from asclepius.config import resolver
from asclepius.config.resolver import write_settings_yaml


@pytest.mark.skipif(sys.platform == "win32", reason="Windows refuses to rename over an open file")
def test_a_reader_never_sees_a_partial_file(tmp_path):
    path = tmp_path / "settings.yaml"
    data = {"llm": {"providers": [{"id": f"p{i}", "name": "x" * 200} for i in range(100)]}}
    write_settings_yaml(path, data)
    bad, done = [], threading.Event()

    def read():
        while not done.is_set():
            text = path.read_text()
            if not text.endswith("\n") or len(text) != size:
                bad.append(len(text))

    size = len(path.read_text())
    reader = threading.Thread(target=read)
    reader.start()
    try:
        for _ in range(100):
            write_settings_yaml(path, data)
    finally:
        done.set()
        reader.join()
    assert bad == []
    assert [p.name for p in tmp_path.iterdir()] == ["settings.yaml"]


def test_a_failed_save_keeps_the_old_file(tmp_path, monkeypatch):
    path = tmp_path / "settings.yaml"
    write_settings_yaml(path, {"a": 1})

    def full_disk(_fd):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(resolver.os, "fsync", full_disk)
    with pytest.raises(OSError):
        write_settings_yaml(path, {"a": 2})
    assert yaml.safe_load(path.read_text()) == {"a": 1}
    assert [p.name for p in tmp_path.iterdir()] == ["settings.yaml"]


def test_a_file_that_cannot_be_renamed_over_is_written_in_place(tmp_path, monkeypatch):
    path = tmp_path / "settings.yaml"
    write_settings_yaml(path, {"a": 1})

    def busy(_src, _dst):
        raise OSError(16, "Device or resource busy")

    monkeypatch.setattr(resolver.os, "replace", busy)
    write_settings_yaml(path, {"a": 2})
    assert yaml.safe_load(path.read_text()) == {"a": 2}
    assert [p.name for p in tmp_path.iterdir()] == ["settings.yaml"]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes and symlinks")
def test_mode_and_symlink_are_kept(tmp_path):
    real = tmp_path / "real.yaml"
    real.write_text("{}\n")
    os.chmod(real, 0o600)
    link = tmp_path / "settings.yaml"
    link.symlink_to(real)
    write_settings_yaml(link, {"a": 1})
    assert link.is_symlink()
    assert yaml.safe_load(real.read_text()) == {"a": 1}
    assert stat.S_IMODE(real.stat().st_mode) == 0o600
