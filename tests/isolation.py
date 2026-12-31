"""One bootstrap for pytest and standalone scripts; imported before the app."""
import atexit
import os
from pathlib import Path
import shutil
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

HOME = tempfile.mkdtemp(prefix="aiswitch-tests-")
os.environ.update(HOME=HOME, USERPROFILE=HOME, AI_SWITCH_NO_SCHEDULER="1", AI_SWITCH_NO_TASK_SCHEDULER="1",
                  AI_SWITCH_OPEN_BROWSER="0", AI_SWITCH_NO_BROWSER="1",
                  NO_PROXY="*", no_proxy="*")
for name in ("CODEX_HOME", "DSH_HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "APPDATA", "LOCALAPPDATA"):
    os.environ[name] = str(Path(HOME) / name.lower())
for name in ('DSH_PROFILE', 'CODEWHALE_CONFIG_PATH', 'DEEPSEEK_CONFIG_PATH'):
    os.environ.pop(name, None)
for name in list(os.environ):
    if name.startswith("AI_SWITCH_") and name not in (
        "AI_SWITCH_NO_SCHEDULER", "AI_SWITCH_NO_TASK_SCHEDULER", "AI_SWITCH_OPEN_BROWSER", "AI_SWITCH_NO_BROWSER"
    ) or name.lower() in ("http_proxy", "https_proxy", "all_proxy"):
        os.environ.pop(name, None)
# Codex fixtures use ~/.codex, matching the normal default.
os.environ["CODEX_HOME"] = str(Path(HOME) / ".codex")
atexit.register(shutil.rmtree, HOME, ignore_errors=True)
os.environ["PYTHONPATH"] = os.pathsep.join((str(ROOT / "tests/child_guard"), str(ROOT / "tests"), str(ROOT)))
from network_guard import install

install()


def assert_output_file(path):
    """Require a regular output file and owner-only permissions on POSIX.

    Windows stat reports synthetic permission bits, not the file's ACL.
    """
    import stat
    mode = path.lstat().st_mode
    assert stat.S_ISREG(mode), path
    if os.name == 'posix':
        assert stat.S_IMODE(mode) == 0o600, path
