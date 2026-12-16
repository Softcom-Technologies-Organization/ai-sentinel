import os

import pytest

from pii_detector.utils.monitor_memory import MemoryMonitor


@pytest.fixture
def monitor(tmp_path, monkeypatch):
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    return MemoryMonitor(os.getpid())


def test_Should_AppendToLocalLog_When_PathIsInsideWorkingDirectory(monitor, tmp_path):
    log = tmp_path / "work" / "memory.log"
    log.write_text("previous")
    with monitor._open_log_file("memory.log") as handle:
        handle.write("next")
    assert log.read_text().startswith("previous")
    assert log.read_text().endswith("next")


@pytest.mark.parametrize("path", ["../outside.log", "link/outside.log"])
def test_Should_RejectLog_When_PathEscapesWorkingDirectory(monitor, tmp_path, path):
    (tmp_path / "work" / "link").symlink_to(tmp_path, target_is_directory=True)
    assert monitor._open_log_file(path) is None
    assert not (tmp_path / "outside.log").exists()
