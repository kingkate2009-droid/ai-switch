"""Explicit desktop-provider exports. No client writes or upstream requests.

Only POST returns credentials. GET choices contain labels/IDs, not payloads.
Sources and limitations: docs/desktop-client-imports.md.
"""
import base64
import json
import re
from urllib.parse import quote

from backends._coding_models import catalog_id, model_base
from backends.base import provider_label
from core import data
from core.backend_headers import validate_headers
from core.endpoints import MEDIA_ENDPOINTS, effective_model_endpoints
from core.health_checker import get_health_cache_snapshot, is_key_backend_syncable


PROTOCOLS = {
    'openai_chat': ('openai-chat', 'openai'),
    'openai_responses': ('openai-responses', 'openai-response'),
    'anthropic_messages': ('anthropic-messages', 'anthropic'),
}
CLIENTS = ('cherry-studio', 'cindy')


def _validate_pair(vendor, key, cache=None):
    if (vendor.get('archived') or key.get('archived') or key.get('enabled') is False
            or not is_key_backend_syncable(str(vendor['id']), key, cache=cache, max_age_hours=None)):
        raise ValueError('Key is disabled, archived, or not eligible for backend export')
    secret = key.get('api_key')
    if (not isinstance(secret, str) or not secret.strip() or len(secret.encode('utf-8')) > 4096
            or re.search(r'[^\x20-\x7e]', secret)):
        raise ValueError('A valid unlocked API key is required')


def _endpoints(vendor, key):
    # A media-specific vendor URL is not evidence that its path is also a text
    # API. A per-model manual selection can be intentionally exported only if
    # endpoint resolution below yields an explicit supported wire protocol.
    if vendor.get('endpoint_type') in MEDIA_ENDPOINTS:
        raise ValueError('Media-only vendors cannot be exported as text providers')
    inventory = data.list_model_ids(key)
    models = data.get_enabled_models(key)
    if not models and (inventory or isinstance(key.get('sync_models'), list)):
        raise ValueError('No selected, enabled models to export')
    by_endpoint = {}
    for model in models or ['default']:
        for endpoint in effective_model_endpoints(vendor, key, model):
            if endpoint not in PROTOCOLS:
                continue
            base = model_base(vendor, endpoint)
            if base:
                entry = by_endpoint.setdefault(endpoint, {'baseUrl': base, 'models': []})
                if models and model not in entry['models']:
                    entry['models'].append(model)
    if not by_endpoint:
        raise ValueError('No compatible Chat, Responses or Messages endpoint to export')
    return by_endpoint


def _payload(client, vendor, key, endpoint='', cache=None):
    if client not in CLIENTS:
        raise ValueError('Unsupported desktop client')
    _validate_pair(vendor, key, cache)
    entries = _endpoints(vendor, key)
    headers = validate_headers(data.vendor_headers(vendor))
    if client == 'cherry-studio':
        if headers:
            raise ValueError('Cherry Studio link import cannot carry custom headers; configure them in the client')
        if endpoint not in entries:
            raise ValueError('Select a compatible endpoint')
        return {
            'id': 'aiswitch-' + catalog_id(str(vendor['id']), str(key['id']), endpoint),
            'name': provider_label(vendor, key),
            'type': PROTOCOLS[endpoint][1],
            'baseUrl': entries[endpoint]['baseUrl'],
            'apiKey': key['api_key'].strip(),
        }
    if endpoint:
        raise ValueError('Cindy exports all compatible endpoints; do not select a single endpoint')
    if len(headers) > 24:
        raise ValueError('Cindy supports at most 24 custom headers per endpoint')
    aliases = key.get('model_aliases') or {}
    if not isinstance(aliases, dict):
        raise ValueError('Invalid model aliases')
    endpoints = []
    for ep, spec in entries.items():
        models = [{'id': mid, 'name': str(aliases.get(mid) or mid)} for mid in spec['models']]
        if len(models) > 10000 or any(
                len(m['id']) > 256 or not m['name'].strip() or len(m['name']) > 256 for m in models):
            raise ValueError('Cindy model IDs/names must be at most 256 characters, with at most 10000 models per endpoint')
        if len(spec['baseUrl']) > 2048:
            raise ValueError('Cindy endpoint URL is too long')
        item = {'protocol': PROTOCOLS[ep][0], 'baseUrl': spec['baseUrl']}
        if models:
            item['models'] = models
        if headers:
            item['headers'] = headers
        endpoints.append(item)
    name = provider_label(vendor, key)
    if len(name) > 60:
        raise ValueError('Cindy provider names must be at most 60 characters')
    return {'kind': 'custom', 'name': name,
            'auth': {'method': 'apiKey', 'apiKey': key['api_key'].strip()}, 'endpoints': endpoints}


def choices(client):
    if client not in CLIENTS:
        raise ValueError('Unsupported desktop client')
    cache = get_health_cache_snapshot()
    items = []
    for vendor in data.get_vendors():
        for key in vendor.get('keys') or []:
            try:
                _validate_pair(vendor, key, cache)
                endpoints = list(_endpoints(vendor, key))
                for endpoint in (endpoints if client == 'cherry-studio' else ['']):
                    _payload(client, vendor, key, endpoint, cache)
                    items.append({'vendor_id': str(vendor['id']), 'key_id': str(key['id']),
                                  'label': provider_label(vendor, key), 'endpoint': endpoint,
                                  'protocols': [endpoint] if endpoint else endpoints})
            except ValueError:
                continue
    return items


def export_provider(client, vendor_id, key_id, endpoint=''):
    vendor = data.get_vendor(vendor_id)
    key = data.get_key(vendor_id, key_id)
    if not vendor or not key:
        raise LookupError('Vendor or key not found')
    payload = _payload(client, vendor, key, endpoint, get_health_cache_snapshot())
    raw = json.dumps(payload, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode('utf-8')
    encoded = base64.b64encode(raw).decode('ascii')
    if client == 'cherry-studio':
        url = 'cherrystudio://providers/api-keys?v=1&data=' + quote(encoded, safe='')
        if len(url) > 32768:
            raise ValueError('Import link is too large')
        return {'url': url, 'requires_client_confirmation': True}
    if len(raw) > 4 * 1024 * 1024:
        raise ValueError('Cindy import exceeds the 4 MiB file limit')
    url = 'cindy://provider/import?v=1&data=' + base64.urlsafe_b64encode(raw).decode('ascii').rstrip('=')
    if (len(raw) > 24 * 1024 or len(url.removeprefix('cindy://')) > 32768
            or any(len(e.get('models') or []) > 256 for e in payload['endpoints'])):
        url = None  # Preserve the full selection; never truncate to fit a link.
    return {'url': url, 'file': payload, 'filename': 'cindy-provider.json',
            'requires_client_confirmation': True}
