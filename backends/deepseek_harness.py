"""DeepSeek Harness custom model routes in the user's active profile patch."""

import os
from pathlib import Path

from ruamel.yaml import YAML

from backends._coding_models import CodingModelsSync, model_base
from backends.base import BackendAdapter, enriched_env, provider_label, make_status, INSTALL_CLI
from core import data

_PATCH_ID = 'llm-pi-ai'
_PREFIX = 'ai-switch-'
_API = {'openai_chat': 'openai-completions', 'openai_responses': 'openai-responses',
        'anthropic_messages': 'anthropic-messages'}


class DeepSeekHarnessAdapter(CodingModelsSync, BackendAdapter):
    name = 'deepseek-harness'
    display_name = 'DeepSeek Harness'
    cli_command = 'dsh'

    @property
    def _profile(self) -> str:
        return os.environ.get('DSH_PROFILE', 'web').strip() or 'web'

    @property
    def _catalog_path(self) -> Path:
        home = Path(os.environ.get('DSH_HOME') or (Path.home() / '.dsh')).expanduser()
        return home / 'profiles' / self._profile / 'cordis.patch.yml'

    def get_status(self) -> dict:
        installed = bool(__import__('shutil').which(self.cli_command, path=enriched_env().get('PATH')))
        return make_status(installed=installed, message=('dsh CLI detected; bind apiKeyEnv in Harness for each AI Switch route before sync'
                                                        if installed else 'dsh CLI not found'),
                           install_kinds=[INSTALL_CLI] if installed else [])

    def _catalog_entries(self, vendor, key, pair_id):
        headers = data.vendor_headers(vendor)
        grouped = {}
        for model in self.models_for_sync(vendor, key):
            endpoint = self.selected_model_endpoint(vendor, key, model)
            base = model_base(vendor, endpoint)
            if endpoint not in _API or not base:
                continue
            route = f'{_PREFIX}{pair_id}'
            entry = grouped.setdefault(route, {
                'displayName': provider_label(vendor, key),
                'api': _API[endpoint], 'baseURL': base,
                'models': [],
            })
            # Harness custom routes have one protocol per route.
            if entry['api'] != _API[endpoint] or entry['baseURL'] != base:
                route = f'{route}-{endpoint}'
                entry = grouped.setdefault(route, {
                    'displayName': provider_label(vendor, key),
                    'api': _API[endpoint], 'baseURL': base, 'models': [],
                })
            if headers:
                entry['headers'] = dict(headers)
            aliases = key.get('model_aliases') or {}
            entry['models'].append({'id': model, 'name': str(aliases.get(model) or model)})
        return grouped

    def _merge_catalog(self, doc, desired, pair_id=None):
        # Native profile patches are a YAML sequence. Retain older wrapped fixtures.
        rows = doc.get('patches', []) if isinstance(doc, dict) else doc
        if not isinstance(rows, list):
            raise ValueError('Invalid Harness patch list')
        found = False
        changed = False
        for row in rows:
            if not isinstance(row, dict) or row.get('id') != _PATCH_ID:
                continue
            config = row.get('config')
            if not isinstance(config, dict):
                raise ValueError('Invalid Harness llm-pi-ai patch config')
            providers = config.get('providers', {})
            if not isinstance(providers, dict):
                raise ValueError('Invalid Harness providers mapping')
            for name in list(providers):
                if not isinstance(name, str) or not name.startswith(_PREFIX) or name in desired:
                    continue
                ident, _, protocol = name[len(_PREFIX):].partition('-')
                if len(ident) != 24 or any(c not in '0123456789abcdef' for c in ident):
                    continue
                if (pair_id and ident != pair_id) or (protocol and protocol not in _API):
                    continue
                del providers[name]
                changed = True
            for name, value in desired.items():
                old = providers.get(name)
                if (not isinstance(old, dict) or not isinstance(old.get('apiKeyEnv'), str)
                        or not old['apiKeyEnv'].strip()):
                    # The Harness UI must first create this route and bind its
                    # credential reference. Never create a keyless route or
                    # import AI Switch's secret into Harness configuration.
                    continue
                # Mutate only owned fields; rows and doc share these objects.
                if 'headers' not in value and 'headers' in old:
                    del old['headers']
                    changed = True
                for field, content in value.items():
                    if old.get(field) != content:
                        # Inline YAML mappings with unquoted URLs are rejected
                        # by some native readers. Expand edited routes only.
                        if hasattr(old, 'fa'):
                            old.fa.set_block_style()
                        old[field] = content
                        changed = True
            found = True
        if desired and not found:
            raise ValueError('Harness profile has no llm-pi-ai patch; add it through Harness before syncing')
        return changed

    def _edit_catalog(self, desired, pair_id=None):
        path = self._catalog_path
        with self._catalog_lock:
            if path.is_symlink():
                raise ValueError('Refusing to replace a symlinked Harness patch')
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
                if not isinstance(doc, (dict, list)):
                    raise ValueError('Invalid Harness patch root')
                changed = self._merge_catalog(doc, desired, pair_id)
            except Exception as exc:
                if isinstance(exc, ValueError) and str(exc).startswith('Invalid'):
                    raise
                raise ValueError('Invalid Harness profile patch YAML; left unchanged') from None
            if not changed:
                return
            path.parent.mkdir(parents=True, exist_ok=True)
            self._atomic_write_yaml(path, original, doc, yaml)

    @staticmethod
    def _atomic_write_yaml(path, original, doc, yaml):
        import os, tempfile
        fd, temp_path = tempfile.mkstemp(prefix=f'.{path.name}.', dir=path.parent)
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as handle:
                yaml.dump(doc, handle)
                handle.flush()
                os.fsync(handle.fileno())
            try:
                current = path.read_bytes()
            except FileNotFoundError:
                current = None
            if path.is_symlink() or current != original:
                raise ValueError('Harness profile patch changed during sync; retry the push')
            os.replace(temp_path, path)
        finally:
            if os.path.exists(temp_path):
                os.unlink(temp_path)

    @property
    def config_files(self):
        path = self._catalog_path
        return [{'path': str(path), 'label': 'cordis.patch.yml', 'type': 'yaml'}]
