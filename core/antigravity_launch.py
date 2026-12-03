"""Explicit POSIX Antigravity launch. Invoke with python -m core.antigravity_launch."""
import json
import os
from pathlib import Path
import re
import sys
from urllib.parse import urlsplit

from core import data

MODEL_KEY = 'aiswitch-gateway'
MODEL_FIELD = ('customModelsConfig', 'customModels', MODEL_KEY)


def settings_path():
    path = data.DATA_DIR / 'antigravity-home' / '.gemini' / 'antigravity-cli' / 'settings.json'
    contents = [p for p in (path, *path.parents) if p == data.DATA_DIR or data.DATA_DIR in p.parents]
    if os.name != 'posix' or any(p.is_symlink() for p in contents):
        raise ValueError('Antigravity requires a separate POSIX profile without linked paths')
    if not path.is_file() or path.stat().st_nlink != 1:
        raise ValueError('Initialize the dedicated Antigravity settings.json first')
    if any(p.stat().st_uid != os.getuid() or p.stat().st_mode & 0o022 for p in contents):
        raise ValueError('The Antigravity profile must be user-owned and writable only by its owner')
    return path


def model_entry(origin, model):
    # Documented endpoint is a bare HTTPS authority, not a URL or API version.
    parsed = urlsplit(origin)
    if (parsed.scheme != 'https' or not re.fullmatch(r'[a-zA-Z0-9.-]+(?::[0-9]+)?', parsed.netloc)
            or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,199}', model)):
        raise ValueError('Antigravity requires an HTTPS gateway host and a single-segment model ID')
    return {'modelName': f'gemini-api://{parsed.netloc}/models/{model}', 'label': MODEL_KEY}


def check_profile(doc):
    config = doc.get('customModelsConfig') if isinstance(doc, dict) else None
    models = config.get('customModels') if isinstance(config, dict) else None
    if (not isinstance(models, dict) or set(models) - {MODEL_KEY} or doc.get('modelProvider') != 'gemini'):
        raise ValueError('Use a dedicated Gemini API-key profile with a customModels map reserved for AI Switch')


def launch():
    from core import downstream, gateway_sync
    cfg = data.get_backend_config('antigravity')
    raw = cfg.get('gateway_sync', {})
    if cfg.get('disabled') or raw.get('mode') != 'gateway':
        raise ValueError('Antigravity gateway sync is not active')
    row, = gateway_sync.plan('antigravity', raw)['groups']
    path = settings_path()
    doc = json.loads(path.read_text(encoding='utf-8'))
    check_profile(doc)
    expected = model_entry(row['base_url'], row['client_model'])
    journal = gateway_sync.load_kv_payload('gateway_tool_sync_antigravity', {})
    owned = any(e['path'] == list(MODEL_FIELD) and e.get('last') == {'exists': True, 'value': expected}
                for e in journal.get(str(path), []))
    if not owned or doc['customModelsConfig']['customModels'].get(MODEL_KEY) != expected:
        raise ValueError('Sync the selected Antigravity model before launching')
    binary = Path.home() / '.local' / 'bin' / 'agy'
    if not binary.is_file() or not os.access(binary, os.X_OK):
        raise ValueError('Install the official ~/.local/bin/agy executable first')
    owner = downstream.get_downstream_key(row['downstream_id'], include_secret=True)
    if not owner or not owner.get('api_key') or owner.get('enabled') is False:
        raise ValueError('Gateway downstream credential is unavailable')
    env = {k: os.environ[k] for k in ('TERM', 'COLORTERM', 'LANG', 'LC_ALL', 'PATH', 'TMPDIR') if k in os.environ}
    env.update(HOME=str(path.parents[2]), GEMINI_API_KEY=owner['api_key'],
               GOOGLE_GEMINI_BASE_URL=urlsplit(row['base_url']).netloc)
    os.execve(binary, [str(binary), '--model', MODEL_KEY], env)


if __name__ == '__main__':
    try:
        if len(sys.argv) != 1:
            raise ValueError('Launch without arguments')
        launch()
    except (ValueError, OSError) as exc:
        sys.exit(str(exc))
