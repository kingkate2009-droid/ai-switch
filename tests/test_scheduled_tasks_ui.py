"""Run real Chrome/HTTP scheduler acceptance in isolated process/persistence."""
from pathlib import Path
import subprocess
import sys

import pytest


def test_scheduled_task_browser():
    pytest.importorskip('playwright.sync_api')
    # Includes a real 60-second schedule, multiple real 4-second UI polls,
    # image resume/restart, and the new text/report cases. Keep per-action
    # Playwright deadlines; allow finite headroom under full-suite load.
    try:
        result = subprocess.run([sys.executable, str(Path(__file__).with_name('check_scheduled_tasks_browser.py'))],
                                capture_output=True, text=True, timeout=240)
    except subprocess.TimeoutExpired as exc:
        def text(value):
            return value.decode('utf-8', 'replace') if isinstance(value, bytes) else value or ''
        pytest.fail('Scheduled browser exceeded 240s; last completed stage and HTTP log:\n'
                    + text(exc.stdout) + text(exc.stderr), pytrace=False)
    assert result.returncode == 0, result.stdout + result.stderr
    assert 'PASS: scheduled task UI' in result.stdout
