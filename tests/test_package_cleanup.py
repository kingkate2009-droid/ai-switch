"""Local process-cleanup contracts; Windows execution is verified by release CI."""
from types import SimpleNamespace
from unittest.mock import Mock
from pathlib import Path
import subprocess

from scripts import check_package


def test_windows_cleanup_stops_tree_before_wait(monkeypatch, tmp_path):
    process = Mock(pid=1234)
    process.poll.return_value = None
    run = Mock()
    monkeypatch.setattr(check_package, "os", SimpleNamespace(
        name="nt", environ={"SystemRoot": str(tmp_path)}))
    monkeypatch.setattr(check_package.subprocess, "run", run)
    check_package.stop_server(process)
    command = run.call_args.args[0]
    assert command == [str(tmp_path / "System32" / "taskkill.exe"),
                       "/PID", "1234", "/T", "/F"]
    assert run.call_args.kwargs["check"] is True
    process.terminate.assert_not_called()
    process.wait.assert_called_once_with(timeout=15)


def test_unix_cleanup_escalates_on_timeout(monkeypatch):
    process = Mock()
    process.poll.return_value = None
    process.wait.side_effect = [subprocess.TimeoutExpired("server", 15), 0]
    monkeypatch.setattr(check_package, "os", SimpleNamespace(name="posix"))
    check_package.stop_server(process)
    process.terminate.assert_called_once()
    process.kill.assert_called_once()
    assert process.wait.call_count == 2


def test_cleanup_accepts_already_exited_process():
    process = Mock()
    process.poll.return_value = 0
    check_package.stop_server(process)
    process.terminate.assert_not_called()
    process.wait.assert_not_called()


def test_log_cleanup_retries_windows_handle_race(monkeypatch, tmp_path):
    path = tmp_path / "server.log"
    path.touch()
    unlink = Mock(side_effect=[PermissionError("still open"), PermissionError("still open"), None])
    monkeypatch.setattr(Path, "unlink", unlink)
    monkeypatch.setattr(check_package.time, "sleep", Mock())
    check_package.remove_server_log(path)
    assert unlink.call_count == 3
