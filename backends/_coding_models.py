"""Shared direct-sync mechanics for user-level JSON model catalogs."""

import hashlib
import json
import os
import re
import shutil
import tempfile
import threading
from urllib.parse import urlsplit

from backends.base import INSTALL_CLI, enriched_env, make_status
from core import data
from core.providers import get_provider, normalize_api_url, text_wire_url


def catalog_id(*parts: str) -> str:
    payload = json.dumps(parts, separators=(',', ':')).encode('utf-8')
    return hashlib.sha256(payload).hexdigest()[:24]


def model_base(vendor: dict, endpoint: str) -> str:
    """Return the API root consumed by an OpenAI SDK or Anthropic SDK."""
    url = normalize_api_url(vendor.get('proxy_target') or vendor.get('api_url'))
    try:
        parsed = urlsplit(url)
        if (parsed.scheme not in ('http', 'https') or not parsed.hostname or parsed.username is not None
                or parsed.query or parsed.fragment or any(c.isspace() for c in url)):
            return ''
        # Access port to reject malformed port values as well.
        _ = parsed.port
    except ValueError:
        return ''
    if endpoint == 'anthropic_messages':
        target = text_wire_url(endpoint, url)
        return target.removesuffix('/v1/messages') if target.endswith('/v1/messages') else ''
    if endpoint == 'openai_chat':
        provider = get_provider(vendor.get('provider') or '') or {}
        if provider.get('check_type') == 'openai_chat_apikey':
            return ''  # This native layout uses Bearer, not an api-key header.
        suffix = '/chat/completions'
    elif endpoint == 'openai_responses':
        suffix = '/responses'
    else:
        return ''
    target = text_wire_url(endpoint, url)
    return target.removesuffix(suffix) if target.endswith(suffix) else ''


def _unique_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('Duplicate JSON key')
        result[key] = value
    return result


def _reject_constant(_value):
    raise ValueError('Non-JSON number')


class CodingModelsSync:
    """Mixin for adapters that only change their own catalog entries."""

    _catalog_lock = threading.Lock()

    def get_status(self) -> dict:
        installed = bool(shutil.which(self.cli_command, path=enriched_env().get('PATH')))
        return make_status(installed=installed, message='CLI detected' if installed else 'CLI not found',
                           install_kinds=[INSTALL_CLI] if installed else [])

    @property
    def config_files(self) -> list[dict]:
        path = self._catalog_path
        return [{'path': str(path), 'label': path.name, 'type': 'json'}]

    def _writable(self) -> bool:
        settings = data.get_backend_config(self.name)
        return (not settings.get('disabled') and (settings.get('gateway_sync') or {}).get('mode') != 'gateway'
                and self.is_installed())

    def _model_specs(self, vendor, key):
        secret = key.get('api_key')
        if not isinstance(secret, str) or not secret.strip() or re.search(r'[\x00-\x1f\x7f]', secret):
            return
        aliases = key.get('model_aliases') or {}
        for model in self.models_for_sync(vendor, key):
            endpoint = self.selected_model_endpoint(vendor, key, model)
            base = model_base(vendor, endpoint)
            if base:
                yield model, str(aliases.get(model) or model), endpoint, base, secret

    @staticmethod
    def _pair_id(vendor, key):
        vendor_id, key_id = (str(item.get('id') or '') for item in (vendor, key))
        return catalog_id(vendor_id, key_id) if vendor_id and key_id else ''

    def _edit_catalog(self, desired, pair_id=None):
        path = self._catalog_path
        with self._catalog_lock:
            if path.is_symlink():
                raise ValueError('Refusing to replace a symlinked model catalog')
            try:
                original = path.read_bytes()
            except FileNotFoundError:
                original = None
            try:
                doc = (json.loads(original, object_pairs_hook=_unique_keys, parse_constant=_reject_constant)
                       if original is not None else {})
                if not isinstance(doc, dict):
                    raise ValueError('Invalid root')
                changed = self._merge_catalog(doc, desired, pair_id)
            except (ValueError, UnicodeError):
                raise ValueError('Invalid model catalog JSON or model section; left unchanged') from None
            if not changed:
                return
            path.parent.mkdir(parents=True, exist_ok=True)
            fd, temp_path = tempfile.mkstemp(prefix=f'.{path.name}.', dir=path.parent)
            try:
                with os.fdopen(fd, 'w', encoding='utf-8') as handle:
                    json.dump(doc, handle, ensure_ascii=False, indent=2, allow_nan=False)
                    handle.write('\n')
                    handle.flush()
                    os.fsync(handle.fileno())
                try:
                    current = path.read_bytes()
                except FileNotFoundError:
                    current = None
                if path.is_symlink() or current != original:
                    raise ValueError('Model catalog changed during sync; retry the push')
                os.replace(temp_path, path)
            finally:
                if os.path.exists(temp_path):
                    os.unlink(temp_path)

    def reconcile(self) -> None:
        if not self._writable():
            return
        desired = {}
        for vendor, key in self.iter_syncable_keys():
            if (pair_id := self._pair_id(vendor, key)) and self.should_sync(vendor, key):
                desired.update(self._catalog_entries(vendor, key, pair_id))
        self._edit_catalog(desired)

    def on_key_added(self, vendor: dict, key: dict) -> None:
        self.on_key_updated(vendor, key)

    def on_key_updated(self, vendor: dict, key: dict) -> None:
        if (pair_id := self._pair_id(vendor, key)) and self._writable():
            desired = self._catalog_entries(vendor, key, pair_id) if self.should_sync(vendor, key) else {}
            self._edit_catalog(desired, pair_id)

    def on_key_removed(self, vendor: dict, key: dict) -> None:
        if (pair_id := self._pair_id(vendor, key)) and self._writable():
            self._edit_catalog({}, pair_id)
