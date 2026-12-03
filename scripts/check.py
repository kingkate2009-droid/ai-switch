"""Local/CI regression entry point. Requires requirements-dev.txt and Node.js."""
from pathlib import Path
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]


def main():
    if not shutil.which("node"):
        raise SystemExit("Node.js is required for JavaScript validation")
    commands = [
        [sys.executable, "-m", "compileall", "-q", "app.py", "core", "backends", "tests"],
        [sys.executable, "-m", "pytest", "tests", "-q"],
        [sys.executable, "scripts/provider_matrix_plan.py", "--provider", "openai", "--model", "example-model"],
        [sys.executable, "tests/check_template_js.py"],
        [sys.executable, "tests/check_css_coverage.py"],
    ]
    commands.extend(["node", "--check", str(path.relative_to(ROOT))] for path in sorted((ROOT / "static").glob("*.js")))
    for command in commands:
        print("+ " + " ".join(command), flush=True)
        subprocess.run(command, cwd=ROOT, check=True)


if __name__ == "__main__":
    main()
