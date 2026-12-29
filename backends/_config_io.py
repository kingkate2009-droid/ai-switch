"""Local adapter config I/O. A damaged document must never become an empty rewrite."""
from contextlib import contextmanager
import json
import logging
import os
from pathlib import Path
import tempfile


def read_config(path, *, json5_allowed=False, strict=False):
    try:
        raw = Path(path).read_text(encoding='utf-8-sig')
        try:
            doc = json.loads(raw)
        except ValueError:
            if not json5_allowed:
                raise
            import json5
            doc = json5.loads(raw)
        if not isinstance(doc, dict):
            raise ValueError('Expected an object')
        return doc
    except FileNotFoundError:
        return {}
    except (ImportError, ValueError, RecursionError, OSError):
        if strict:
            raise ValueError('Cannot overwrite an unreadable backend config') from None
        logging.getLogger(__name__).warning('Cannot parse %s; preserving original', Path(path).name)
        return {}


@contextmanager
def atomic_writer(path, *, validate=False, json5_allowed=False):
    # Follow an existing config symlink rather than replacing the link.
    path = Path(path).resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    if validate:
        read_config(path, json5_allowed=json5_allowed, strict=True)
    tmp = tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', newline='\n', dir=path.parent,
                                      prefix='.' + path.name + '.', delete=False)
    try:
        with tmp:
            yield tmp
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp.name, path)
    finally:
        Path(tmp.name).unlink(missing_ok=True)
