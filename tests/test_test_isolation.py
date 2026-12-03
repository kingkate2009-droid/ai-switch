"""Verify the isolation boundary itself, before relying on offline regression."""
import os
from pathlib import Path
import socket
import subprocess
import sys

import pytest
from isolation import HOME


def test_import_paths_use_throwaway_home():
    from core import data, audit, health_checker
    assert Path.home() == Path(HOME)
    assert data.SQLITE_PATH.is_relative_to(Path(HOME))
    assert audit.AUDIT_PATH.is_relative_to(Path(HOME))
    assert os.environ["AI_SWITCH_NO_SCHEDULER"] == "1"


def test_external_dns_and_socket_are_blocked():
    with pytest.raises(RuntimeError, match="prohibit external"):
        socket.getaddrinfo("example.com", 443)
    with socket.socket() as sock:
        with pytest.raises(RuntimeError, match="prohibit external"):
            sock.connect(("192.0.2.1", 443))


def test_python_children_inherit_network_guard():
    result = subprocess.run([sys.executable, "-c", "import socket; socket.getaddrinfo('example.com', 443)"],
                            text=True, capture_output=True, timeout=5)
    assert result.returncode != 0
    assert "Tests prohibit external network access" in result.stderr
