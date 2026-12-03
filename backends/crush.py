"""Charm Crush custom providers (https://github.com/charmbracelet/crush)."""

import os
import re
from pathlib import Path

from backends._coding_models import CodingModelsSync
from backends.base import BackendAdapter, provider_label

_PREFIX = 'ai-switch-'


class CrushAdapter(CodingModelsSync, BackendAdapter):
    name = 'crush'
    display_name = 'Charm Crush'
    cli_command = 'crush'

    @property
    def _catalog_path(self) -> Path:
        root = os.environ.get('XDG_CONFIG_HOME')
        return (Path(root).expanduser() if root else Path.home() / '.config') / 'crush' / 'crush.json'

    def _catalog_entries(self, vendor, key, pair_id):
        # Crush providers have one base URL/key/type. Split per wire protocol.
        result = {}
        for endpoint in ('openai_chat', 'openai_responses', 'anthropic_messages'):
            specs = [s for s in self._model_specs(vendor, key) if s[2] == endpoint]
            if not specs:
                continue
            # Crush expands shell variables and treats !-prefixed keys as
            # command-resolved credentials. Never change a literal key's
            # meaning by serializing it into Crush's trusted JSON config.
            if any(secret.startswith('!') or re.search(r'\$[A-Za-z_{(]', secret)
                   for _, _, _, _, secret in specs):
                continue
            wire = {'openai_chat': 'completions', 'openai_responses': 'responses',
                    'anthropic_messages': 'messages'}[endpoint]
            provider_id = f'{_PREFIX}{pair_id}-{wire}'
            result[provider_id] = {
                'name': provider_label(vendor, key), 'type': wire,
                'base_url': specs[0][3], 'api_key': specs[0][4],
                'models': [{'id': s[0], 'name': s[1]} for s in specs],
            }
        return result

    def _merge_catalog(self, doc, desired, pair_id):
        current = doc.get('providers', {})
        if not isinstance(current, dict):
            raise ValueError('Invalid providers mapping')
        prefix = f'{_PREFIX}{pair_id}-' if pair_id else _PREFIX
        updated = {name: desired.get(name, item) for name, item in current.items()
                   if not (isinstance(name, str) and name.startswith(prefix)) or name in desired}
        updated.update(desired)
        if updated == current:
            return False
        doc['providers'] = updated
        return True
