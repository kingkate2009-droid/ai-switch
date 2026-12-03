"""Copy only explicitly approved public documentation into a package."""
from pathlib import Path
import shutil
import sys

ROOT = Path(__file__).resolve().parents[1]


def main():
    destination = Path(sys.argv[1]).resolve()
    for line in (ROOT / 'packaging/public-docs.txt').read_text(encoding='utf-8').splitlines():
        if not line or line.startswith('#'):
            continue
        relative = Path(line)
        if relative.is_absolute() or '..' in relative.parts:
            raise ValueError('Unsafe public documentation path')
        source = (ROOT / relative).resolve(strict=True)
        if not source.is_relative_to(ROOT):
            raise ValueError('Documentation path leaves repository')
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)


if __name__ == '__main__':
    main()
