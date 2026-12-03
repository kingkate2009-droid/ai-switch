"""Droid's official personal customModels (https://docs.factory.ai/model-independence/byok)."""

import re
from pathlib import Path

from backends._coding_models import CodingModelsSync, catalog_id
from backends.base import BackendAdapter, provider_label


_TAG = re.compile(r'^\[AI Switch ([0-9a-f]{24}):([0-9a-f]{24})\] ')
_PROVIDER = {'openai_chat': 'generic-chat-completion-api', 'openai_responses': 'openai',
             'anthropic_messages': 'anthropic'}


class FactoryDroidAdapter(CodingModelsSync, BackendAdapter):
    name = 'factory-droid'
    display_name = 'Factory Droid'
    cli_command = 'droid'

    @property
    def _catalog_path(self) -> Path:
        return Path.home() / '.factory' / 'settings.json'

    def _catalog_entries(self, vendor, key, pair_id):
        entries = {}
        for model, alias, endpoint, base, secret in self._model_specs(vendor, key):
            if '${' in secret:
                continue  # Droid may substitute variable references instead of sending the literal.
            tag = (pair_id, catalog_id(model))
            entries[tag] = {'displayName': f'[AI Switch {tag[0]}:{tag[1]}] {alias} · {provider_label(vendor, key)}',
                            'model': model, 'baseUrl': base, 'apiKey': secret, 'provider': _PROVIDER[endpoint]}
        return entries

    def _merge_catalog(self, doc, desired, pair_id):
        current = doc.get('customModels', [])
        if not isinstance(current, list):
            raise ValueError('Invalid customModels array')
        remaining = dict(desired)
        updated = []
        for entry in current:
            label = entry.get('displayName') if isinstance(entry, dict) else None
            tag = _TAG.match(label) if isinstance(label, str) else None
            if tag and (pair_id is None or tag[1] == pair_id):
                replacement = remaining.pop(tag.groups(), None)
                if replacement is not None:
                    updated.append(replacement)
            else:
                updated.append(entry)
        updated.extend(remaining.values())
        if updated == current:
            return False
        doc['customModels'] = updated
        return True
