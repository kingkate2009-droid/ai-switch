"""DeepSeek TUI / Codewhale OpenAI-compatible provider config sync."""

import os
import shutil
from pathlib import Path

import tomlkit

from backends._coding_models import CodingModelsSync, catalog_id, model_base
from backends.base import BackendAdapter
from core import data

_PREFIX = 'ai-switch-'


class DeepSeekTuiAdapter(CodingModelsSync, BackendAdapter):
    """Tracks the current upstream CLI rename to Codewhale, not DSH Harness."""
    name = 'deepseek-tui'
    display_name = 'DeepSeek TUI (Codewhale)'
    cli_command = 'codewhale'

    @property
    def _catalog_path(self) -> Path:
        configured = os.environ.get('CODEWHALE_CONFIG_PATH') or os.environ.get('DEEPSEEK_CONFIG_PATH')
        if configured:
            return Path(configured).expanduser()
        home = Path.home()
        current = home / '.codewhale' / 'config.toml'
        legacy = home / '.deepseek' / 'config.toml'
        if current.exists():
            return current
        if legacy.exists() or shutil.which('deepseek', path=os.environ.get('PATH')):
            return legacy
        return current

    def get_status(self) -> dict:
        from backends.base import INSTALL_CLI, enriched_env, make_status
        env = enriched_env()
        command = next((name for name in ('codewhale', 'deepseek')
                        if shutil.which(name, path=env.get('PATH'))), None)
        return make_status(installed=bool(command), message=f'{command} CLI detected' if command else
                           'DeepSeek TUI / Codewhale CLI not found',
                           install_kinds=[INSTALL_CLI] if command else [])

    def _catalog_entries(self, vendor, key, pair_id):
        headers = data.vendor_headers(vendor)
        specs = []
        for model in self.models_for_sync(vendor, key):
            if self.selected_model_endpoint(vendor, key, model) != 'openai_chat':
                continue
            base = model_base(vendor, 'openai_chat')
            if base:
                specs.append((model, str((key.get('model_aliases') or {}).get(model) or model), base))
        result = {}
        for base in sorted({item[2] for item in specs}):
            route = f'{_PREFIX}{pair_id}-{catalog_id(base)}'
            result[route] = {
                'kind': 'openai-compatible', 'base_url': base,
                'api_key': key['api_key'],
                'models': [item[0] for item in specs if item[2] == base],
                'http_headers': dict(headers),
            }
        return result

    def _merge_catalog(self, doc, desired, pair_id=None):
        providers = doc.get('providers')
        if providers is None:
            if desired:
                raise ValueError('DeepSeek TUI needs a provider configured through its own UI before sync')
            return False
        if not isinstance(providers, dict):
            raise ValueError('Invalid Codewhale providers table')
        prefix = f'{_PREFIX}{pair_id}-' if pair_id else _PREFIX
        updated = dict(providers)
        for name in list(updated):
            if isinstance(name, str) and name.startswith(prefix) and name not in desired:
                del updated[name]
        for name, desired_cfg in desired.items():
            previous = providers.get(name)
            if not isinstance(previous, dict):
                # Credentials are client-owned. Never create a routable provider
                # until the user has configured its secret in Codewhale.
                continue
            # This backend uses normal direct sync: write its eligible key. The
            # custom headers come from the vendor record and never contain it.
            if 'api_key_env' in previous:
                desired_cfg.pop('api_key', None)
                desired_cfg['api_key_env'] = previous['api_key_env']
            updated[name] = desired_cfg
        if dict(updated) == dict(providers):
            return False
        doc['providers'] = updated
        return True

    def _edit_catalog(self, desired, pair_id=None):
        path = self._catalog_path
        with self._catalog_lock:
            if path.is_symlink():
                raise ValueError('Refusing to replace a symlinked Codewhale config')
            try:
                original = path.read_bytes()
            except FileNotFoundError:
                original = None
            try:
                doc = tomlkit.parse(original.decode('utf-8')) if original else tomlkit.document()
                if not isinstance(doc, dict):
                    raise ValueError('Invalid Codewhale config root')
                changed = self._merge_catalog(doc, desired, pair_id)
            except Exception as exc:
                if isinstance(exc, ValueError):
                    raise
                raise ValueError('Invalid Codewhale TOML; left unchanged') from None
            if not changed:
                return
            path.parent.mkdir(parents=True, exist_ok=True)
            import os, tempfile
            fd, temp_path = tempfile.mkstemp(prefix=f'.{path.name}.', dir=path.parent)
            try:
                with os.fdopen(fd, 'w', encoding='utf-8') as handle:
                    handle.write(tomlkit.dumps(doc))
                    handle.flush()
                    os.fsync(handle.fileno())
                try:
                    current = path.read_bytes()
                except FileNotFoundError:
                    current = None
                if path.is_symlink() or current != original:
                    raise ValueError('Codewhale config changed during sync; retry the push')
                os.replace(temp_path, path)
            finally:
                if os.path.exists(temp_path):
                    os.unlink(temp_path)

    @property
    def config_files(self):
        path = self._catalog_path
        return [{'path': str(path), 'label': path.name, 'type': 'toml'}]
