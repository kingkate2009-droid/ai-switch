"""Start a built executable against empty, isolated state; never call providers."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
from urllib.request import ProxyHandler, build_opener

ROOT = Path(__file__).resolve().parents[1]


def stop_server(process):
    """Stop the one-file bootloader AND its server before removing isolated HOME."""
    if process.poll() is not None:
        return
    if os.name == "nt":
        # PATH is intentionally empty in the child. Use the trusted system tool
        # explicitly: terminating only the bootloader leaves its child holding
        # server.log and SQLite handles on Windows.
        taskkill = Path(os.environ["SystemRoot"]) / "System32" / "taskkill.exe"
        subprocess.run([str(taskkill), "/PID", str(process.pid), "/T", "/F"],
                       check=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                       timeout=30)
    else:
        process.terminate()
    try:
        process.wait(timeout=15)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=10)


def remove_server_log(path):
    """Wait for Windows child-process handles to close before temp cleanup."""
    deadline = time.monotonic() + 15
    while True:
        try:
            path.unlink(missing_ok=True)
            return
        except PermissionError:
            if time.monotonic() >= deadline:
                raise RuntimeError("Packaged server still holds its log after shutdown")
            time.sleep(0.1)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    parser.add_argument("--package-root", type=Path)
    args = parser.parse_args()
    binary = args.binary.resolve(strict=True)
    package_root = (args.package_root or binary.parent).resolve()
    with tempfile.TemporaryDirectory(prefix="ai-switch-package-") as temporary:
        home = Path(temporary)
        env = {k: v for k, v in os.environ.items()
               if not k.startswith("AI_SWITCH_")
               and k.lower() not in ("http_proxy", "https_proxy", "all_proxy")}
        env.update(HOME=str(home), USERPROFILE=str(home), PATH="",
                   AI_SWITCH_NO_SCHEDULER="1", AI_SWITCH_NO_BROWSER="1",
                   AI_SWITCH_OPEN_BROWSER="0", AI_SWITCH_HOST="127.0.0.1")
        for key in ("CODEX_HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "APPDATA", "LOCALAPPDATA"):
            env[key] = str(home / key.lower())
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            env["AI_SWITCH_PORT"] = str(sock.getsockname()[1])
        # Source registries define the expected contents of the frozen build.
        expected = json.loads(subprocess.check_output([
            sys.executable, "-c",
            "import json; from backends import get_all, init_backends; init_backends(); "
            "from core.account_adapters import all_adapters; "
            "print(json.dumps({'backends':sorted(get_all()), 'accounts':sorted("
            "a.provider for a in all_adapters() if a.supports_switch)}))",
        ], cwd=ROOT, env=env, text=True))
        opener = build_opener(ProxyHandler({}))
        base = "http://127.0.0.1:" + env["AI_SWITCH_PORT"]

        def fetch(path):
            with opener.open(base + path, timeout=15) as response:
                assert response.status == 200, (path, response.status)
                return response.read()

        log_path = home / "server.log"
        with log_path.open("w+") as log:
            process = subprocess.Popen([str(binary)], cwd=home, env=env,
                                       stdout=log, stderr=subprocess.STDOUT)
            try:
                deadline = time.monotonic() + 90
                while True:
                    try:
                        version = json.loads(fetch("/api/version"))
                        break
                    except OSError:
                        if process.poll() is not None or time.monotonic() >= deadline:
                            raise RuntimeError("Packaged server did not start")
                        time.sleep(0.25)
                assert version["version"] == (ROOT / "VERSION").read_text().strip(), version
                assert b'keysTable' in fetch("/")
                for guide in ("docs/quickstart.md", "docs/desktop-client-imports.md",
                              "docs/release-notes-" + version["version"] + ".md",
                              "docs/screenshots/01-dashboard.png",
                              "browser-extension/README.md"):
                    assert (package_root / guide).is_file(), guide
                assert json.loads(fetch("/api/vendors"))["vendors"] == []
                backends = json.loads(fetch("/api/backends"))["backends"]
                actual_backends = sorted(row["name"] for row in backends)
                assert expected["backends"] and actual_backends == expected["backends"], (actual_backends, expected)
                accounts = json.loads(fetch("/api/accounts"))["providers"]
                assert sorted(row["provider"] for row in accounts if row["supports_switch"]) == expected["accounts"]
                for name in ("cherry-studio", "cindy"):
                    assert json.loads(fetch("/api/backends/" + name))["supports_provider_import"]
                items = json.loads(fetch("/api/prompt-center"))["items"]
                skills = [row for row in items if row.get("original")]
                assert len(skills) == 78, len(skills)
                for skill in skills:
                    raw = fetch("/static/prompt-library/packages/" + skill["package"])
                    assert hashlib.sha256(raw).hexdigest() == skill["package_sha256"]
                print("PASS packaged startup, version, shell, empty vendors, "
                      f"{len(backends)} backends, {len(expected['accounts'])} switch adapters, "
                      "desktop import routes and 78 verified Skill packages")
            except BaseException:
                log.flush()
                log.seek(0)
                print(log.read(), file=sys.stderr)
                raise
            finally:
                stop_server(process)
        remove_server_log(log_path)


if __name__ == "__main__":
    main()
