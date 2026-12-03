"""Kilo CLI custom providers (https://kilo.ai/docs/code-with-ai/agents/custom-models)."""

from pathlib import Path

from backends._coding_models import CodingModelsSync
from backends.base import BackendAdapter, home_config_dir, provider_label

_PREFIX = 'ai-switch-'
_PACKAGE = {'openai_chat': '@ai-sdk/openai-compatible',
            'openai_responses': '@ai-sdk/openai',
            'anthropic_messages': '@ai-sdk/anthropic'}


class KiloAdapter(CodingModelsSync, BackendAdapter):
    name = 'kilo'
    display_name = 'Kilo CLI'
    cli_command = 'kilo'

    @property
    def _catalog_path(self) -> Path:
        return home_config_dir('kilo') / 'kilo.json'

    def _catalog_entries(self, vendor, key, pair_id):
        result = {}
        for model, alias, endpoint, base, secret in self._model_specs(vendor, key):
            if endpoint not in _PACKAGE:
                continue
            pid = f'{_PREFIX}{pair_id}-{endpoint}'
            entry = result.setdefault(pid, {
                'npm': _PACKAGE[endpoint], 'name': provider_label(vendor, key),
                'options': {'baseURL': base, 'apiKey': secret}, 'models': {},
            })
            entry['models'][model] = {'name': alias, 'tool_call': True}
        return result

    def _merge_catalog(self, doc, desired, pair_id):
        current = doc.get('provider', {})
        if not isinstance(current, dict):
            raise ValueError('Invalid provider mapping')
        prefix = f'{_PREFIX}{pair_id}-' if pair_id else _PREFIX
        updated = {name: desired.get(name, item) for name, item in current.items()
                   if not (isinstance(name, str) and name.startswith(prefix)) or name in desired}
        updated.update(desired)
        if updated == current:
            return False
        doc['provider'] = updated
        return True
