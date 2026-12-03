"""Oh My Pi user models.yml (https://github.com/can1357/oh-my-pi)."""

import os
import hashlib
import tempfile
from pathlib import Path

from ruamel.yaml import YAML

from backends._coding_models import CodingModelsSync
from backends.base import BackendAdapter, provider_label

_PREFIX = 'ai-switch-'
_API = {'openai_chat': 'openai-completions', 'openai_responses': 'openai-responses',
        'anthropic_messages': 'anthropic-messages'}


class OhMyPiAdapter(CodingModelsSync, BackendAdapter):
    name = 'oh-my-pi'
    display_name = 'Oh My Pi'
    cli_command = 'omp'

    @property
    def _catalog_path(self) -> Path:
        if os.environ.get('PI_CODING_AGENT_DIR'):
            root = Path(os.environ['PI_CODING_AGENT_DIR']).expanduser()
        else:
            root = Path.home() / '.omp' / 'agent'
        yml, yaml_path = root / 'models.yml', root / 'models.yaml'
        return yml if yml.exists() or not yaml_path.exists() else yaml_path

    def _catalog_entries(self, vendor, key, pair_id):
        specs = list(self._model_specs(vendor, key))
        # OMP interprets a leading ! as a shell command. There is no documented
        # literal escape, so fail closed rather than create executable config.
        if any(secret.startswith('!') or os.environ.get(secret)
               for _, _, _, _, secret in specs):
            return {}
        if not specs:
            return {}
        result = {}
        for endpoint in ('openai_chat', 'openai_responses', 'anthropic_messages'):
            bases = sorted({spec[3] for spec in specs if spec[2] == endpoint})
            for base in bases:
                group = [spec for spec in specs if spec[2] == endpoint and spec[3] == base]
                suffix = hashlib.sha256(f'{endpoint}\0{base}'.encode()).hexdigest()[:8]
                result[f'{_PREFIX}{pair_id}-{suffix}'] = {
                    'name': provider_label(vendor, key), 'baseUrl': base,
                    'apiKey': group[0][4], 'authHeader': True,
                    'api': _API[endpoint],
                    'models': [{'id': model, 'name': alias, 'input': ['text']}
                               for model, alias, _wire, _base, _secret in group],
                }
        return result

    def _merge_catalog(self, doc, desired, pair_id):
        current = doc.get('providers', {})
        if not isinstance(current, dict):
            raise ValueError('Invalid providers mapping')
        prefix = f'{_PREFIX}{pair_id}' if pair_id else _PREFIX
        updated = {name: desired.get(name, item) for name, item in current.items()
                   if not (isinstance(name, str) and name.startswith(prefix)) or name in desired}
        updated.update(desired)
        if dict(current) == dict(updated):
            return False
        doc['providers'] = updated
        return True

    def _edit_catalog(self, desired, pair_id=None):
        path = self._catalog_path
        with self._catalog_lock:
            if path.is_symlink():
                raise ValueError('Refusing to replace a symlinked model catalog')
            try:
                original = path.read_bytes()
            except FileNotFoundError:
                original = None
            yaml = YAML(typ='rt')
            yaml.allow_duplicate_keys = False
            try:
                doc = yaml.load(original.decode('utf-8')) if original is not None else {}
                if doc is None:
                    doc = {}
                if not isinstance(doc, dict):
                    raise ValueError('Invalid root')
                changed = self._merge_catalog(doc, desired, pair_id)
            except Exception as exc:
                if isinstance(exc, ValueError) and str(exc).startswith('Invalid'):
                    raise
                raise ValueError('Invalid model catalog YAML; left unchanged') from None
            if not changed:
                return
            path.parent.mkdir(parents=True, exist_ok=True)
            fd, temp_path = tempfile.mkstemp(prefix=f'.{path.name}.', dir=path.parent)
            try:
                with os.fdopen(fd, 'w', encoding='utf-8') as handle:
                    yaml.dump(doc, handle)
                    handle.flush()
                    os.fsync(handle.fileno())
                try:
                    current_bytes = path.read_bytes()
                except FileNotFoundError:
                    current_bytes = None
                if path.is_symlink() or current_bytes != original:
                    raise ValueError('Model catalog changed during sync; retry the push')
                os.replace(temp_path, path)
            finally:
                if os.path.exists(temp_path):
                    os.unlink(temp_path)

    @property
    def config_files(self) -> list[dict]:
        path = self._catalog_path
        return [{'path': str(path), 'label': path.name, 'type': 'yaml'}]
