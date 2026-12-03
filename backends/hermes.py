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

    def _save_env(self, env: dict) -> None:
        self._env_path.parent.mkdir(parents=True, exist_ok=True)
        with open(self._env_path, "w") as f:
            for k, v in env.items():
                f.write(f'{k}="{v}"\n')
        os.chmod(self._env_path, 0o600)

    def _load_config(self) -> dict:
        if self._config_path.exists() and yaml:
            with open(self._config_path) as f:
                return yaml.safe_load(f) or {}
        return {}

    def on_key_added(self, vendor: dict, key: dict) -> None:
        if not key.get("api_key") or not key.get("enabled", True):
            return
        prov = vendor.get("provider", "").lower()
        env = self._load_env()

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
        env[env_key] = key["api_key"]
        self._save_env(env)

    def on_key_removed(self, vendor: dict, key: dict) -> None:
        prov = vendor.get("provider", "").lower()
        env = self._load_env()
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
        env.pop(env_key, None)
        self._save_env(env)

    def reconcile(self) -> None:
        from core.gateway_sync import reconcile as reconcile_gateway
        if reconcile_gateway(self):
            return
        env = self._load_env()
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

        managed = set(slot_providers)
        for slot, providers in slot_providers.items():
            selected = self.pick_syncable_key(providers=providers, match_endpoint=False)
            if selected:
                if selected[1].get("models") and not self.models_for_sync(selected[0], selected[1]):
                    env.pop(slot, None)
                    continue
                env[slot] = selected[1]["api_key"]
            else:
                env.pop(slot, None)
        # Remove stale managed slots while preserving unrelated user variables.
        for slot in set(env_map.values()) | managed:
            if slot not in slot_providers:
                env.pop(slot, None)
        self._save_env(env)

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
