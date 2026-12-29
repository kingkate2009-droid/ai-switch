"""Chrome UI verification uses isolated persistence and loopback upstreams."""
import subprocess
import sys
from pathlib import Path

import pytest


def test_supplier_tabs_and_login_account_ui():
    pytest.importorskip('playwright.sync_api')
    result = subprocess.run([sys.executable, str(Path(__file__).with_name('check_checkin_accounts_browser.py'))],
                            capture_output=True, text=True, timeout=90)
    assert result.returncode == 0, result.stdout + result.stderr
    assert 'PASS: supplier tabs and account UI' in result.stdout
