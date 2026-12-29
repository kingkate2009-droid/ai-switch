import os
import platform
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Optional, Sequence, Union

from core.data import get_backend_config


# Installation probe results are expensive (each one may spawn `--version`
# subprocesses). A reconcile asks every adapter once per push, and a single-key
# sync currently promotes to a full reconcile, so cache the verdict briefly
# instead of re-probing the machine on every click.
_INSTALL_TTL_SECONDS = 30.0
_install_cache: dict[str, tuple[float, bool]] = {}
_install_cache_lock = threading.Lock()


# Install forms a backend product may take
INSTALL_CLI = "cli"
INSTALL_APP = "app"          # desktop / client
INSTALL_EXTENSION = "extension"  # IDE plugin
INSTALL_CONFIG = "config"    # product config footprint only (weak)


def make_status(
    *,
    installed: bool,
    running: bool = False,
    version: str = "",
    message: str = "",
    install_kinds: Optional[Sequence[str]] = None,
    **extra,
) -> dict:
    """Normalize backend status for UI + sync.

    States:
    - not installed: installed=False, running=False → UI「未安装」, do not sync
    - stopped: installed=True, running=False → UI「已停止」, may sync
    - running: installed=True, running=True → UI「运行中」

    install_kinds: one or more of cli / app / extension / config
    """
    installed = bool(installed)
    running = bool(running) and installed
    kinds = [str(k) for k in (install_kinds or []) if k]
    if not installed and not message:
        message = "Not installed"
    out = {
        "installed": installed,
        "running": running,
        "version": version or "",
        "message": message or "",
        "install_kinds": kinds,
    }
    out.update(extra)
    return out


def format_install_kinds(kinds: Sequence[str]) -> str:
    """Human-readable install form label (EN tokens; UI may i18n later)."""
    order = [INSTALL_CLI, INSTALL_APP, INSTALL_EXTENSION, INSTALL_CONFIG]
    labels = {
        INSTALL_CLI: "CLI",
        INSTALL_APP: "app",
        INSTALL_EXTENSION: "extension",
        INSTALL_CONFIG: "config",
    }
    seen = set()
    parts = []
    for k in order:
        if k in kinds and k not in seen:
            seen.add(k)
            parts.append(labels.get(k, k))
    for k in kinds:
        if k not in seen:
            seen.add(k)
            parts.append(labels.get(k, k))
    return "+".join(parts) if parts else ""


def status_from_detect(
    det: dict,
    *,
    not_installed_message: str = "Not installed",
    message: str = "",
    running: Optional[bool] = None,
    **extra,
) -> dict:
    """Build make_status() from detect_install() result."""
    kinds = list(det.get("install_kinds") or [])
    installed = bool(det.get("installed"))
    run = det.get("running") if running is None else running
    form = format_install_kinds(kinds)
    if not installed:
        msg = not_installed_message
    else:
        base = message or (det.get("evidence") or "Installed")
        msg = f"[{form}] {base}" if form else base
    return make_status(
        installed=installed,
        running=bool(run) and installed,
        version=det.get("version") or "",
        message=msg,
        install_kinds=kinds,
        **extra,
    )


def path_exists_any(paths: Sequence[Union[str, Path]]) -> Optional[Path]:
    for p in paths or []:
        try:
            pp = Path(p)
            if pp.exists():
                return pp
        except OSError:
            continue
    return None


def detect_install(
    *,
    cli_commands: Optional[Union[str, Sequence[str]]] = None,
    cli_version_args: Optional[Sequence[str]] = None,
    extension_ids: Optional[Sequence[str]] = None,
    app_paths: Optional[Sequence[Union[str, Path]]] = None,
    process_markers: Optional[Sequence[str]] = None,
    data_dirs: Optional[Sequence[Union[str, Path]]] = None,
    config_files: Optional[Sequence[Union[str, Path]]] = None,
    treat_config_as_installed: bool = False,
) -> dict:
    """Detect product presence across CLI / desktop app / IDE extension forms.

    Returns dict:
      installed: bool
      running: bool
      version: str
      install_kinds: list[str]  # cli, app, extension, config
      evidence: short str
    """
    kinds: list[str] = []
    version = ""
    evidence_parts: list[str] = []

    # 1) CLI
    if cli_commands:
        ok, ver = cli_available(cli_commands, cli_version_args)
        if ok:
            kinds.append(INSTALL_CLI)
            version = ver or version
            if isinstance(cli_commands, str):
                evidence_parts.append(f"cli:{cli_commands}")
            else:
                evidence_parts.append("cli:" + ",".join(str(c) for c in cli_commands[:3]))

    # 2) Desktop / client app paths
    hit = path_exists_any(app_paths or [])
    if hit is not None:
        if INSTALL_APP not in kinds:
            kinds.append(INSTALL_APP)
        evidence_parts.append(f"app:{hit.name}")
        if not version:
            version = hit.stem

    # 3) IDE extension
    if extension_ids and vscode_extension_installed(*extension_ids):
        if INSTALL_EXTENSION not in kinds:
            kinds.append(INSTALL_EXTENSION)
        evidence_parts.append("extension")
        if not version:
            version = "extension"

    # 4) Product data dirs (weak footprint → config, not desktop app)
    data_hit = path_exists_any(data_dirs or [])
    if data_hit is not None:
        try:
            has_content = data_hit.is_file() or (data_hit.is_dir() and any(data_hit.iterdir()))
        except OSError:
            has_content = data_hit.exists()
        if has_content:
            evidence_parts.append(f"data:{data_hit.name}")
            # Only count as installed if we already have a strong form, or config is allowed
            if not kinds and treat_config_as_installed:
                kinds.append(INSTALL_CONFIG)
                if not version:
                    version = "config"

    # 5) Config files (weak — only if allowed and no stronger form yet)
    cfg_hit = path_exists_any(config_files or [])
    if cfg_hit is not None:
        evidence_parts.append(f"config:{cfg_hit.name}")
        if treat_config_as_installed and not kinds:
            kinds.append(INSTALL_CONFIG)
            if not version:
                version = "config"

    # 6) Running process implies installed (daemon/app/cli process)
    running = False
    if process_markers:
        running = process_running(*process_markers)
        if running:
            evidence_parts.append("process")
            if not kinds:
                # Prefer cli if commands were requested, else app
                kinds.append(INSTALL_CLI if cli_commands else INSTALL_APP)
            if not version:
                version = "running"

    installed = bool(kinds)
    return {
        "installed": installed,
        "running": running and installed,
        "version": version or "",
        "install_kinds": kinds,
        "evidence": "; ".join(evidence_parts),
    }


def cli_available(commands: Union[str, Sequence[str]], version_args: Optional[Sequence[str]] = None) -> tuple[bool, str]:
    """Return (installed, version) for CLI tools."""
    if isinstance(commands, str):
        commands = [commands]
    args = list(version_args or ["--version"])
    env = enriched_env()
    which = lambda c: shutil.which(c, path=env.get("PATH"))
    for cmd in commands:
        if not cmd:
            continue
        # PATH hit
        if not which(cmd) and not Path(cmd).exists():
            continue
        try:
            r = subprocess.run(
                [cmd, *args],
                capture_output=True,
                text=True,
                timeout=5,
                env=env,
            )
            ver = (r.stdout or r.stderr or "").strip().splitlines()
            version = (ver[0] if ver else "").strip()[:80]
            # Some CLIs print version but non-zero (e.g. missing runtime). Still installed.
            if r.returncode == 0 or version:
                return True, version
            return True, version
        except FileNotFoundError:
            continue
        except subprocess.TimeoutExpired:
            return True, ""
        except Exception:
            if which(cmd):
                return True, ""
            continue
    return False, ""


def process_running(*name_substrings: str) -> bool:
    """True if any process cmdline/name contains one of the substrings (cross-platform)."""
    needles = [s.lower() for s in name_substrings if s]
    if not needles:
        return False

    def _match(text: str) -> bool:
        low = (text or "").lower()
        return any(n in low for n in needles)

    # Unix
    try:
        r = subprocess.run(
            ["ps", "-ax", "-o", "command="],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if r.returncode == 0:
            for line in (r.stdout or "").splitlines():
                if _match(line):
                    return True
    except Exception:
        pass

    # Windows: tasklist / WMIC / PowerShell
    if os.name == "nt" or platform.system() == "Windows":
        try:
            r = subprocess.run(
                ["tasklist", "/FO", "CSV", "/NH"],
                capture_output=True,
                text=True,
                timeout=8,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if r.returncode == 0:
                for line in (r.stdout or "").splitlines():
                    if _match(line):
                        return True
        except Exception:
            pass
        try:
            r = subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-Command",
                    "Get-CimInstance Win32_Process | Select-Object -ExpandProperty CommandLine",
                ],
                capture_output=True,
                text=True,
                timeout=10,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if r.returncode == 0:
                for line in (r.stdout or "").splitlines():
                    if _match(line):
                        return True
        except Exception:
            pass
    return False


def port_listening(port: int) -> bool:
    """True if something is listening on TCP port (localhost). Cross-platform."""
    port = int(port)
    # Unix lsof
    try:
        r = subprocess.run(
            ["lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if r.returncode == 0 and bool((r.stdout or "").strip()):
            return True
    except Exception:
        pass
    # Windows netstat
    if os.name == "nt" or platform.system() == "Windows":
        try:
            r = subprocess.run(
                ["netstat", "-ano", "-p", "tcp"],
                capture_output=True,
                text=True,
                timeout=8,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            needle = f":{port}"
            for line in (r.stdout or "").splitlines():
                low = line.lower()
                if "listen" in low and needle in line:
                    return True
        except Exception:
            pass
    # portable socket probe (bind fails if in use on some OS; connect is safer for LISTEN check)
    try:
        import socket
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(0.4)
            return s.connect_ex(("127.0.0.1", port)) == 0
    except Exception:
        return False


def is_windows() -> bool:
    return platform.system() == "Windows" or os.name == "nt"


def is_macos() -> bool:
    return platform.system() == "Darwin"


def env_path(*keys: str) -> Optional[Path]:
    for k in keys:
        v = (os.environ.get(k) or "").strip()
        if v:
            return Path(v)
    return None


def home_config_dir(*parts: str) -> Path:
    """User config dir: ~/.config/<parts> or %APPDATA%\\<parts> on Windows."""
    if is_windows():
        base = env_path("APPDATA") or (Path.home() / "AppData" / "Roaming")
        return base.joinpath(*parts) if parts else base
    xdg = env_path("XDG_CONFIG_HOME")
    if xdg:
        return xdg.joinpath(*parts) if parts else xdg
    return Path.home().joinpath(".config", *parts) if parts else (Path.home() / ".config")


def home_data_dir(*parts: str) -> Path:
    """User data dir: ~/.local/share/<parts> or %LOCALAPPDATA%\\<parts> on Windows."""
    if is_windows():
        base = env_path("LOCALAPPDATA") or (Path.home() / "AppData" / "Local")
        return base.joinpath(*parts) if parts else base
    xdg = env_path("XDG_DATA_HOME")
    if xdg:
        return xdg.joinpath(*parts) if parts else xdg
    return Path.home().joinpath(".local", "share", *parts) if parts else (Path.home() / ".local" / "share")


def home_dot_dir(*parts: str) -> Path:
    """Portable home-relative path: ~/.name/... (works on Windows as %USERPROFILE%\\.name)."""
    return Path.home().joinpath(*parts)


def vscode_extension_roots() -> list[Path]:
    """Common VS Code / Cursor / VSCodium / Windsurf extension directories (all OS)."""
    home = Path.home()
    roots = [
        home / ".vscode" / "extensions",
        home / ".vscode-oss" / "extensions",
        home / ".cursor" / "extensions",
        home / ".cursor-server" / "extensions",
        home / ".windsurf" / "extensions",
    ]
    if is_macos():
        support = home / "Library" / "Application Support"
        for app in ("Code", "Cursor", "VSCodium", "Code - Insiders", "Windsurf"):
            roots.append(support / app / "User" / "extensions")
    elif is_windows():
        roaming = env_path("APPDATA") or (home / "AppData" / "Roaming")
        for app in ("Code", "Cursor", "VSCodium", "Code - Insiders", "Windsurf"):
            roots.append(roaming / app / "User" / "extensions")
    else:
        for app in ("Code", "Cursor", "VSCodium", "Code - Insiders", "Windsurf"):
            roots.append(home / ".config" / app / "User" / "extensions")
    return roots


def enriched_env() -> dict:
    """Environment with common user tool paths (nvm/homebrew/Windows) prepended to PATH."""
    env = os.environ.copy()
    home = Path.home()
    extras = []
    # nvm current / latest node bins
    nvm = home / ".nvm" / "versions" / "node"
    if nvm.is_dir():
        try:
            versions = sorted([p for p in nvm.iterdir() if p.is_dir()], key=lambda p: p.name, reverse=True)
            for p in versions[:3]:
                b = p / "bin"
                if b.is_dir():
                    extras.append(str(b))
        except OSError:
            pass
    for p in (
        home / ".local" / "bin",
        Path("/opt/homebrew/bin"),
        Path("/usr/local/bin"),
    ):
        if p.is_dir():
            extras.append(str(p))
    if is_windows():
        local_appdata = env_path("LOCALAPPDATA")
        for p in (
            home / "AppData" / "Local" / "Programs",
            local_appdata / "Programs" if local_appdata else None,
            Path(r"C:\Program Files\nodejs"),
            Path(r"C:\Program Files\Git\cmd"),
        ):
            if p and p.is_dir():
                extras.append(str(p))
    if extras:
        cur = env.get("PATH", "")
        sep = ";" if is_windows() else ":"
        env["PATH"] = sep.join(extras + ([cur] if cur else []))
    return env


def vscode_extension_installed(*extension_id_prefixes: str) -> bool:
    """True if a VS Code / Cursor / VSCodium extension is installed.

    Looks under common extension directories only. Config dirs written by this
    manager must NOT be treated as installation evidence.
    """
    if not extension_id_prefixes:
        return False
    prefixes = tuple(p.lower() for p in extension_id_prefixes if p)
    for root in vscode_extension_roots():
        try:
            if not root.is_dir():
                continue
            for child in root.iterdir():
                name = child.name.lower()
                if any(name == p or name.startswith(p + "-") for p in prefixes):
                    return True
        except OSError:
            continue
    return False


# -- per-reconcile syncable-key cache ---------------------------------------
#
# ``iter_syncable_keys`` needs a health verdict plus a model-usability check per
# key. Adapters call ``pick_syncable_key`` once per vendor, so recomputing the
# list each time turns one reconcile into an O(vendors x keys) scan (measured:
# ~18,700 key evaluations per push). The list is identical for every adapter in
# a round, so build it once and share it.

_round_lock = threading.Lock()
_round_depth = 0
_round_pairs = None


def begin_syncable_round() -> None:
    """Start a reconcile round; the syncable-key list is computed lazily once."""
    global _round_depth, _round_pairs
    with _round_lock:
        _round_depth += 1
        if _round_depth == 1:
            _round_pairs = None


def end_syncable_round() -> None:
    """End a reconcile round and drop the cached list."""
    global _round_depth, _round_pairs
    with _round_lock:
        _round_depth = max(0, _round_depth - 1)
        if _round_depth == 0:
            _round_pairs = None


def reset_syncable_round_cache() -> None:
    """Force the next ``iter_syncable_keys`` call to rescan."""
    global _round_pairs
    with _round_lock:
        _round_pairs = None


def _health_max_age_hours() -> float | None:
    """Health freshness window used when deciding what to write to engines.

    Inside a reconcile round the push is user-triggered, so the latest known
    verdict is used as-is (``None`` = no age cutoff). Otherwise the 24h upkeep
    window applies, so abandoned keys stop being written automatically.
    """
    with _round_lock:
        return None if _round_depth > 0 else 24


def _forced_scope() -> tuple[set, set]:
    """(key ids, vendor ids) the user explicitly asked to sync this round.

    Kept separate from ``_tls.vendor_ids`` / ``_tls.key_ids`` because scoped
    pushes are promoted to a full reconcile for safety; the *intent* still has
    to survive so those keys skip health verdicts.
    """
    from backends import _tls
    return (
        getattr(_tls, "force_keys", None) or set(),
        getattr(_tls, "force_vendors", None) or set(),
    )


def is_forced_key(vendor_id: str, key_id: str) -> bool:
    """True when this key was explicitly requested (per-key "sync" button)."""
    keys, vendors = _forced_scope()
    if keys and f"{vendor_id}:{key_id}" in keys:
        return True
    return bool(vendors and str(vendor_id) in vendors)


def provider_label(vendor: dict, key: dict = None) -> str:
    """Human label for a provider slot: ``<vendor> · <key>``.

    Engines that get one provider slot per vendor+key (OpenCode, Codex CLI)
    must label the slot with both halves — a bare key name ("key-kqww") hides
    which vendor it belongs to, and a bare vendor name makes several keys of
    one vendor indistinguishable in the model picker.
    """
    vname = str((vendor or {}).get("name") or (vendor or {}).get("provider") or "").strip()
    if not vname:
        vname = str((vendor or {}).get("id") or "custom").strip() or "custom"
    if not key:
        return vname
    kname = str(key.get("name") or key.get("id") or "").strip()
    if kname and kname.lower() != vname.lower():
        return f"{vname} · {kname}"
    return vname


def _scan_syncable_keys() -> list:
    from core.data import get_vendors
    from core.health_checker import get_health_cache_snapshot, is_key_backend_syncable
    from backends import _scope_vendor_ids, _scope_key_ids

    cache = get_health_cache_snapshot()
    max_age = _health_max_age_hours()
    vendor_scope = _scope_vendor_ids()
    key_scope = _scope_key_ids()
    pairs = []
    for v in get_vendors():
        vid = str(v.get("id") or "")
        if vendor_scope is not None and vid not in vendor_scope:
            continue
        for k in v.get("keys") or []:
            kid = str(k.get("id") or "")
            if key_scope is not None and f"{vid}:{kid}" not in key_scope:
                continue
            if not k.get("api_key") or k.get("enabled") is False:
                continue
            if not is_key_backend_syncable(
                vid, k, cache=cache, max_age_hours=max_age,
                force=is_forced_key(vid, kid),
            ):
                continue
            pairs.append((v, k))
    return pairs


def _round_syncable_pairs():
    """Cached syncable pairs for the active round, or None outside a round."""
    global _round_pairs
    with _round_lock:
        if _round_depth == 0:
            return None
        if _round_pairs is not None:
            return _round_pairs
    pairs = _scan_syncable_keys()
    with _round_lock:
        if _round_depth == 0:
            return None
        if _round_pairs is None:
            _round_pairs = pairs
        return _round_pairs


class BackendAdapter:
    """Base class for backend adapters (AI gateways, agent platforms, etc.)."""

    name = "base"
    display_name = "Base"
    supports_provider_import = False

    @property
    def supports_byok(self) -> bool:
        """Whether this backend supports custom API key injection."""
        return True

    def is_installed(self) -> bool:
        """Whether the backend tool is installed on this machine.

        Two caches in play:
        - ``_is_installed_cache`` per reconcile cycle (exact, cleared at start).
        - a short module-level TTL cache (``_INSTALL_TTL_SECONDS``) so back-to-back
          pushes (single-key sync, health-check push) do not spawn `--version`
          probes for all 19 adapters again.
        """
        if hasattr(self, "_is_installed_cache"):
            return self._is_installed_cache
        now = time.monotonic()
        with _install_cache_lock:
            hit = _install_cache.get(self.name)
        if hit is not None and (now - hit[0]) < _INSTALL_TTL_SECONDS:
            self._is_installed_cache = hit[1]
            return hit[1]
        try:
            st = self.get_status() or {}
            if "installed" in st:
                result = bool(st.get("installed"))
            else:
                msg = str(st.get("message") or "").lower()
                if any(k in msg for k in ("not found", "not installed", "no such file", "command not found")):
                    result = False
                else:
                    result = bool(st.get("running") or st.get("version"))
        except Exception:
            result = False
        self._is_installed_cache = result
        with _install_cache_lock:
            _install_cache[self.name] = (time.monotonic(), result)
        return result

    def _clear_installed_cache(self) -> None:
        """Reset the per-reconcile install cache.

        The shared TTL cache is intentionally kept: a user installing a tool is
        picked up within ``_INSTALL_TTL_SECONDS``, while a burst of pushes no
        longer re-probes every adapter.
        """
        if hasattr(self, "_is_installed_cache"):
            delattr(self, "_is_installed_cache")

    def should_sync(self, vendor: dict, key: dict) -> bool:
        """Check if a vendor/key should be synced to this backend.

        Consults per-backend config stored in data.backends.<name>.sync_vendors.
        - "all" or missing => sync all vendors
        - list => only sync vendors whose provider or id is in the list
        Also skips disabled / known-unhealthy keys so failed system keys
        never remain in engine configs.
        Not-installed backends never receive sync.
        """
        config = get_backend_config(self.name)
        if config.get("disabled"):
            return False
        if (config.get('gateway_sync') or {}).get('mode') == 'gateway':
            return False
        if not key or not key.get("api_key") or key.get("enabled") is False:
            return False
        try:
            if not self.is_installed():
                return False
        except Exception:
            return False
        try:
            from core.health_checker import is_key_backend_syncable, get_health_cache_snapshot
            cache = getattr(self, "_health_cache_snap", None)
            if cache is None:
                cache = get_health_cache_snapshot()
            if not is_key_backend_syncable(
                str(vendor.get("id") or ""), key, cache=cache,
                max_age_hours=_health_max_age_hours(),
                force=is_forced_key(str(vendor.get("id") or ""), str(key.get("id") or "")),
            ):
                return False
        except Exception:
            pass
        sync = config.get("sync_vendors", "all")
        if not isinstance(sync, list):
            vendor_allowed = True
        else:
            vendor_allowed = vendor.get("provider") in sync or vendor.get("id") in sync
        if not vendor_allowed:
            return False

        # Scoped reconcile (single-key / single-vendor push): skip any vendor
        # that is not in the active push scope.
        try:
            from backends import _scope_vendor_ids, _scope_key_ids
            scope = _scope_vendor_ids()
            if scope is not None and str(vendor.get("id") or "") not in scope:
                return False
            key_scope = _scope_key_ids()
            if key_scope is not None:
                vid = str(vendor.get("id") or "")
                kid = str(key.get("id") or "")
                if f"{vid}:{kid}" not in key_scope:
                    return False
        except Exception:
            pass

        # A key can contain models with different endpoint capabilities.  A
        # backend is syncable only when at least one enabled model has an
        # endpoint that this backend can express.  Keys without an inventory
        # remain compatible with the pre-detection flow and are checked later.
        from core.endpoints import EXTENSION_BUCKETS
        if vendor.get('endpoint_type') in EXTENSION_BUCKETS:
            return False  # explicit non-chat contract, including keys with no inventory
        try:
            from core.data import get_enabled_models, list_model_ids
            from core.endpoints import model_supports_backend, pinned_openai_endpoint
            model_ids = (list_model_ids(key) if is_forced_key(str(vendor.get('id') or ''), str(key.get('id') or ''))
                         else get_enabled_models(key))
            if pinned_openai_endpoint(vendor) and not model_ids:
                if list_model_ids(key) or isinstance(key.get('sync_models'), list):
                    return False
                model_ids = [key.get('default_model') or 'default']
            if model_ids and not any(
                model_supports_backend(vendor, key, mid, self.name)
                for mid in model_ids
            ):
                return False
        except Exception:
            # Capability filtering must not make legacy data disappear if a
            # third-party adapter supplies an unusual key shape.
            from core.endpoints import pinned_openai_endpoint
            if pinned_openai_endpoint(vendor):
                return False
        return True

    def model_endpoints(self, vendor: dict, key: dict, model_id: str) -> list[str]:
        """Effective model endpoints usable by this backend."""
        from core.endpoints import effective_model_endpoints
        return effective_model_endpoints(vendor, key, model_id)

    def selected_model_endpoint(self, vendor: dict, key: dict, model_id: str) -> str:
        """Choose one endpoint for a model according to this backend's format."""
        from core.endpoints import selected_model_endpoint
        return selected_model_endpoint(vendor, key, model_id, self.name)

    def filter_model_ids(self, vendor: dict, key: dict, model_ids) -> list[str]:
        """Drop models that cannot be represented by this backend."""
        from core.endpoints import filter_models_for_backend
        return filter_models_for_backend(vendor, key, model_ids, self.name)

    def models_for_sync(self, vendor: dict, key: dict) -> list[str]:
        """Model ids to write into this backend for one key.

        Normal sync writes the enabled inventory that this backend can express.
        An explicit per-key/vendor push (``force``) writes **every fetched
        model**, including ones a health check put in ``disabled_models``: the
        user asked to push what was scanned, not what passed a probe.
        """
        from core.data import get_enabled_models, list_model_ids
        from core.model_guard import allowed_models
        forced = is_forced_key(str(vendor.get("id") or ""), str(key.get("id") or ""))
        models = list_model_ids(key) if forced else get_enabled_models(key)
        return self.filter_model_ids(vendor, key, allowed_models(vendor.get('id'), models))

    @staticmethod
    def iter_syncable_keys():
        """Yield (vendor, key) pairs that may stay in any backend engine config.

        Prefer this over raw enabled+api_key loops so quota/auth failures are
        stripped on reconcile even when health_auto_disable left enabled=True.

        During a reconcile round the pair list is computed once and shared by
        every adapter (see :func:`begin_syncable_round`). Computing it is the
        expensive part -- each key needs a health + model-usability verdict --
        and ``pick_syncable_key`` rebuilds it per vendor, which made a full
        reconcile quadratic in the number of vendors.
        """
        cached = _round_syncable_pairs()
        if cached is not None:
            yield from cached
            return
        yield from _scan_syncable_keys()

    def pick_syncable_key(
        self,
        vendor: dict = None,
        *,
        providers: set = None,
        exclude: tuple[str, str] = None,
        match_endpoint: bool = True,
    ):
        """Pick one key for a single-slot backend.

        All single-slot adapters use the same deterministic policy:

        1. an explicitly marked ``primary`` key;
        2. an explicitly marked ``backup`` key;
        3. the first remaining healthy/enabled key.

        The original implementation returned the first key encountered, which
        made the result depend on vendor/key insertion order and caused each
        adapter to implement a subtly different failover policy.  ``exclude``
        is used by removal callbacks while the system record still contains
        the key being removed.
        """
        want_providers = {str(p).lower() for p in (providers or set()) if p}
        exclude_vendor_id = str(exclude[0]) if exclude else ""
        exclude_key_id = str(exclude[1]) if exclude else ""
        candidates = []

        if vendor is not None:
            # Vendor-specific call: only that vendor's keys can match, and
            # ``should_sync`` already applies the health/scope filter. Scanning
            # the global syncable list here made every adapter quadratic in the
            # number of vendors.
            vendor_id = str(vendor.get("id") or "")
            source = ((0, vendor, k) for k in (vendor.get("keys") or []))
        else:
            vendor_id = ""
            source = (
                (vendor_index, v, k)
                for vendor_index, (v, k) in enumerate(self.iter_syncable_keys())
            )

        for vendor_index, v, k in source:
            v_id = str(v.get("id") or "")
            key_id = str(k.get("id") or "")
            if vendor is not None:
                if v_id != vendor_id:
                    continue
                # The global scan already filters these; the per-vendor path
                # starts from raw keys and relies on should_sync below for the
                # health/scope verdict.
                if not k.get("api_key") or k.get("enabled") is False:
                    continue
            if exclude and v_id == exclude_vendor_id and key_id == exclude_key_id:
                continue
            if want_providers:
                prov = str(v.get("provider") or "").lower()
                provider_hit = prov in want_providers
                if match_endpoint:
                    from core.endpoints import pinned_openai_endpoint
                    if pinned_openai_endpoint(v):
                        # A vendor named 'anthropic' may expose an OpenAI proxy.
                        # Protocol slots follow the explicit wire type, not its name.
                        if not want_providers.isdisjoint({'openai', 'anthropic', 'claude', 'google', 'gemini'}):
                            if 'openai' not in want_providers:
                                continue
                            provider_hit = True
                if not provider_hit and match_endpoint:
                    from core.endpoints import effective_model_endpoints
                    endpoint_names = set()
                    from core.data import get_enabled_models
                    for mid in get_enabled_models(k) or [k.get("default_model") or ""]:
                        model = mid.get("id") if isinstance(mid, dict) else str(mid or "")
                        endpoint_names.update(effective_model_endpoints(v, k, model))
                    provider_hit = (
                        ("anthropic" in want_providers and "anthropic_messages" in endpoint_names)
                        or ("google" in want_providers and "gemini_generate" in endpoint_names)
                        or ("gemini" in want_providers and "gemini_generate" in endpoint_names)
                        or ("openai" in want_providers and bool(endpoint_names & {"openai_chat", "openai_responses"}))
                    )
                if not provider_hit:
                    continue
            if not self.should_sync(v, k):
                continue

            role = str(k.get("role") or "").strip().lower()
            role_rank = {"primary": 0, "backup": 1}.get(role, 2)
            try:
                key_index = next(
                    i for i, item in enumerate(v.get("keys") or [])
                    if str(item.get("id") or "") == key_id
                )
            except StopIteration:
                key_index = 0
            candidates.append((role_rank, vendor_index, key_index, v, k))

        if not candidates:
            return None
        candidates.sort(key=lambda item: item[:3])
        _, _, _, selected_vendor, selected_key = candidates[0]
        return selected_vendor, selected_key

    def on_key_added(self, vendor: dict, key: dict) -> None:
        pass

    def on_key_updated(self, vendor: dict, key: dict) -> None:
        """Default: re-add the key so backends that don't override still pick up value changes."""
        self.on_key_added(vendor, key)

    def on_key_removed(self, vendor: dict, key: dict) -> None:
        pass

    def on_vendor_removed(self, vendor: dict) -> None:
        pass

    def reconcile(self) -> None:
        """Full reconciliation – clean stale entries, rebuild aggregate config."""
        pass

    def sync_from_backend(self) -> list[dict]:
        """Import vendors/keys from backend. Returns list of vendor dicts."""
        return []

    def get_status(self) -> dict:
        return make_status(installed=False, running=False, message="Not installed")

    def restart(self) -> dict:
        return {"success": False, "message": "Not supported"}

    def get_version(self) -> str:
        return ""

    def get_config_template(self) -> list[dict]:
        """Return schema for UI config form. Each item: {key, label, type, default, help}"""
        return []

    @property
    def supports_active_switch(self) -> bool:
        """Whether this backend has a single/default active provider slot that can be switched."""
        return False

    def list_providers(self) -> list[dict]:
        """List switchable providers/slots for UI.

        Each item ideally:
          {id, name, base_url, vendor_id, vendor_name, models, active, managed}
        """
        return []

    def get_active_provider(self) -> dict:
        """Return {active_provider, name, base_url, model?} for the current slot."""
        return {"active_provider": "", "name": "", "base_url": ""}

    def switch_provider(self, provider_id: str = "", vendor_id: str = "", key_id: str = "") -> dict:
        """Switch the active provider/slot. Return {success, active_provider, message, ...}."""
        return {"success": False, "message": "Active provider switch not supported for this backend"}

    @property
    def config_files(self) -> list[dict]:
        """Config files this adapter manages. Each: {path, label, type}"""
        return []
