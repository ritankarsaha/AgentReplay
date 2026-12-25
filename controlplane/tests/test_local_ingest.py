"""LocalIngest must release its temp dir and subprocess on every exit path (issue #57).

The uvicorn subprocess is faked so no ingest dependencies are needed; the files are real.
"""

from __future__ import annotations

import subprocess

import httpx
import pytest

from controlplane.scripts import _local_ingest
from controlplane.scripts._local_ingest import LocalIngest


class FakeProc:
    def __init__(self, hang: bool = False) -> None:
        self.hang = hang
        self.returncode = None
        self.terminated = False
        self.killed = False

    def poll(self):
        return self.returncode

    def terminate(self) -> None:
        self.terminated = True

    def kill(self) -> None:
        self.killed = True
        self.returncode = -9

    def wait(self, timeout=None):
        if self.hang and not self.killed:
            raise subprocess.TimeoutExpired("fake", timeout)
        if self.returncode is None:
            self.returncode = 0
        return self.returncode


@pytest.fixture
def harness(monkeypatch, tmp_path):
    """Fake uvicorn with a healthy /docs endpoint; temp dirs are created under tmp_path."""
    procs = []
    monkeypatch.setattr(_local_ingest.tempfile, "tempdir", str(tmp_path))

    def popen(*args, **kwargs):
        procs.append(FakeProc())
        return procs[-1]

    monkeypatch.setattr(_local_ingest.subprocess, "Popen", popen)
    monkeypatch.setattr(_local_ingest.httpx, "get", lambda *a, **k: httpx.Response(200))
    return procs, tmp_path


def _ingest() -> LocalIngest:
    return LocalIngest("key", "proj")


def test_normal_exit_removes_dir_and_stops_process(harness, monkeypatch):
    procs, tmp_path = harness
    monkeypatch.setattr(LocalIngest, "_seed", lambda self: self._db.write_text("x"))
    with _ingest() as ingest:
        assert ingest._db.exists()
        directory = ingest._db.parent
    assert procs[0].terminated
    assert not directory.exists()
    assert list(tmp_path.iterdir()) == []


def test_seeding_failure_cleans_up(harness):
    # The empty SQLite file has no `projects` table, so the real _seed raises.
    procs, tmp_path = harness
    with pytest.raises(Exception, match="projects"):
        with _ingest():
            pass
    assert procs[0].terminated
    assert list(tmp_path.iterdir()) == []


def test_startup_timeout_cleans_up(harness, monkeypatch):
    procs, tmp_path = harness

    def refuse(*args, **kwargs):
        raise httpx.ConnectError("down")

    monkeypatch.setattr(_local_ingest.httpx, "get", refuse)
    clock = iter([0, 0, 31])
    monkeypatch.setattr(_local_ingest.time, "time", lambda: next(clock))
    monkeypatch.setattr(_local_ingest.time, "sleep", lambda seconds: None)
    with pytest.raises(RuntimeError, match="did not start"):
        _ingest().__enter__()
    assert procs[0].terminated
    assert list(tmp_path.iterdir()) == []


def test_process_that_dies_during_startup_fails_fast(harness, monkeypatch):
    procs, tmp_path = harness

    def dead_popen(*args, **kwargs):
        proc = FakeProc()
        proc.returncode = 1
        procs.append(proc)
        return proc

    monkeypatch.setattr(_local_ingest.subprocess, "Popen", dead_popen)
    with pytest.raises(RuntimeError, match="exited during startup"):
        _ingest().__enter__()
    assert list(tmp_path.iterdir()) == []


def test_unresponsive_process_is_killed(harness, monkeypatch):
    procs, tmp_path = harness
    monkeypatch.setattr(LocalIngest, "_seed", lambda self: None)
    ingest = _ingest()
    ingest.__enter__()
    procs[0].hang = True
    ingest.__exit__(None, None, None)
    assert procs[0].killed
    assert list(tmp_path.iterdir()) == []


def test_exit_is_idempotent_and_construction_leaks_nothing(harness):
    _, tmp_path = harness
    ingest = _ingest()
    assert list(tmp_path.iterdir()) == []
    ingest.__exit__(None, None, None)
    ingest.__exit__(None, None, None)
