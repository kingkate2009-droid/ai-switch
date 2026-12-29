from backends._config_io import atomic_writer
import os
import subprocess
from pathlib import Path
from typing import Optional

try:
    import yaml
except ImportError:
    yaml = None

from backends.base import BackendAdapter


class HermesAdapter(BackendAdapter):
    name = "hermes"
    display_name = "Hermes Agent"

    @property
    def _config_path(self) -> Path:
        return Path.home() / ".hermes" / "config.yaml"

    @property
    def _env_path(self) -> Path:
        return Path.home() / ".hermes" / ".env"

    def _load_env(self) -> dict:
        if not self._env_path.exists():
            return {}
        env = {}
        with open(self._env_path) as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    env[k.strip()] = v.strip().strip("\"'")
        return env

    def _apply_slots(self, desired, *, remove_stale=False):
        # Each owned assignment carries an adjacent checksum. A manual edit
        # breaks ownership, even if the variable name is still the same.
        import hashlib
        import re
        path = self._env_path
        original = path.read_text(encoding='utf-8') if path.exists() else ''
        lines = original.splitlines(keepends=True)
        marker = '# ai-switch-managed: '
        def stamp(line):
            return marker + hashlib.sha256(line.rstrip('\r\n').encode()).hexdigest()
        kept, manual = [], set()
        for i, line in enumerate(lines):
            if line.startswith(marker):
                if i + 1 < len(lines) and line.strip() == stamp(lines[i+1]):
                    continue
            match = re.match(r'^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_-]*)\s*=', line)
            if match:
                slot = match[1]
                if i and lines[i-1].strip() == stamp(line):
                    if remove_stale or slot in desired:
                        continue
                    kept.append(lines[i-1])
                else:
                    manual.add(slot)
            kept.append(line)
        text = ''.join(kept)
        for slot, value in sorted(desired.items()):
            if not value or slot in manual or not re.fullmatch('[A-Za-z_][A-Za-z0-9_-]*', slot):
                continue
            if '\n' in value or '\r' in value:
                raise ValueError('Invalid multiline environment value')
            line = f'{slot}="{value}"\n'
            if text and not text.endswith('\n'):
                text += '\n'
            text += stamp(line) + '\n' + line
        if text != original:
            with atomic_writer(path) as f:
                f.write(text)

    def _load_config(self) -> dict:
        if self._config_path.exists() and yaml:
            with open(self._config_path) as f:
                return yaml.safe_load(f) or {}
        return {}

    def on_key_added(self, vendor: dict, key: dict) -> None:
        if not key.get("api_key") or not key.get("enabled", True):
            return
        prov = vendor.get("provider", "").lower()

        # Map provider to hermes env var
        env_map = {
            "openai": "OPENAI_API_KEY",
            "anthropic": "ANTHROPIC_API_KEY",
            "deepseek": "DEEPSEEK_API_KEY",
            "google": "GEMINI_API_KEY",
            "gemini": "GEMINI_API_KEY",
            "openrouter": "OPENROUTER_API_KEY",
            "github": "GITHUB_TOKEN",
        }
        env_key = env_map.get(prov, f"{prov.upper()}_API_KEY")
        self._apply_slots({env_key: key["api_key"]})

    def on_key_removed(self, vendor: dict, key: dict) -> None:
        prov = vendor.get("provider", "").lower()
        env_map = {
            "openai": "OPENAI_API_KEY",
            "anthropic": "ANTHROPIC_API_KEY",
            "deepseek": "DEEPSEEK_API_KEY",
            "google": "GEMINI_API_KEY",
            "gemini": "GEMINI_API_KEY",
            "openrouter": "OPENROUTER_API_KEY",
            "github": "GITHUB_TOKEN",
        }
        env_key = env_map.get(prov, f"{prov.upper()}_API_KEY")
        self._apply_slots({env_key: None})

    def reconcile(self) -> None:
        from core.gateway_sync import reconcile as reconcile_gateway
        if reconcile_gateway(self):
            return
        env_map = {
            "openai": "OPENAI_API_KEY",
            "anthropic": "ANTHROPIC_API_KEY",
            "deepseek": "DEEPSEEK_API_KEY",
            "google": "GEMINI_API_KEY",
            "gemini": "GEMINI_API_KEY",
            "openrouter": "OPENROUTER_API_KEY",
            "github": "GITHUB_TOKEN",
        }
        from core.data import get_vendors
        slot_providers = {}
        for v in get_vendors():
            prov = str(v.get("provider") or "").lower()
            slot = env_map.get(prov, f"{prov.upper()}_API_KEY")
            slot_providers.setdefault(slot, set()).add(prov)

        desired = {}
        for slot, providers in slot_providers.items():
            selected = self.pick_syncable_key(providers=providers, match_endpoint=False)
            if selected and (not selected[1].get('models') or self.models_for_sync(*selected)):
                desired[slot] = selected[1]['api_key']
        self._apply_slots(desired, remove_stale=True)

    def sync_from_backend(self) -> list[dict]:
        env = self._load_env()
        rev_map = {
            "OPENAI_API_KEY": ("openai", "openai"),
            "ANTHROPIC_API_KEY": ("anthropic", "anthropic"),
            "DEEPSEEK_API_KEY": ("deepseek", "openai"),
            "GEMINI_API_KEY": ("gemini", "openai"),
            "OPENROUTER_API_KEY": ("openrouter", "openai"),
            "GITHUB_TOKEN": ("github", "openai"),
        }
        vendors = []
        for env_key, (prov, ep) in rev_map.items():
            api_key = env.get(env_key, "")
            if api_key:
                vendors.append({
                    "name": prov.title(),
                    "provider": prov,
                    "api_url": "",
                    "endpoint_type": ep,
                    "keys": [{"name": f"from {self.name}", "api_key": api_key}],
                })
        return vendors

    @property
    def config_files(self) -> list[dict]:
        return [
            {"path": str(self._config_path), "label": "Config", "type": "yml"},
            {"path": str(self._env_path), "label": "Environment", "type": "env"},
        ]

    def get_status(self) -> dict:
        from backends.base import detect_install, status_from_detect
        env = self._load_env()
        det = detect_install(
            cli_commands=("hermes", "hermes.exe"),
            config_files=[self._config_path, self._env_path],
            data_dirs=[Path.home() / ".hermes"],
            treat_config_as_installed=True,
        )
        msg = "CLI available" if det.get("version") else (f"{len(env)} key(s) configured" if env else "Installed")
        return status_from_detect(
            det,
            not_installed_message="hermes CLI not found",
            message=msg,
        )
