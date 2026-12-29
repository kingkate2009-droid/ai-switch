"""Run HTTP/Chrome acceptance in its own process and isolated persistence."""
import subprocess
import sys
from pathlib import Path

import pytest


def test_chrome_selects_unprobed_media_and_generates_once():
    pytest.importorskip('playwright.sync_api')
    script = Path(__file__).with_name('check_chat_media_browser.py')
    result = subprocess.run([sys.executable, str(script)], capture_output=True, text=True, timeout=90)
    assert result.returncode == 0, result.stdout + result.stderr
    if 'SKIP:' in result.stdout:
        pytest.skip(result.stdout.strip())
    assert 'PASS: media picker' in result.stdout
