"""Pi's official user-level models.json (https://docs.pi.dev/latest/models-configuration)."""

import os
import re
from pathlib import Path

from backends._coding_models import CodingModelsSync
from backends.base import BackendAdapter, provider_label


_PREFIX = 'ai-switch-'
_MANAGED = re.compile(r'ai-switch-([0-9a-f]{24})')
_API = {'openai_chat': 'openai-completions', 'openai_responses': 'openai-responses',
        'anthropic_messages': 'anthropic-messages'}


class PiCliAdapter(CodingModelsSync, BackendAdapter):
    name = 'pi-cli'
    display_name = 'Pi CLI'
    cli_command = 'pi'

    @property
    def _catalog_path(self) -> Path:
        agent_dir = os.environ.get('PI_CODING_AGENT_DIR')
        return (Path(agent_dir).expanduser() if agent_dir else Path.home() / '.pi' / 'agent') / 'models.json'

    def _catalog_entries(self, vendor, key, pair_id):
        provider = None
        for model, alias, endpoint, base, secret in self._model_specs(vendor, key):
            if provider is None:
                # Pi also allows executable and environment-based credentials;
                # these are literal strings even when they contain ! or $.
                literal = secret.replace('$', '$$')
                if literal.startswith('!'):
                    literal = '$' + literal
                provider = {'name': provider_label(vendor, key), 'baseUrl': base,
                            'apiKey': literal, 'models': []}
            entry = {'id': model, 'name': alias, 'api': _API[endpoint]}
            if base != provider['baseUrl']:
                entry['baseUrl'] = base
            provider['models'].append(entry)
        return {_PREFIX + pair_id: provider} if provider else {}

    def _merge_catalog(self, doc, desired, pair_id):
        current = doc.get('providers', {})
        if not isinstance(current, dict):
            raise ValueError('Invalid providers mapping')
        def in_scope(name):
            tag = _MANAGED.fullmatch(name)
            return tag and (pair_id is None or tag[1] == pair_id)

        updated = {name: desired.get(name, provider) for name, provider in current.items()
                   if not in_scope(name) or name in desired}
        updated.update(desired)
        if updated == current:
            return False
        doc['providers'] = updated
        return True
