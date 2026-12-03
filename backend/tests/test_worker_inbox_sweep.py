"""The idle inbox sweep runs in the core pipeline worker only.

The share container starts its translate worker through
``start_translate_worker``. That worker must never walk or delete files in
the inbox: the share container is the internet-facing surface and has no
business in the inbox.
"""

import asyncio
from contextlib import asynccontextmanager
from queue import Empty

import pytest

import asclepius.pipeline.inbox_sweep as inbox_sweep
import asclepius.pipeline.watcher as watcher
from asclepius.config import AppConfig


class _Stop(BaseException):
    """Escapes the worker's ``while True`` loop after a set number of ticks."""


class _IdleQueue:
    """A queue that stays empty for ``ticks`` polls, then stops the worker."""

    def __init__(self, ticks: int):
        self.ticks = ticks

    def get(self, timeout=None):
        self.ticks -= 1
        if self.ticks < 0:
            raise _Stop()
        raise Empty()


@pytest.fixture
def sweep_calls(monkeypatch):
    calls = []

    async def fake_sweep(**kwargs):
        calls.append(kwargs)

    @asynccontextmanager
    async def fake_open_db():
        yield object()

    monkeypatch.setattr(inbox_sweep, "sweep_inbox", fake_sweep)
    monkeypatch.setattr(watcher, "open_db", fake_open_db)
    return calls


def _config(tmp_path) -> AppConfig:
    config = AppConfig()
    config.vault.root_path = str(tmp_path / "vault")
    config.vault.inbox_path = str(tmp_path / "vault" / "inbox")
    return config


def test_core_worker_sweeps_inbox_when_idle(tmp_path, sweep_calls):
    with pytest.raises(_Stop):
        watcher._pipeline_worker(_config(tmp_path), _IdleQueue(ticks=31))
    # 15 idle ticks per sweep: 31 ticks give two sweeps.
    assert len(sweep_calls) == 2


def test_share_worker_never_sweeps_inbox(tmp_path, sweep_calls):
    with pytest.raises(_Stop):
        watcher._pipeline_worker(_config(tmp_path), _IdleQueue(ticks=100), idle_inbox_sweep=False)
    assert sweep_calls == []


def test_start_translate_worker_disables_sweep(tmp_path, monkeypatch):
    spawned = []

    def fake_spawn(config, queue, app_state, **kwargs):
        spawned.append(kwargs)

    monkeypatch.setattr(watcher, "_spawn_worker", fake_spawn)

    class _State:
        pipeline_worker = None

    async def run():
        task = asyncio.create_task(watcher.start_translate_worker(_config(tmp_path), _State()))
        await asyncio.sleep(0)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    asyncio.run(run())
    assert spawned == [{"idle_inbox_sweep": False}]


def test_spawn_worker_passes_flag_to_thread(tmp_path, monkeypatch):
    seen = {}

    class _Thread:
        def __init__(self, target, args, kwargs, daemon, name):
            seen.update(kwargs)

        def start(self):
            pass

    monkeypatch.setattr(watcher.threading, "Thread", _Thread)
    watcher._spawn_worker(_config(tmp_path), object(), None, idle_inbox_sweep=False)
    assert seen == {"idle_inbox_sweep": False}
    watcher._spawn_worker(_config(tmp_path), object(), None)
    assert seen == {"idle_inbox_sweep": True}
