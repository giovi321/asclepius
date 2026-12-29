"""The pipeline worker uses the settings saved before each job (#172).

The worker thread lives as long as the process, while ``get_config`` builds
a new config object whenever ``settings.yaml`` changes on disk. A worker
that keeps the object it was started with ignores later saves.
"""

import os

import pytest
import yaml

import asclepius.pipeline.ai_edit as ai_edit
import asclepius.pipeline.processor as processor
import asclepius.pipeline.region_translator as region_translator
import asclepius.pipeline.translator as translator
import asclepius.pipeline.watcher as watcher
from asclepius.config import get_config, resolver


class _Stop(BaseException):
    """Escapes the worker's ``while True`` loop once the jobs are done."""


class _JobQueue:
    """Hands out ``jobs`` in order, running ``before[i]`` ahead of job i."""

    def __init__(self, jobs, before):
        self.jobs = list(jobs)
        self.before = list(before)

    def get(self, timeout=None):
        if not self.jobs:
            raise _Stop()
        self.before.pop(0)()
        kind, payload = self.jobs.pop(0)
        return (0, 0, kind, payload)

    def task_done(self):
        pass


def _no_database():
    raise RuntimeError("no database in this test")


@pytest.fixture
def save_provider(tmp_path, monkeypatch):
    """Write one enabled LLM provider to settings.yaml, as a save does."""
    path = tmp_path / "settings.yaml"
    path.write_text("{}\n")
    os.utime(path, (1000, 1000))
    monkeypatch.setenv("ASCLEPIUS_CONFIG_PATH", str(path))
    monkeypatch.setattr(resolver, "_RELOAD_CHECK_INTERVAL_S", 0.0)
    # Worker threads left running by earlier tests open the database in their
    # idle sweep, which calls get_config(). One that did so in the middle of a
    # save below would cache a half-written file. Keep them out.
    monkeypatch.setattr(watcher, "open_db", _no_database)
    get_config.cache_clear()
    saves = 0

    def save(provider_id: str) -> None:
        nonlocal saves
        saves += 1
        provider = {"id": provider_id, "type": "ollama", "name": provider_id, "enabled": True}
        path.write_text(yaml.dump({"llm": {"providers": [provider]}}))
        # Distinct mtimes, whatever the resolution of the file system.
        os.utime(path, (1000 + saves, 1000 + saves))

    yield save
    get_config.cache_clear()


JOBS = [
    ("upload", {"file_path": "inbox/a.pdf", "file_size": 0}, processor, "process_file"),
    ("reprocess", {"doc_id": 1}, processor, "reprocess_document"),
    ("translate", {"doc_id": 1}, translator, "translate_document"),
    (
        "translate_region",
        {"doc_id": 1, "region_row_id": 1, "page": 1, "bbox": [0, 0, 1, 1]},
        region_translator,
        "translate_region",
    ),
    (
        "ai_edit",
        {"doc_id": 1, "requested_pages": [1], "page_count": 1},
        ai_edit,
        "ai_edit_document",
    ),
]


@pytest.mark.parametrize("kind,payload,module,func", JOBS, ids=[j[0] for j in JOBS])
def test_each_job_uses_the_settings_saved_before_it(
    kind, payload, module, func, save_provider, monkeypatch
):
    seen = []

    async def fake_job(_target, config, **_kwargs):
        seen.append([p.id for p in config.llm.providers if p.enabled])

    monkeypatch.setattr(module, func, fake_job)
    startup_config = get_config()
    queue = _JobQueue(
        [(kind, payload), (kind, payload)],
        before=[lambda: save_provider("first"), lambda: save_provider("second")],
    )

    with pytest.raises(_Stop):
        watcher._pipeline_worker(startup_config, queue, idle_inbox_sweep=False)

    assert seen == [["first"], ["second"]]


def test_a_running_job_keeps_the_settings_it_started_with(save_provider, monkeypatch):
    seen = []

    async def fake_process_file(_path, config):
        save_provider("during")
        assert [p.id for p in get_config().llm.providers if p.enabled] == ["during"]
        seen.append([p.id for p in config.llm.providers if p.enabled])

    monkeypatch.setattr(processor, "process_file", fake_process_file)
    queue = _JobQueue(
        [("upload", {"file_path": "inbox/a.pdf", "file_size": 0})],
        before=[lambda: save_provider("before")],
    )

    with pytest.raises(_Stop):
        watcher._pipeline_worker(get_config(), queue, idle_inbox_sweep=False)

    assert seen == [["before"]]
