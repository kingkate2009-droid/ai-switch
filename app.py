import json
import logging
import math
import os
import re
import sys
import threading
import traceback
from datetime import datetime
from urllib.parse import quote

import requests as py_requests
from flask import Flask, Response, jsonify, render_template, request, make_response

from core.batch_import import parse_batch_text
from core.providers import (
    get_providers,
    normalize_api_url,
    recognize_provider,
    wire_path,
    wire_profile,
)
from core.data import (
    add_key,
    # dedupe/snapshot helpers used below
    add_vendor,
    delete_key,
    delete_profile,
    delete_vendor,
    failover_primary,
    get_enabled_models,
    get_key,
    get_keys,
    get_models_catalog,
    get_settings,
    get_vendor,
    get_vendors,
    is_read_only,
    list_all_tags,
    list_checkin_vendors,
    list_model_ids,
    list_profiles,
    promote_key,
    save_profile,
    set_model_enabled,
    switch_profile,
    update_key,
    update_key_data,
    update_settings,
    update_vendor,
    vendor_headers,
)
from core.health_checker import (
    apply_health_to_backends,
    check_all_keys,
    check_key_health,
    check_key_models,
    get_all_health_status,
    check_model_endpoints,
)
from core.model_quality import evaluate_key_quality, evaluate_model_quality, list_quality_targets, get_quality_catalog, quality_options
from core.data import update_model_endpoint_capabilities
from core.i18n import SUPPORTED_LANGS, get_translations, resolve_lang, t as _t
from core.audit import log_event, list_events
from backends import init_backends, get as get_backend, get_all as get_all_backends, reconcile_all, reconcile_all_async

logging.basicConfig(stream=sys.stderr, level=logging.INFO, format="[ai-switch] %(levelname)s %(message)s")
log = logging.getLogger(__name__)

def _create_app() -> Flask:
    """Create Flask app with correct template/static roots for frozen binaries."""
    try:
        from core.paths import resource_root
        root = resource_root()
        return Flask(
            __name__,
            template_folder=str(root / "templates"),
            static_folder=str(root / "static"),
            static_url_path="/static",
        )
    except Exception:
        return Flask(__name__)


app = _create_app()

init_backends()

try:
    # Tests and tooling import this module for the Flask app only; starting the
    # background health scheduler there would fire real checks. Set
    # AI_SWITCH_NO_SCHEDULER=1 to skip it (see tests/test_app_smoke.py).
    if os.environ.get("AI_SWITCH_NO_SCHEDULER", "").strip().lower() not in ("1", "true", "yes"):
        from core.scheduler import start_scheduler
        start_scheduler()
except Exception as _e:
    log.warning("Scheduler not started: %s", _e)

try:
    # Separate opt-in task engine; never enable or resume health checks here.
    if os.environ.get('AI_SWITCH_NO_TASK_SCHEDULER', '').lower() not in ('1', 'true', 'yes'):
        from core.scheduled_tasks import start as start_task_scheduler
        start_task_scheduler()
except Exception as _e:
    log.warning('Task scheduler not started: %s', _e)

# Optional local access token (empty = disabled)
_AUTH_EXEMPT_PREFIXES = (
    "/api/version",
    "/api/auth/",
    "/static/",
    "/favicon.ico",
)


def _get_access_token() -> str:
    # An explicit env token wins so Docker secrets / systemd units can inject one
    # without writing it to the data file.
    env_token = str(os.environ.get("AI_SWITCH_ACCESS_TOKEN") or "").strip()
    if env_token:
        return env_token
    try:
        from core.data import get_settings
        return str((get_settings() or {}).get("access_token") or "").strip()
    except Exception:
        return ""


@app.before_request
def _check_access_token():
    token = _get_access_token()
    if not token:
        return None
    path = request.path or ""
    if request.endpoint in _MEDIA_HANDLERS or path in ("/api/v1/models", "/api/v1/chat/completions", "/api/v1/messages", "/api/v1/responses") or path.startswith(("/v1/models/", "/api/v1/models/", "/v1beta/models/", "/api/v1beta/models/")):
        return None  # Public gateway handlers authenticate their own downstream key.
    if path == "/" or any(path.startswith(p) for p in _AUTH_EXEMPT_PREFIXES):
        return None
    # cookie or header
    provided = request.cookies.get("aiswitch_token") or request.headers.get("X-AI-Switch-Token") or ""
    if provided == token:
        return None
    # also allow Authorization: Bearer <token>
    auth = request.headers.get("Authorization") or ""
    if auth.startswith("Bearer ") and auth[7:].strip() == token:
        return None
    if path.startswith("/api/"):
        return jsonify({"error": "Unauthorized", "auth_required": True}), 401
    # HTML: still serve shell so login UI can work; APIs stay protected
    return None


# Mutating methods blocked when read_only=true (except settings/auth/lang)
_READ_ONLY_EXEMPT_PREFIXES = (
    "/api/settings",
    "/api/auth/",
    "/api/lang",
    "/api/version",
    "/api/diagnostics",
    "/api/audit",
    "/api/pricing",  # GET only in practice; POST still blocked via method check below for pricing write? allow pricing write only via settings
)


@app.before_request
def _check_read_only():
    if request.method in ("GET", "HEAD", "OPTIONS"):
        return None
    path = request.path or ""
    if request.endpoint not in _MEDIA_HANDLERS and not path.startswith("/api/") and path not in ("/v1/chat/completions", "/v1/messages", "/v1/responses") and not path.startswith(("/v1/models/", "/v1beta/models/")):
        return None
    # Non-executing account previews only accept metadata/policy inputs.
    # Always allow auth + settings (to turn off read_only) + lang + encrypted backup export.
    # /api/notify/test is exempt too: it sends one message and mutates nothing here.
    if (
        path.startswith("/api/auth/")
        or path.startswith("/api/settings")
        or path.startswith("/api/lang")
        or path == "/api/notify/test"
        or path == "/api/backup/export"
        or path == "/api/accounts/pool/rotation-plan"
        or path == "/api/accounts/pool/request-preflight"
    ):
        return None
    try:
        if not is_read_only():
            return None
    except Exception:
        return None
    return jsonify({
        "error": "Read-only mode is enabled. Disable it in Settings to make changes.",
        "read_only": True,
    }), 403


@app.before_request
def _scheduled_task_origin_guard():
    # Directory browsing and billable task controls are same-origin JSON APIs.
    # Keep CLI clients (no Origin) available, reject cross-site browser calls.
    if request.path.startswith(('/api/scheduled-tasks', '/api/gateway/alias', '/api/models/guard')) and request.method not in ('GET', 'HEAD', 'OPTIONS'):
        if (request.headers.get('Sec-Fetch-Site') == 'cross-site'
                or (request.headers.get('Origin') and request.headers['Origin'] != request.host_url.rstrip('/'))):
            return jsonify(error='origin_not_allowed'), 403
        if request.method in ('POST', 'PUT') and not request.is_json:
            return jsonify(error='json_required'), 415


@app.errorhandler(404)
def handle_404(e):
    return jsonify({"error": "not found"}), 404


@app.errorhandler(500)
def handle_500(e):
    log.error("Server error: %s", traceback.format_exc())
    return jsonify({"error": "internal server error"}), 500


def _current_lang():
    return resolve_lang(
        request.headers.get("Accept-Language"),
        request.cookies.get("lang"),
    )


@app.route("/")
def index():
    lang = _current_lang()
    merged = {**get_translations('en'), **get_translations(lang)}
    resp = make_response(render_template(
        "index.html",
        lang=lang,
        supported_langs=SUPPORTED_LANGS,
        t=lambda key: merged.get(key, key),
        strings=merged,
    ))
    resp.set_cookie("lang", lang, max_age=86400 * 365)
    return resp


@app.after_request
def compress_inventory_views(response):
    # Keep streaming, credential-bearing detail, errors and conditional responses untouched.
    if (request.endpoint not in {'index', 'api_vendor_summary', 'api_model_quality_catalog', 'api_set_lang'}
            or response.status_code != 200 or response.is_streamed or response.direct_passthrough
            or 'Content-Encoding' in response.headers):
        return response
    response.vary.add('Accept-Encoding')
    if request.accept_encodings['gzip'] > 0 and (response.content_length or 0) >= 2048:
        import gzip
        response.set_data(gzip.compress(response.get_data(), compresslevel=2, mtime=0))
        response.headers['Content-Encoding'] = 'gzip'
    return response


@app.route("/favicon.ico")
def favicon():
    return "", 204


@app.route("/api/version", methods=["GET"])
def api_version():
    from core.version import get_version
    import platform
    import sys
    token_set = bool(_get_access_token())
    return jsonify({
        "version": get_version(),
        "python": sys.version.split()[0],
        "platform": platform.platform(),
        "frozen": bool(getattr(sys, "frozen", False)),
        "auth_required": token_set,
    })


@app.route("/api/auth/status", methods=["GET"])
def api_auth_status():
    token = _get_access_token()
    provided = request.cookies.get("aiswitch_token") or request.headers.get("X-AI-Switch-Token") or ""
    ok = (not token) or (provided == token)
    return jsonify({"auth_required": bool(token), "authenticated": ok})


@app.route("/api/auth/login", methods=["POST"])
def api_auth_login():
    token = _get_access_token()
    if not token:
        return jsonify({"success": True, "auth_required": False})
    data = request.get_json(silent=True) or {}
    provided = str(data.get("token") or "").strip()
    if provided != token:
        return jsonify({"success": False, "error": "Invalid token"}), 401
    resp = jsonify({"success": True, "auth_required": True})
    resp.set_cookie("aiswitch_token", token, max_age=86400 * 30, httponly=True, samesite="Lax")
    return resp


@app.route("/api/auth/logout", methods=["POST"])
def api_auth_logout():
    resp = jsonify({"success": True})
    resp.set_cookie("aiswitch_token", "", max_age=0)
    return resp


# ── Outbound notifications ────────────────────────────────

@app.route("/api/notify/status", methods=["GET"])
def api_notify_status():
    """Current notification configuration + recent delivery attempts."""
    from core import notify as _notify
    try:
        limit = int(request.args.get("history", 20))
    except Exception:
        limit = 20
    return jsonify({**_notify.status(), "history": _notify.history(limit)})


@app.route("/api/notify/test", methods=["POST"])
def api_notify_test():
    """Send a test message so the user can verify a webhook without waiting."""
    from core import notify as _notify
    data = request.get_json(silent=True) or {}
    channel = str(data.get("channel") or "").strip() or None
    if channel and channel not in _notify.CHANNELS:
        return jsonify({"ok": False, "error": f"unknown channel: {channel}"}), 400
    result = _notify.send_test(channel)
    log_event("notify.test", channels=[r.get("channel") for r in result.get("results", [])],
              ok=bool(result.get("ok")))
    return jsonify(result)


@app.route("/api/diagnostics", methods=["GET"])
def api_diagnostics():
    from core.diagnostics import collect_diagnostics
    for_issue = request.args.get("for_issue", "0") in ("1", "true", "yes")
    pack = collect_diagnostics(for_issue=for_issue)
    if request.args.get("download", "0") in ("1", "true", "yes"):
        import json as _json
        body = _json.dumps(pack, ensure_ascii=False, indent=2)
        from core.version import get_version
        fname = f"ai-switch-diagnostics-v{get_version()}.json"
        resp = app.response_class(body, mimetype="application/json; charset=utf-8")
        resp.headers["Content-Disposition"] = f'attachment; filename="{fname}"'
        return resp
    return jsonify(pack)


@app.route("/api/updates/check", methods=["GET"])
def api_updates_check():
    """Compare local version with latest GitHub release (best-effort)."""
    from core.version import get_version
    import re
    local = (get_version() or "").strip().lstrip("v")
    repo = "kingkate2009-droid/ai-switch"
    latest = ""
    notes = ""
    html_url = f"https://github.com/{repo}/releases/latest"
    error = ""
    try:
        r = py_requests.get(
            f"https://api.github.com/repos/{repo}/releases/latest",
            timeout=8,
            headers={"Accept": "application/vnd.github+json", "User-Agent": "ai-switch-update-check"},
        )
        if r.status_code == 200:
            data = r.json() or {}
            latest = str(data.get("tag_name") or data.get("name") or "").strip().lstrip("v")
            notes = str(data.get("body") or "")[:2000]
            html_url = str(data.get("html_url") or html_url)
        else:
            error = f"GitHub HTTP {r.status_code}"
    except Exception as e:
        error = str(e)[:200]

    def _parts(v: str):
        nums = [int(x) for x in re.findall(r"\d+", v or "")]
        while len(nums) < 3:
            nums.append(0)
        return tuple(nums[:3])

    update_available = False
    if latest and local:
        try:
            update_available = _parts(latest) > _parts(local)
        except Exception:
            update_available = latest != local

    return jsonify({
        "local": local,
        "latest": latest,
        "update_available": update_available,
        "html_url": html_url,
        "notes": notes,
        "error": error,
        "repo": repo,
    })


@app.route("/api/audit", methods=["GET"])
def api_audit_log():
    limit = min(int(request.args.get("limit", "100") or 100), 500)
    ev = list_events(limit=limit)
    return jsonify({"events": ev, "count": len(ev)})


# ── Providers ──────────────────────────────────────────────

@app.route("/api/providers", methods=["GET"])
def api_list_providers():
    return jsonify({"providers": get_providers()})


@app.route("/api/providers/recognize", methods=["POST"])
def api_recognize_provider():
    data = request.get_json() or {}
    text = data.get("text", "")
    matched = recognize_provider(text)
    if matched:
        return jsonify(matched)
    return jsonify(None)


# ── Backends ───────────────────────────────────────────────

@app.route("/api/backends", methods=["GET"])
def api_list_backends():
    from core.data import get_backend_config
    backends = []
    for name, adapter in get_all_backends().items():
        backends.append({
            "name": adapter.name,
            "display_name": adapter.display_name,
            "status": adapter.get_status(),
            "version": adapter.get_version(),
            "config_files": adapter.config_files,
            "supports_byok": adapter.supports_byok,
            "supports_provider_import": adapter.supports_provider_import,
            "supports_active_switch": bool(getattr(adapter, "supports_active_switch", False)),
            "config": get_backend_config(adapter.name),
        })
    return jsonify({"backends": backends})


@app.route("/api/backends/<name>", methods=["GET"])
def api_get_backend(name):
    adapter = get_backend(name)
    if not adapter:
        return jsonify({"error": "not found"}), 404
    from core.data import get_backend_config
    config = get_backend_config(adapter.name)
    return jsonify({
        "name": adapter.name,
        "display_name": adapter.display_name,
        "status": adapter.get_status(),
        "version": adapter.get_version(),
        "config_files": adapter.config_files,
        "supports_byok": adapter.supports_byok,
        "supports_provider_import": adapter.supports_provider_import,
        "supports_active_switch": bool(getattr(adapter, "supports_active_switch", False)),
        "config": config,
    })


@app.route('/api/backends/<name>/provider-import', methods=['GET', 'POST'])
def api_backend_provider_import(name):
    from core.desktop_imports import choices, export_provider
    adapter = get_backend(name)
    if not adapter or not adapter.supports_provider_import:
        return jsonify(error='Unsupported desktop client'), 404
    if request.method == 'GET':
        result = {'items': choices(name)}
    else:
        body = request.get_json(silent=True)
        if (not isinstance(body, dict) or set(body) - {'vendor_id', 'key_id', 'endpoint', 'confirm'}
                or body.get('confirm') is not True
                or any(not isinstance(body.get(k), str) or not body[k] for k in ('vendor_id', 'key_id'))
                or not isinstance(body.get('endpoint', ''), str)):
            return jsonify(error='Select vendor_id/key_id and confirm credential export'), 400
        try:
            result = export_provider(name, body['vendor_id'], body['key_id'], body.get('endpoint', ''))
        except LookupError:
            return jsonify(error='Vendor or key not found'), 404
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
    response = jsonify(result)
    response.headers['Cache-Control'] = 'no-store'
    response.headers['Referrer-Policy'] = 'no-referrer'
    return response


@app.route('/api/tool-profiles', methods=['GET', 'POST'])
def api_tool_profiles():
    from core import tool_profiles
    try:
        if request.method == 'GET':
            return jsonify(tool_profiles.catalog())
        return jsonify(tool_profiles.change(request.get_json(silent=True)))
    except tool_profiles.Conflict as exc:
        return jsonify(error=str(exc)), 409
    except (ValueError, OSError, TypeError):
        return jsonify(error='invalid_or_unavailable_profile'), 400


@app.route("/api/backends/<name>/sync-config", methods=["PUT"])
def api_save_backend_sync_config(name):
    adapter = get_backend(name)
    if not adapter:
        return jsonify({"error": "not found"}), 404
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify({'error': 'JSON object required'}), 400
    from core.tool_profiles import owns
    if owns(adapter.name) and ('gateway_sync' in body or body.get('disabled')):
        return jsonify(error='restore_profile_first'), 409
    from core.data import get_backend_config, save_backend_config
    config = dict(get_backend_config(adapter.name))
    if 'gateway_sync' in body:
        from core.gateway_sync import normalize_config, plan
        try:
            gateway_config = normalize_config(adapter.name, body['gateway_sync'])
            plan(adapter.name, gateway_config)
        except ValueError as exc:
            return jsonify({'error': str(exc)}), 400
        config['gateway_sync'] = gateway_config
    if "disabled" in body:
        config["disabled"] = body["disabled"]
    if "sync_vendors" in body:
        config["sync_vendors"] = body["sync_vendors"]
    save_backend_config(adapter.name, config)
    results = reconcile_all()
    result = results.get(adapter.name) or {}
    if result and not result.get('ok') and not result.get('skipped'):
        return jsonify({'success': False, 'config': config, 'error': result.get('error'), 'sync_result': result}), 500
    return jsonify({"success": True, "config": config, 'sync_result': result})


@app.route('/api/backends/<name>/gateway-sync', methods=['GET', 'POST'])
def api_backend_gateway_sync(name):
    adapter = get_backend(name)
    if not adapter:
        return jsonify({'error': 'not found'}), 404
    from core.gateway_sync import choices, preview, TOOL_PROTOCOLS, model_suggestions
    if request.method == 'GET' and 'model_owner' in request.args:
        return jsonify(models=model_suggestions(name, request.args['model_owner'], request.args.get('q','')[:200]))
    body = request.get_json(silent=True) if request.method == 'POST' else None
    if request.method == 'POST' and not isinstance(body, dict):
        return jsonify({'error': 'JSON object required'}), 400
    result = preview(name, {'gateway_sync': body} if body is not None else None)
    result.update(choices=choices(name), installed=adapter.is_installed())
    if request.method == 'GET' and name in TOOL_PROTOCOLS:
        from core.downstream import list_downstream_keys
        result.update(model_protocols=TOOL_PROTOCOLS[name], model_owners=[
            {'id': str(k['id']), 'name': k.get('name') or str(k['id'])} for k in list_downstream_keys()
            if k.get('enabled') is not False])
    return jsonify(result)


@app.route("/api/backend-header-profiles", methods=["GET"])
def api_backend_header_profiles():
    from core.backend_headers import get_header_profile
    return jsonify({"profiles": [
        {"name": name, "display_name": adapter.display_name, **get_header_profile(name)}
        for name, adapter in get_all_backends().items()
    ]})


@app.route("/api/backends/<name>/request-headers", methods=["GET", "PUT"])
def api_backend_request_headers(name):
    if not get_backend(name):
        return jsonify({"error": "not found"}), 404
    from core.backend_headers import get_header_profile, save_header_profile
    if request.method == "GET":
        return jsonify(get_header_profile(name))
    body = request.get_json(silent=True)
    if not isinstance(body, dict) or "headers" not in body:
        return jsonify({"error": "headers is required"}), 400
    try:
        return jsonify(save_header_profile(name, body["headers"]))
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400


@app.route("/api/backends/<name>/config", methods=["GET"])
def api_read_backend_config(name):
    adapter = get_backend(name)
    if not adapter:
        return jsonify({"error": "not found"}), 404
    file_path = request.args.get("path", "")
    if not file_path:
        return jsonify({"error": "path query parameter required"}), 400
    path = os.path.expanduser(file_path)
    valid = any(os.path.expanduser(cf["path"]) == path for cf in adapter.config_files)
    if not valid:
        return jsonify({"error": "invalid config file path"}), 400
    if not os.path.isfile(path):
        return jsonify({"error": "file not found", "path": file_path}), 404
    try:
        with open(path) as f:
            content = f.read()
        return jsonify({"path": file_path, "content": content})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/backends/<name>/config", methods=["PUT"])
def api_write_backend_config(name):
    adapter = get_backend(name)
    if not adapter:
        return jsonify({"error": "not found"}), 404
    data = request.get_json() or {}
    file_path = data.get("path", "")
    content = data.get("content", "")
    if not file_path:
        return jsonify({"error": "path is required"}), 400
    path = os.path.expanduser(file_path)
    valid = any(os.path.expanduser(cf["path"]) == path for cf in adapter.config_files)
    if not valid:
        return jsonify({"error": "invalid config file path"}), 400
    try:
        # Backup
        if os.path.isfile(path):
            backup = path + ".bak"
            import shutil
            shutil.copy2(path, backup)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(content)
        return jsonify({"success": True, "path": file_path})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ── Active provider switch (Codex / OpenCode / Claude Code / …) ──

@app.route("/api/backends/<name>/providers", methods=["GET"])
def api_backend_list_providers(name):
    """List switchable providers/slots for a backend that supports active switch."""
    adapter = get_backend(name)
    if not adapter:
        return jsonify({"error": "backend not found"}), 404
    if not getattr(adapter, "supports_active_switch", False):
        return jsonify({"error": "active switch not supported", "supports_active_switch": False}), 400

    from core.data import get_backend_config
    if (get_backend_config(adapter.name).get('gateway_sync') or {}).get('mode') == 'gateway':
        return jsonify({'error': 'Choose the default group in gateway sync settings, or return to direct sync first'}), 409
    try:
        providers = adapter.list_providers() or []
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    try:
        active = adapter.get_active_provider() or {}
    except Exception:
        active = {}
    return jsonify({
        "backend": name,
        "supports_active_switch": True,
        "providers": providers,
        "active_provider": active.get("active_provider", ""),
        "active": active,
    })


@app.route("/api/backends/<name>/switch-provider", methods=["POST"])
def api_backend_switch_provider(name):
    """Switch active provider/slot.

    Body: { "provider_id": "..." } or { "vendor_id": "...", "key_id": "optional" }
    """
    adapter = get_backend(name)
    if not adapter:
        return jsonify({"error": "backend not found"}), 404
    if not getattr(adapter, "supports_active_switch", False):
        return jsonify({"error": "active switch not supported", "supports_active_switch": False}), 400

    from core.data import get_backend_config
    if (get_backend_config(adapter.name).get('gateway_sync') or {}).get('mode') == 'gateway':
        return jsonify({'error': 'Choose the default group in gateway sync settings, or return to direct sync first'}), 409

    body = request.get_json() or {}
    provider_id = body.get("provider_id", "")
    vendor_id = body.get("vendor_id", "")
    key_id = body.get("key_id", "")
    if not provider_id and not vendor_id:
        return jsonify({"error": "provider_id or vendor_id required"}), 400

    try:
        result = adapter.switch_provider(
            provider_id=provider_id,
            vendor_id=vendor_id,
            key_id=key_id,
        ) or {}
    except Exception as e:
        log.exception("switch_provider failed for %s", name)
        return jsonify({"success": False, "error": str(e)}), 500

    if result.get("success"):
        log_event("backend.switch_provider", backend=name, provider=result.get("active_provider"))
        return jsonify(result)
    return jsonify(result if "error" in result else {**result, "error": result.get("message") or "switch failed"}), 400


# Legacy Codex aliases
@app.route("/api/backends/codex-cli/providers", methods=["GET"])
def api_codex_list_providers():
    return api_backend_list_providers("codex-cli")


@app.route("/api/backends/codex-cli/switch-provider", methods=["POST"])
def api_codex_switch_provider():
    return api_backend_switch_provider("codex-cli")


# ── Vendors ────────────────────────────────────────────────



@app.route("/api/vendors/export", methods=["GET"])
def api_vendors_export_csv():
    """Export all vendors and keys as CSV (secrets included — local tool)."""
    import csv
    import io
    from core.data import get_vendors
    from core.health_checker import get_all_health_status
    from core.audit import log_event

    fmt = (request.args.get("format") or "csv").lower()
    vendors = get_vendors()
    health = get_all_health_status()
    rows = []
    for v in vendors:
        for k in v.get("keys") or []:
            h = health.get(f"{v.get('id')}:{k.get('id')}") or {}
            rows.append({
                "vendor_id": v.get("id"),
                "vendor_name": v.get("name"),
                "provider": v.get("provider"),
                "api_url": v.get("api_url"),
                "endpoint_type": v.get("endpoint_type"),
                "key_id": k.get("id"),
                "key_name": k.get("name"),
                "api_key": k.get("api_key"),
                "enabled": "1" if k.get("enabled", True) else "0",
                "default_model": k.get("default_model") or "",
                "models": ",".join(
                    (m.get("id") if isinstance(m, dict) else str(m))
                    for m in (k.get("models") or [])
                ),
                "healthy": "" if h.get("healthy") is None else ("1" if h.get("healthy") else "0"),
                "latency_ms": h.get("latency_ms") or "",
                "error": (h.get("error") or "")[:300],
                "checked_at": h.get("checked_at") or "",
            })
    log_event("vendors.export", format=fmt, rows=len(rows))
    if fmt == "json":
        body = json.dumps({"count": len(rows), "rows": rows}, ensure_ascii=False, indent=2)
        resp = make_response(body)
        resp.headers["Content-Type"] = "application/json; charset=utf-8"
        resp.headers["Content-Disposition"] = "attachment; filename=vendors-keys.json"
        return resp

    fields = [
        "vendor_id", "vendor_name", "provider", "api_url", "endpoint_type",
        "key_id", "key_name", "api_key", "enabled", "default_model", "models",
        "healthy", "latency_ms", "error", "checked_at",
    ]
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=fields, extrasaction="ignore")
    w.writeheader()
    for r in rows:
        w.writerow(r)
    resp = make_response(buf.getvalue())
    resp.headers["Content-Type"] = "text/csv; charset=utf-8"
    resp.headers["Content-Disposition"] = "attachment; filename=vendors-keys.csv"
    return resp


def _slim_key_for_list(key: dict) -> dict:
    """Drop bulky nested maps from list payloads so the vendors page stays fast."""
    if not isinstance(key, dict):
        return key
    out = dict(key)
    # Keep counts / presence flags; full maps load on demand in key/model UI
    caps = out.get("endpoint_capabilities")
    if isinstance(caps, dict):
        out["endpoint_capabilities_count"] = len(caps)
        # Keep only a tiny preview for the currently relevant models if small
        if len(caps) <= 8:
            pass  # small enough to keep
        else:
            out.pop("endpoint_capabilities", None)
    mh = out.get("model_health")
    if isinstance(mh, dict) and len(mh) > 12:
        out["model_health_count"] = len(mh)
        # Keep failed entries too: their raw SSL/HTTP/model errors are needed
        # for diagnosis after the list page reloads.
        slim_mh = {
            mid: rec for mid, rec in mh.items()
            if isinstance(rec, dict)
        }
        if len(slim_mh) <= 12:
            out["model_health"] = slim_mh
        else:
            out.pop("model_health", None)
    qs = out.get("quality_scores")
    if isinstance(qs, dict):
        out["quality_scores_count"] = len(qs)
        if len(qs) > 20:
            out.pop("quality_scores", None)
        else:
            summaries = {}
            for model_id, record in qs.items():
                summary = dict(record) if isinstance(record, dict) else {}
                summary.pop("results", None)
                summary.pop("_regression_state", None)
                summaries[str(model_id)] = summary
            out["quality_scores"] = summaries
    # Never send full secrets larger than needed — UI masks anyway
    out["pricing"] = _key_pricing_summary(out)
    # Expose whether a balance access token is configured, never the token itself
    if "access_token" in out:
        out["access_token_set"] = bool(str(out.pop("access_token") or "").strip())
    return out


def _key_pricing_summary(key: dict) -> dict:
    """Return per-model pricing rates for a key's models, using the pricing table."""
    try:
        from core.pricing import _rates_table
        table = _rates_table()
        out = {}
        models = key.get("models") or []
        if not models:
            return out
        for m in models:
            mid = m if isinstance(m, str) else (m.get("id") or m.get("name") or "")
            if not mid:
                continue
            rates = _lookup_rate(mid, table)
            if rates:
                out[mid] = {"input": rates[0], "output": rates[1]}
        return out
    except Exception:
        return {}


def _lookup_rate(model: str, table: dict) -> tuple:
    """Look up (input_rate, output_rate) for a model from the pricing table."""
    mid = (model or "").strip().lower()
    if not mid or not table:
        return None
    if "/" in mid:
        mid = mid.rsplit("/", 1)[-1]
    if mid in table:
        return table[mid]
    best = ""
    rates = None
    for key, val in table.items():
        if mid.startswith(key) and len(key) > len(best):
            best = key
            rates = val
    if not best:
        for key, val in table.items():
            if key in mid and len(key) > len(best):
                best = key
                rates = val
    return rates


def _vendor_list_view(vendor: dict) -> dict:
    from core.browser_checkin import supports_browser_checkin
    from core.providers import official_vendor_info
    item = dict(vendor)
    item.update(official_vendor_info(vendor))
    item["supports_browser_checkin"] = supports_browser_checkin(vendor)
    return item


def _slim_vendor_for_list(vendor: dict) -> dict:
    if not isinstance(vendor, dict):
        return vendor
    out = dict(vendor)
    keys = out.get("keys")
    if isinstance(keys, list):
        out["keys"] = [_slim_key_for_list(k) for k in keys]
    # Never echo the vendor-level system access token; expose a presence flag.
    if "access_token" in out:
        out["access_token_set"] = bool(str(out.pop("access_token") or "").strip())
    accounts = out.get("checkin_accounts")
    if isinstance(accounts, list):
        # Login credentials are never returned from general vendor endpoints.
        out["checkin_accounts"] = [{k: value for k, value in account.items()
                                    if k not in ("password", "_secrets_locked")}
                                   for account in accounts if isinstance(account, dict)]
    return out


def _public_checkin_account(account):
    allowed = ('url', 'username_selector', 'password_selector', 'submit_selector', 'identity_selector')
    login = account.get('login') if isinstance(account, dict) else None
    result = {key: account[key] for key in ('id', 'name', 'username', 'enabled', 'created_at',
                                           'checkin_log', 'checkin_last')
              if isinstance(account, dict) and key in account}
    if isinstance(login, dict):
        result['login'] = {key: login[key] for key in allowed if isinstance(login.get(key), str)}
    return result


@app.after_request
def _protect_checkin_account_credentials(response):
    # Legacy create/archive/merge routes may return raw vendor dictionaries.
    # Scrub every ordinary JSON API response, not just the vendor detail view.
    if (response.is_json and request.path.startswith('/api/')
            and request.path not in ('/api/backup/export', '/api/profiles/export')):
        from core.quality_regression import PRIVATE_FIELDS

        def scrub(value):
            if isinstance(value, list):
                return [scrub(item) for item in value]
            if isinstance(value, dict):
                return {key: ([_public_checkin_account(row) for row in item if isinstance(row, dict)]
                              if key == 'checkin_accounts' and isinstance(item, list) else scrub(item))
                        for key, item in value.items() if key not in PRIVATE_FIELDS}
            return value
        response.set_data(app.json.dumps(scrub(response.get_json())))
    return response


@app.route("/api/vendors", methods=["GET"])
def api_list_vendors():
    vendors = get_vendors()
    vtype = (request.args.get("vtype") or "").strip().lower()
    if vtype in ("public", "relay", "key"):
        vendors = [v for v in vendors if (v.get("vtype") or "") == vtype]
    slim = []
    for vendor in vendors:
        slim.append(_slim_vendor_for_list(_vendor_list_view(vendor)))
    health = get_all_health_status()
    # Health cache can be large; keep list view fields only
    health_slim = {}
    for ck, row in (health or {}).items():
        if not isinstance(row, dict):
            health_slim[ck] = row
            continue
        health_slim[ck] = _health_detail(row)
    return jsonify({"vendors": slim, "health": health_slim})


def _health_detail(row):
    return {
            "vendor_id": row.get("vendor_id"),
            "key_id": row.get("key_id"),
            "healthy": row.get("healthy"),
            "latency_ms": row.get("latency_ms"),
            "error": (str(row.get("error") or "")[:200] or None),
            "raw_error": row.get("raw_error") or row.get("error"),
            "raw_results": row.get("raw_results") or row.get("check_layers", {}).get("model_endpoints", {}).get("results", []),
            "error_code": row.get("error_code"),
            "error_label": row.get("error_label"),
            "checked_at": row.get("checked_at"),
            "message": row.get("message"),
            "used_model": row.get("used_model"),
        }


@app.get('/api/vendors/summary')
def api_vendor_summary():
    from core.providers import official_vendor_info
    from core.vendor_activity import usage_ranking
    vendors, health = [], {}
    status = get_all_health_status() or {}
    inventory = get_vendors()
    activity = usage_ranking(v['id'] for v in inventory)
    for v in inventory:
        item = {f: v[f] for f in ('id', 'name', 'provider', 'api_url', 'tags', 'vtype') if f in v}
        item.update(official_vendor_info(v), keys=[])
        item['usage_activity'] = activity.get(str(v['id']), {'count': 0, 'last_used_at': ''})
        for k in v.get('keys') or []:
            ck = f"{v['id']}:{k['id']}"
            h = status.get(ck) or {}
            disabled = set() if k.get('skip_health_monitoring') else set(k.get('disabled_models') or [])
            usable = bool(k.get('api_key') and (h.get('healthy') is True or any(
                m not in disabled and isinstance(result, dict) and result.get('healthy') is True
                for m, result in (k.get('model_health') or {}).items())))
            item['keys'].append(dict(id=k['id'], name=k.get('name'), enabled=k.get('enabled', True), usable=usable))
            if h:
                health[ck] = dict(healthy=h.get('healthy'), error=str(h.get('error') or h.get('message') or '')[:200])
        vendors.append(item)
    return jsonify(vendors=vendors, health=health)


@app.get('/api/vendors/<vendor_id>/detail')
def api_vendor_detail(vendor_id):
    v = get_vendor(vendor_id)
    if not v or v.get('archived'):
        return jsonify(error='Vendor not found'), 404
    vendor = _vendor_list_view(v)
    vendor['keys'] = [k for k in v.get('keys') or [] if not k.get('archived')]
    status = get_all_health_status() or {}
    health = {}
    for k in vendor['keys']:
        ck = f"{vendor_id}:{k['id']}"
        if isinstance(status.get(ck), dict):
            health[ck] = _health_detail(status[ck])
    return jsonify(vendor=_slim_vendor_for_list(vendor), health=health)


# ── OAuth / login-state accounts ───────────────────────────

def _account_providers_meta():
    from core import account_oauth
    from core import account_adapters
    from core.accounts import PROVIDERS, PROVIDER_LABELS
    meta = []
    for p in PROVIDERS:
        adapter = account_adapters.get(p)
        entry = {
            "provider": p,
            "label": PROVIDER_LABELS.get(p, p),
            "supports_login": account_oauth.supports_login(p),
            "supports_switch": bool(adapter and adapter.supports_switch),
            "installed": bool(adapter and adapter.detect()),
            "install_hint": (adapter.install_hint if adapter else ""),
            "credential_path": "",
        }
        if adapter:
            path = adapter.credential_path()
            entry["credential_path"] = str(path) if path else ""
        meta.append(entry)
    return meta


@app.route("/api/accounts", methods=["GET"])
def api_list_accounts():
    """List stored OAuth/login accounts (secrets never leave the server)."""
    from core.accounts import list_accounts, public_view, stats
    from core.account_pool import pool_snapshot

    provider = (request.args.get("provider") or "").strip()
    rows = list_accounts(provider)
    return jsonify({
        "accounts": [public_view(a) for a in rows],
        "stats": stats(list_accounts()),
        "providers": _account_providers_meta(),
        "pool": pool_snapshot(rows),
    })


@app.route("/api/accounts/parse", methods=["POST"])
def api_accounts_parse():
    """Preview-parse pasted credentials without importing."""
    from core.account_import import parse_accounts

    body = request.get_json(silent=True) or {}
    text = str(body.get("text") or "")
    hint = str(body.get("provider") or "")
    result = parse_accounts(text, hint)
    items = []
    for it in result.get("items") or []:
        f = it.get("fields") or {}
        items.append({
            "provider": it.get("provider"),
            "label": it.get("label"),
            "email": f.get("email") or "",
            "account_id": f.get("account_id") or "",
            "project_id": f.get("project_id") or "",
            "plan_type": f.get("plan_type") or "",
            "source_name": it.get("source_name") or "",
            "has_refresh_token": bool(f.get("refresh_token")),
            "error": it.get("error"),
        })
    return jsonify({"items": items, "errors": result.get("errors") or [], "count": result.get("count") or 0})


@app.route("/api/accounts/import", methods=["POST"])
def api_accounts_import():
    """Import OAuth/login credentials (raw text or pre-parsed entries)."""
    from core.account_import import parse_accounts
    from core.accounts import add_account

    body = request.get_json(silent=True) or {}
    text = str(body.get("text") or "")
    hint = str(body.get("provider") or "")
    if not text.strip() and not body.get("entries"):
        return jsonify({"error": "text is required"}), 400

    parsed = parse_accounts(text, hint) if text.strip() else {"items": [], "errors": []}
    items = list(parsed.get("items") or [])
    for entry in body.get("entries") or []:
        if isinstance(entry, dict):
            items.append({"provider": entry.get("provider"), "fields": entry, "source_name": "entry"})

    created = updated = 0
    results = []
    errors = list(parsed.get("errors") or [])
    for it in items:
        try:
            res = add_account(it.get("fields") or {})
            if res.get("created"):
                created += 1
            else:
                updated += 1
            results.append({"provider": it.get("provider"), "label": it.get("label"), "updated": not res.get("created")})
        except Exception as e:
            errors.append({"source_name": it.get("source_name") or "", "error": str(e)})

    log_event("accounts.import", created=created, updated=updated, errors=len(errors))
    return jsonify({"created": created, "updated": updated, "results": results, "errors": errors, "count": len(items)})


@app.route("/api/accounts/<account_id>", methods=["PATCH"])
def api_update_account(account_id):
    from core.accounts import update_account, get_account, public_view

    if not get_account(account_id):
        return jsonify({"error": "not found"}), 404
    body = request.get_json(silent=True) or {}
    fields = {}
    if "label" in body:
        fields["label"] = str(body.get("label") or "")
    if "notes" in body:
        fields["notes"] = str(body.get("notes") or "")
    if "status" in body and str(body.get("status")) in ("active", "disabled", "expired"):
        fields["status"] = str(body.get("status"))
    updated = update_account(account_id, **fields)
    return jsonify(public_view(updated) if updated else {"error": "not found"})


@app.route("/api/accounts/<account_id>", methods=["DELETE"])
def api_delete_account(account_id):
    from core.accounts import delete_account

    ok = delete_account(account_id)
    if not ok:
        return jsonify({"error": "not found"}), 404
    log_event("accounts.delete", account_id=str(account_id))
    return jsonify({"ok": True})


@app.route("/api/accounts/<account_id>/quota", methods=["POST"])
def api_account_quota(account_id):
    from core.account_pool import refresh_and_store_singleflight

    snapshot = refresh_and_store_singleflight(account_id)
    if snapshot.get("error") and snapshot.get("error") == "账号不存在":
        return jsonify({"error": "not found"}), 404
    return jsonify({"quota": snapshot})


@app.route("/api/accounts/<account_id>/activate", methods=["POST"])
def api_activate_account(account_id):
    """Switch this account into its tool — the actual 换号.

    Writes the account's credential into the tool's own store (Keychain,
    ``auth.json``, ``state.vscdb``, ...) after backing the previous file up.
    """
    from core import account_adapters
    from core.accounts import get_account, public_view

    account = get_account(account_id)
    if not account:
        return jsonify({"error": "not found"}), 404
    try:
        result = account_adapters.switch(account)
    except account_adapters.SwitchError as e:
        log_event("accounts.activate_failed", account_id=str(account_id), error=str(e)[:160])
        return jsonify({"error": str(e)}), 400
    except Exception as e:  # noqa: BLE001
        log_event("accounts.activate_failed", account_id=str(account_id), error=str(e)[:160])
        return jsonify({"error": f"切换失败: {e}"}), 500
    log_event(
        "accounts.activate",
        account_id=str(account_id),
        provider=account.get("provider"),
        target=result.get("target"),
    )
    return jsonify({"ok": True, "result": result, "account": public_view(account)})


@app.route("/api/accounts/detect", methods=["POST"])
def api_accounts_detect():
    """Probe the local tools for their *currently active* login.

    Explicit user action on purpose: on macOS reading Claude Code's credential
    can pop a Keychain access prompt.
    """
    from core import account_adapters

    body = request.get_json(silent=True) or {}
    only = account_adapters.norm(str(body.get("provider") or "")) if body.get("provider") else ""
    out = {}
    for adapter in account_adapters.all_adapters():
        if only and adapter.provider != only:
            continue
        installed = adapter.detect()
        fields = None
        # Only probe tools that are actually present; a bulk probe must not
        # touch a Keychain (which can prompt) for tools the user does not have.
        if installed or (only and adapter.provider == only):
            try:
                fields = adapter.read()
            except Exception:  # noqa: BLE001 - a probe must never 500
                fields = None
        out[adapter.provider] = {
            "provider": adapter.provider,
            "label": adapter.label,
            "installed": installed,
            "logged_in": bool(fields),
            "email": (fields or {}).get("email", ""),
            "account_id": (fields or {}).get("account_id", ""),
            "plan_type": (fields or {}).get("plan_type", ""),
            "credential_path": str(adapter.credential_path() or ""),
            "supports_switch": adapter.supports_switch,
            "install_hint": adapter.install_hint,
        }
    return jsonify({"detected": out})


@app.route("/api/accounts/quota/refresh", methods=["POST"])
def api_accounts_quota_refresh_all():
    from concurrent.futures import ThreadPoolExecutor, as_completed
    from core.accounts import list_accounts
    from core.account_pool import refresh_and_store_singleflight

    rows = list_accounts()
    done = {}
    if rows:
        with ThreadPoolExecutor(max_workers=min(5, len(rows))) as ex:
            futs = {ex.submit(refresh_and_store_singleflight, str(a.get("id"))): a for a in rows}
            for fut in as_completed(futs):
                a = futs[fut]
                try:
                    done[str(a.get("id"))] = fut.result()
                except Exception as e:
                    done[str(a.get("id"))] = {"status": "error", "lastError": str(e)[:160]}
    return jsonify({"results": done, "count": len(done)})


@app.route("/api/accounts/pool", methods=["GET"])
def api_accounts_pool():
    from core.account_pool import pool_snapshot
    provider = str(request.args.get("provider") or "").strip()
    return jsonify(pool_snapshot(provider=provider))


@app.route("/api/accounts/pool/plan", methods=["GET"])
def api_accounts_pool_plan():
    """Return a secret-free account choice without switching or dispatching."""
    from core.account_pool import selection_plan
    from core.accounts import list_accounts

    provider = str(request.args.get("provider") or "").strip()
    if not provider:
        return jsonify({"error": "provider is required", "dispatch_ready": False}), 400
    current = str(request.args.get("current_account_id") or "").strip()
    return jsonify(selection_plan(list_accounts(migrate=False), provider=provider, current_account_id=current))


@app.route("/api/accounts/pool/rotation-plan", methods=["POST"])
def api_accounts_pool_rotation_plan():
    """Preview a rotation using either simulation or local completed history."""
    from core.account_rotation import rotation_plan
    from core.account_rotation_history import RotationHistoryUnavailable, read_rotation_history
    from core.accounts import list_accounts

    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify({"error": "JSON object required", "dispatch_ready": False}), 400
    provider = str(body.get("provider") or "").strip()
    if not provider:
        return jsonify({"error": "provider is required", "dispatch_ready": False}), 400
    history_source = body.get("history_source", "caller")
    if history_source not in ("caller", "persisted"):
        return jsonify({"error": "history_source must be caller or persisted", "dispatch_ready": False}), 400
    if history_source == "persisted" and "switch_history" in body:
        return jsonify({"error": "persisted history cannot be combined with switch_history", "dispatch_ready": False}), 400
    try:
        history, now = body.get("switch_history", []), None
        if history_source == "persisted":
            history, now = read_rotation_history(provider)
        result = rotation_plan(
            list_accounts(migrate=False),
            provider=provider,
            current_account_id=str(body.get("current_account_id") or "").strip(),
            enabled=body.get("enabled", False),
            cooldown_seconds=body.get("cooldown_seconds", 300),
            max_switches_per_hour=body.get("max_switches_per_hour", 3),
            switch_history=history,
            now=now,
        )
    except RotationHistoryUnavailable:
        return jsonify({"error": "rotation_history_unavailable", "dispatch_ready": False}), 503
    except ValueError as exc:
        return jsonify({"error": str(exc), "dispatch_ready": False}), 400
    if history_source == "persisted":
        result["history_source"] = "persisted"
    return jsonify(result)


@app.route("/api/accounts/pool/request-preflight", methods=["POST"])
def api_accounts_pool_request_preflight():
    """Diagnose request metadata without loading accounts or credentials."""
    from core.account_request import request_preflight

    if request.content_length is not None and request.content_length > 8192:
        return jsonify({"error": "request body too large", "dispatch_ready": False}), 413
    try:
        result = request_preflight(request.get_json(silent=True))
    except ValueError as exc:
        return jsonify({"error": str(exc), "dispatch_ready": False}), 400
    return jsonify(result)


@app.route("/api/accounts/oauth/start", methods=["POST"])
def api_accounts_oauth_start():
    from core import account_oauth

    body = request.get_json(silent=True) or {}
    provider = str(body.get("provider") or "").strip().lower()
    try:
        info = account_oauth.start_login(provider)
    except Exception as e:
        return jsonify({"error": str(e)}), 400
    log_event("accounts.oauth_start", provider=provider)
    return jsonify(info)


@app.route("/api/accounts/oauth/status", methods=["GET"])
def api_accounts_oauth_status():
    from core import account_oauth

    state = (request.args.get("state") or "").strip()
    if not state:
        return jsonify({"error": "state is required"}), 400
    return jsonify(account_oauth.get_login_status(state))


@app.route("/api/balances", methods=["GET"])
def api_list_balances():
    """Fetch balances for all vendor keys (with caching).

    Query params:
      - force=1       bypass cache
      - clear_cache=1 clear cache first
      - vendor_id=xx  limit to one vendor
      - cached_only=1 only return already-cached results (never hit network)
      - timeout=N     max seconds to wait for all fetches (default 20)
    """
    from concurrent.futures import ThreadPoolExecutor, as_completed

    from core.balance import (
        clear_balance_cache,
        get_balance_for_key,
        get_cached_balance,
    )

    if request.args.get("clear_cache") in ("1", "true"):
        clear_balance_cache()

    cached_only = request.args.get("cached_only") in ("1", "true", "yes")
    force = request.args.get("force", "0") in ("1", "true", "yes")
    vendor_filter = (request.args.get("vendor_id") or "").strip()
    try:
        max_wait = float(request.args.get("timeout") or 20)
    except ValueError:
        max_wait = 20.0
    max_wait = max(1.0, min(max_wait, 60.0))

    vendors = get_vendors()
    if vendor_filter:
        vendors = [v for v in vendors if str(v.get("id")) == vendor_filter]

    targets = []
    for v in vendors:
        for k in v.get("keys", []):
            if not k.get("api_key"):
                continue
            targets.append((v, k))

    results = {}
    pending = []
    for v, k in targets:
        key_id = str(v.get("id", "")) + ":" + str(k.get("id", ""))
        cached = get_cached_balance(
            v.get("provider", ""),
            v.get("api_url", ""),
            k.get("api_key", ""),
            k.get("access_token", ""),
        )
        if cached is not None and not force:
            results[key_id] = cached
            continue
        if cached_only:
            continue
        pending.append((key_id, v, k))

    if pending and not cached_only:
        workers = min(8, len(pending))
        executor = ThreadPoolExecutor(max_workers=workers)
        try:
            futures = {
                executor.submit(get_balance_for_key, v, k, force): key_id
                for key_id, v, k in pending
            }
            try:
                for fut in as_completed(futures, timeout=max_wait):
                    key_id = futures[fut]
                    try:
                        results[key_id] = fut.result()
                    except Exception as exc:
                        results[key_id] = {"error": str(exc)[:200], "available": None}
            except Exception:
                pass
            # Fill in anything that didn't finish in time
            for key_id, v, k in pending:
                if key_id not in results:
                    results[key_id] = {"error": "timeout", "available": None}
        finally:
            executor.shutdown(wait=False)

    return jsonify({"balances": results})


@app.route("/api/vendors", methods=["POST"])
def api_create_vendor():
    data = request.get_json()
    if not data or not data.get("name"):
        return jsonify({"error": "name is required"}), 400
    if "browser_checkin_enabled" in data and not isinstance(data["browser_checkin_enabled"], bool):
        return jsonify({"error": "browser_checkin_enabled must be a boolean"}), 400
    if "checkin_enabled" in data and not isinstance(data["checkin_enabled"], bool):
        return jsonify({"error": "checkin_enabled must be a boolean"}), 400
    if "browser_checkin_script" in data and not isinstance(data["browser_checkin_script"], str):
        return jsonify({"error": "browser_checkin_script must be a string"}), 400
    if len(data.get("browser_checkin_script", "")) > 20000:
        return jsonify({"error": "browser_checkin_script is too long"}), 400
    if "checkin_enabled" in data and not isinstance(data["checkin_enabled"], bool):
        return jsonify({"error": "checkin_enabled must be a boolean"}), 400
    v = add_vendor(
        name=data["name"],
        provider=data.get("provider", "custom"),
        api_url=data.get("api_url", "https://api.openai.com/v1"),
        endpoint_type=data.get("endpoint_type", "openai"),
        thinking_disabled=data.get("thinking_disabled", False),
        proxy_target=data.get("proxy_target", ""),
        tags=data.get("tags"),
        checkin_url=data.get("checkin_url", ""),
        browser_checkin_enabled=data.get("browser_checkin_enabled"),
        vtype=data.get("type") or data.get("vtype", ""),
        headers=data.get("headers"),
    )
    if data.get("browser_checkin_script"):
        v = update_vendor(v["id"], browser_checkin_script=data["browser_checkin_script"]) or v
    log_event("vendor.add", vendor_id=v.get("id"), name=v.get("name"), provider=v.get("provider"))
    return jsonify(v), 201


@app.route("/api/vendors/<vendor_id>", methods=["PUT"])
def api_update_vendor(vendor_id):
    data = request.get_json() or {}
    if "browser_checkin_enabled" in data and not isinstance(data["browser_checkin_enabled"], bool):
        return jsonify({"error": "browser_checkin_enabled must be a boolean"}), 400
    if "checkin_enabled" in data and not isinstance(data["checkin_enabled"], bool):
        return jsonify({"error": "checkin_enabled must be a boolean"}), 400
    if data.get("browser_checkin_enabled") is True:
        vendor = get_vendor(vendor_id)
        from core.browser_checkin import supports_browser_checkin
        candidate = dict(vendor or {}, checkin_url=data.get("checkin_url", (vendor or {}).get("checkin_url")),
                         archived=False, checkin_enabled=True, browser_checkin_enabled=True)
        if not vendor or not supports_browser_checkin(candidate):
            return jsonify({"error": "browser_checkin_unsupported"}), 400
    if "browser_checkin_script" in data and (not isinstance(data["browser_checkin_script"], str)
                                                or len(data["browser_checkin_script"]) > 20000):
        return jsonify({"error": "invalid_browser_checkin_script"}), 400
    # only pass known fields ("type" is accepted as an alias for "vtype")
    allowed = {k: data[k] for k in (
        "name", "provider", "api_url", "endpoint_type",
        "thinking_disabled", "proxy_target", "tags", "checkin_url", "checkin_enabled", "browser_checkin_enabled", "browser_checkin_script",
        "vtype", "archived", "access_token_user_id", "status", "headers",
    ) if k in data}
    if "vtype" not in allowed and "type" in data:
        allowed["vtype"] = data["type"]
    v = update_vendor(vendor_id, **allowed)
    if not v:
        return jsonify({"error": "not found"}), 404
    reconcile_all_async()
    return jsonify(_slim_vendor_for_list(v))


@app.route("/api/vendors/<vendor_id>/checkin-settings", methods=["PATCH"])
def api_update_vendor_checkin_settings(vendor_id):
    body = request.get_json(silent=True) or {}
    fields = {}
    for key in ("checkin_enabled", "browser_checkin_enabled"):
        if key in body:
            if not isinstance(body[key], bool):
                return jsonify({"error": f"{key} must be a boolean"}), 400
            fields[key] = body[key]
    if "browser_checkin_script" in body:
        script = body["browser_checkin_script"]
        if not isinstance(script, str) or len(script) > 20000:
            return jsonify({"error": "invalid_browser_checkin_script"}), 400
        fields["browser_checkin_script"] = script
    if not fields:
        return jsonify({"error": "check-in setting required"}), 400
    vendor = get_vendor(vendor_id)
    if not vendor or vendor.get("archived"):
        return jsonify({"error": "not found"}), 404
    if fields.get("browser_checkin_enabled") is True and not __import__("core.browser_checkin", fromlist=["supports_browser_checkin"]).supports_browser_checkin(vendor):
        return jsonify({"error": "browser_checkin_unsupported"}), 400
    if fields.get("checkin_enabled") is False:
        fields["browser_checkin_enabled"] = False
    elif fields.get("browser_checkin_enabled") is True:
        fields["checkin_enabled"] = True
    updated = update_vendor(vendor_id, **fields)
    return jsonify(_slim_vendor_for_list(_vendor_list_view(updated)))


@app.route("/api/tags", methods=["GET"])
def api_list_tags():
    return jsonify({"tags": list_all_tags()})


@app.route("/api/checkin/vendors", methods=["GET"])
def api_checkin_vendors():
    """List vendors for check-in page.

    Query:
      vendor_id: optional filter by vendor id
      support: all | yes | no  (whether checkin_url is set)
    """
    vendor_id = (request.args.get("vendor_id") or "").strip()
    support = (request.args.get("support") or "all").strip().lower()
    vtype = (request.args.get("vtype") or "").strip().lower()
    if support not in ("all", "yes", "no"):
        support = "all"
    if vtype not in ("public", "relay", "key"):
        vtype = ""
    items = list_checkin_vendors(vendor_id=vendor_id, support=support, vtype=vtype)
    return jsonify({
        "vendors": items,
        "total": len(items),
        "supported": sum(1 for x in items if x.get("supports_checkin")),
        "unsupported": sum(1 for x in items if not x.get("supports_checkin")),
    })


@app.route("/api/models/catalog", methods=["GET"])
def api_models_catalog():
    endpoint = (request.args.get("endpoint") or request.args.get("endpoints") or "").strip()
    modality = (request.args.get("modality") or "").strip()
    vtype = (request.args.get("vtype") or "").strip().lower()
    if vtype not in ("public", "relay", "key"):
        vtype = ""
    return jsonify(get_models_catalog(endpoint=endpoint or None, modality=modality or None, vtype=vtype or None))


@app.route("/api/models/classify-endpoints", methods=["POST"])
def api_models_classify_endpoints():
    """Heuristic endpoint classification for all inventoried models (no network)."""
    from core.data import classify_all_model_endpoints
    result = classify_all_model_endpoints(persist=True)
    log_event("models.classify_endpoints", total=result.get("total"), updated=result.get("updated"))
    return jsonify(result)


@app.route("/api/models/quality-targets", methods=["GET"])
def api_model_quality_targets():
    include_official = request.args.get("include_official", "0") in ("1", "true", "yes")
    targets = list_quality_targets(include_official=include_official)
    return jsonify({"count": len(targets), "targets": targets})


@app.route('/api/prompt-updates', methods=['GET', 'PUT', 'POST'])
def api_prompt_updates():
    from core import prompt_updates as updates
    if request.method == 'GET':
        return jsonify(updates.status())
    if is_read_only():
        return jsonify(error='read_only'), 403
    if request.method == 'POST':
        if not updates.dispatch(manual=True):
            return jsonify(error='Update already running'), 409
        return jsonify(updates.status()), 202
    try:
        return jsonify(updates.configure(request.get_json(silent=True)))
    except ValueError as exc:
        return jsonify(error=str(exc)), 400


@app.get('/api/models/quality-questions')
def api_quality_questions():
    from core.quality_benchmarks import benchmark_catalog
    return jsonify(benchmark_catalog())


@app.route('/api/prompt-center', methods=['GET','POST'])
@app.route('/api/prompt-center/<ident>', methods=['PUT','DELETE'])
@app.post('/api/prompt-center/<ident>/apply')
def api_prompt_center(ident=None):
    from core import prompt_center as pc
    request.max_content_length = 256 * 1024
    if request.method == 'GET':
        return jsonify(items=pc.listing(), engines=pc.ENGINES)
    body = request.get_json(silent=True)
    try:
        if ident and request.method == 'POST':
            return jsonify(path=pc.install(ident, body.get('engine') if isinstance(body,dict) else None))
        return jsonify(id=pc.change(body, ident, request.method=='DELETE'))
    except KeyError:
        return jsonify(error='Template not found'),404
    except ValueError as exc:
        return jsonify(error=str(exc)),400
    except OSError:
        return jsonify(error='Cannot write skill to the selected engine'),409


@app.post('/api/chat/export/<kind>')
def api_chat_export(kind):
    from core.chat_exports import export
    request.max_content_length = 800000
    body = request.get_json(silent=True)
    try:
        raw,mime = export(kind,body.get('text') if isinstance(body,dict) else None)
    except ValueError as exc:
        return jsonify(error=str(exc)),400
    except ImportError:
        return jsonify(error='Install the document export dependencies in requirements.txt'),503
    return Response(raw, mimetype=mime, headers={'Content-Disposition':f'attachment; filename="reply.{kind}"','Cache-Control':'no-store'})


@app.get('/api/scheduled-tasks')
def api_scheduled_tasks():
    from core.scheduled_tasks import tasks, _thread, TYPES
    response = jsonify(items=tasks(summary=request.args.get('view') == 'summary'), scheduler_running=bool(_thread and _thread.is_alive()), prompt_mode='lines', task_types=TYPES)
    response.headers['Cache-Control'] = 'private, no-store'
    return response


@app.post('/api/scheduled-tasks')
@app.put('/api/scheduled-tasks/<ident>')
def api_scheduled_task_save(ident=None):
    from core.scheduled_tasks import save, TaskError
    try:
        return jsonify(save(request.get_json(silent=True), ident)), 200 if ident else 201
    except TaskError as exc:
        return jsonify(error=str(exc)), 403 if str(exc) == 'read_only' else 404 if str(exc) == 'not_found' else 409 if str(exc) == 'task_running' else 400


@app.get('/api/scheduled-tasks/<ident>')
def api_scheduled_task_detail(ident):
    from core.scheduled_tasks import task_detail, TaskError
    try:
        response = jsonify(task_detail(ident))
        response.headers['Cache-Control'] = 'private, no-store'
        return response
    except TaskError as exc:
        return jsonify(error=str(exc)), 404


@app.delete('/api/scheduled-tasks/<ident>')
def api_scheduled_task_delete(ident):
    from core.scheduled_tasks import delete, TaskError
    try:
        delete(ident)
        return jsonify(ok=True)
    except TaskError as exc:
        return jsonify(error=str(exc)), 403 if str(exc) == 'read_only' else 404 if str(exc) == 'not_found' else 409


@app.post('/api/scheduled-tasks/<ident>/pause')
def api_scheduled_task_pause(ident):
    from core.scheduled_tasks import pause, TaskError
    try:
        return jsonify(pause(ident))
    except TaskError as exc:
        return jsonify(error=str(exc)), 403 if str(exc) == 'read_only' else 404 if str(exc) == 'not_found' else 400


@app.post('/api/scheduled-tasks/<ident>/run')
def api_scheduled_task_run(ident):
    from core.scheduled_tasks import run_now, TaskError
    body = request.get_json(silent=True)
    try:
        return jsonify(run_now(ident, isinstance(body, dict) and body.get('cost_confirmed') is True,
                               body.get('revision') if isinstance(body, dict) else None)), 202
    except TaskError as exc:
        return jsonify(error=str(exc)), 403 if str(exc) == 'read_only' else 404 if str(exc) == 'not_found' else 409


@app.post('/api/scheduled-tasks/<ident>/resume')
def api_scheduled_task_resume(ident):
    from core.scheduled_tasks import resume_now, TaskError
    body = request.get_json(silent=True)
    try:
        return jsonify(resume_now(ident, isinstance(body, dict) and body.get('cost_confirmed') is True,
                                  body.get('uncertain_action', 'retry') if isinstance(body, dict) else 'retry',
                                  body.get('expected_target') if isinstance(body, dict) else None,
                                  body.get('revision') if isinstance(body, dict) else None)), 202
    except TaskError as exc:
        return jsonify(error=str(exc)), 403 if str(exc) == 'read_only' else 404 if str(exc) == 'not_found' else 409


@app.post('/api/scheduled-tasks/<ident>/restart')
def api_scheduled_task_restart(ident):
    from core.scheduled_tasks import restart_now, TaskError
    body = request.get_json(silent=True)
    try:
        return jsonify(restart_now(ident, isinstance(body, dict) and body.get('cost_confirmed') is True,
                                   body.get('revision') if isinstance(body, dict) else None)), 202
    except TaskError as exc:
        return jsonify(error=str(exc)), 403 if str(exc) == 'read_only' else 404 if str(exc) == 'not_found' else 409


@app.post('/api/scheduled-tasks/debug-step')
def api_debug_workflow_step():
    from core.scheduled_tasks import debug_step, TaskError
    try:
        response = jsonify(debug_step(request.get_json(silent=True)))
        response.headers['Cache-Control'] = 'private, no-store'
        return response
    except TaskError as exc:
        return jsonify(error=str(exc)), 403 if str(exc) == 'read_only' else 400


@app.post('/api/scheduled-tasks/directories')
def api_scheduled_task_directories():
    from core.scheduled_tasks import directories, TaskError
    body = request.get_json(silent=True)
    try:
        response = jsonify(directories(body.get('path') if isinstance(body, dict) else None))
        response.headers['Cache-Control'] = 'private, no-store'
        return response
    except TaskError as exc:
        return jsonify(error=str(exc)), 400


@app.route("/api/chat/targets", methods=["GET"])
def api_chat_targets():
    from core.chat import targets, gateway_targets, MODES
    mode = request.args.get('mode', 'text')
    if mode not in MODES:
        return jsonify({'error': 'Invalid mode'}), 400
    return jsonify({"targets": targets(mode) + gateway_targets(mode)})


@app.post('/api/chat/documents/<kind>')
def api_chat_document(kind):
    from core.chat_documents import DocumentError, MAX_BYTES, extract
    request.max_content_length = MAX_BYTES
    if request.mimetype != 'application/octet-stream':
        return jsonify(error='docInvalid'), 415
    try:
        text = extract(kind, request.get_data(cache=False))
    except DocumentError as exc:
        code = str(exc)
        return jsonify(error=code), {'docBusy': 429, 'docLimit': 413, 'docParser': 503}.get(code, 422)
    res = jsonify(text=text)
    res.cache_control.no_store = True
    return res


@app.route("/api/chat/stream", methods=["POST"])
def api_chat_stream():
    from core.chat import prepare, stream_chat, stream_gateway
    from flask import Response, stream_with_context
    request.max_content_length = 24 * 1024 * 1024
    body = request.get_json(silent=True)
    try:
        prepared = prepare(body)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    from core.chat_media import stream_media
    if isinstance(prepared, dict) and prepared.get('kind') == 'av':
        from core.chat_av import stream as stream_av
        stream = stream_av(prepared, request.environ.get('werkzeug.socket'))
    elif isinstance(prepared, dict) and prepared.get('kind') == 'gateway_group':
        client_socket = request.environ.get('werkzeug.socket')
        stream = stream_gateway(prepared, lambda member, payload, endpoint, deadline: _gateway_send(
            member, payload, endpoint, deadline, client_socket=client_socket), _gateway_usage)
    else:
        stream = stream_media(prepared) if len(prepared) == 5 else stream_chat(prepared)
    from core.monitor_sessions import observe
    if isinstance(prepared, dict) and prepared.get('kind') == 'gateway_group':
        from core.gateway import exposed_model
        target = {'backend': 'gateway_group', 'group_id': prepared['group']['id'],
                  'model': exposed_model(prepared['group'])}
    else:
        backend = 'web_chat_av' if isinstance(prepared, dict) else 'web_chat_media' if len(prepared) == 5 else 'web_chat'
        target = {'backend': backend, 'model': body['model'],
                  'vendor_id': str(body.get('vendor_id') or ''), 'key_id': str(body.get('key_id') or '')}
    stream = observe(stream, body.get('session_id'), target, app.logger)
    return Response(stream_with_context(stream), mimetype="text/event-stream",
                    headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.route('/api/chat/media/content/<token>', methods=['GET'])
def api_chat_media_content(token):
    from core.chat_media import video_content
    return video_content(token)


@app.post('/api/chat/media/tasks/<token>/status')
def api_chat_media_task_status(token):
    from core.chat_media import video_task_status
    return video_task_status(token)


@app.get('/api/chat/media/tasks')
def api_chat_media_tasks():
    from core.chat_video_refs import recoverable
    response = jsonify(items=recoverable())
    response.headers['Cache-Control'] = 'private, no-store'
    return response


@app.post('/api/chat/media/tasks/<token>/cancel')
def api_chat_media_task_cancel(token):
    from core.chat_media import video_task_status
    return video_task_status(token, cancel=True)


@app.route("/api/models/quality-catalog", methods=["GET"])
def api_model_quality_catalog():
    return jsonify(get_quality_catalog(include_official=request.args.get("include_official", "0") in ("1", "true", "yes"),
                                       compact=request.args.get('view') == 'summary'))


@app.get('/api/models/guard')
def api_model_guard():
    from core.model_guard import snapshot
    return jsonify(snapshot()), 200, {'Cache-Control': 'no-store'}


@app.post('/api/models/guard/release')
def api_model_guard_release():
    from core.model_guard import release
    body = request.get_json(silent=True)
    if not isinstance(body, dict) or not isinstance(body.get('id'), str) or not body['id']:
        return jsonify(error='invalid_event'), 400
    if not release(body['id']):
        return jsonify(error='incident_changed'), 409
    return jsonify(ok=True)


@app.route("/api/vendors/<vendor_id>", methods=["DELETE"])
def api_delete_vendor(vendor_id):
    v = get_vendor(vendor_id)
    if not delete_vendor(vendor_id):
        return jsonify({"error": "not found"}), 404
    # Rebuild every installed backend from the post-delete system state.
    # Deleting through per-key callbacks used to let adapters see the vendor
    # while it was still present and could leave stale/fallback credentials.
    reconcile_all_async()
    log_event("vendor.delete", vendor_id=vendor_id, name=(v or {}).get("name"))
    return jsonify({"success": True})


@app.route("/api/vendors/archived", methods=["GET"])
def api_archived_vendors():
    """List archived vendors and archived keys (archive page)."""
    from core.data import get_archived_vendors
    vendors = get_archived_vendors()
    return jsonify({"vendors": vendors, "count": len(vendors)})


@app.route("/api/vendors/<vendor_id>/archive", methods=["POST"])
def api_archive_vendor(vendor_id):
    """Archive a vendor (and all its keys). Archived items only appear in archive list."""
    from core.data import archive_vendor
    body = request.get_json(silent=True) or {}
    archived = bool(body.get("archived", True))
    restore_keys = not archived
    v = archive_vendor(vendor_id, archived=archived, archive_keys=not restore_keys)
    if not v:
        return jsonify({"error": "not found"}), 404
    reconcile_all_async()
    log_event("vendor.archive", vendor_id=vendor_id, archived=archived, name=v.get("name"))
    return jsonify({"success": True, "vendor": v, "archived": archived})


@app.route("/api/vendors/<vendor_id>/keys/<key_id>/archive", methods=["POST"])
def api_archive_key_route(vendor_id, key_id):
    """Archive / restore a single key."""
    from core.data import archive_key
    body = request.get_json(silent=True) or {}
    archived = bool(body.get("archived", True))
    k = archive_key(vendor_id, key_id, archived=archived)
    if not k:
        return jsonify({"error": "not found"}), 404
    reconcile_all_async()
    log_event("key.archive", vendor_id=vendor_id, key_id=key_id, archived=archived)
    return jsonify({"success": True, "key": k, "archived": archived})




@app.route("/api/vendors/empty", methods=["GET"])
def api_empty_vendors_preview():
    from core.data import find_empty_vendors
    items = find_empty_vendors()
    return jsonify({"count": len(items), "items": items})


@app.route("/api/vendors/empty", methods=["POST"])
def api_empty_vendors_delete():
    from core.data import delete_empty_vendors
    body = request.get_json(silent=True) or {}
    dry = body.get("dry_run", False)
    result = delete_empty_vendors(dry_run=bool(dry))
    if not dry:
        reconcile_all()
        log_event("vendors.clean_empty", count=result.get("count", 0))
    return jsonify(result)


@app.route("/api/vendors/merge-urls", methods=["GET"])
def api_vendors_merge_urls_preview():
    from core.data import merge_duplicate_vendors_by_url
    return jsonify(merge_duplicate_vendors_by_url(dry_run=True))


@app.route("/api/vendors/merge-urls", methods=["POST"])
def api_vendors_merge_urls_apply():
    from core.data import merge_duplicate_vendors_by_url
    result = merge_duplicate_vendors_by_url(dry_run=False)
    reconcile_all()
    log_event(
        "vendors.merge_urls",
        groups=result.get("groups", 0),
        merged=result.get("merged_vendors", 0),
        keys_moved=result.get("keys_moved", 0),
    )
    return jsonify(result)


@app.route("/api/vendors/normalize-names", methods=["GET"])
def api_vendors_normalize_names_preview():
    from core.data import normalize_legacy_vendor_names
    return jsonify(normalize_legacy_vendor_names(dry_run=True))


@app.route("/api/vendors/normalize-names", methods=["POST"])
def api_vendors_normalize_names_apply():
    from core.data import normalize_legacy_vendor_names
    result = normalize_legacy_vendor_names(dry_run=False)
    if result.get("count"):
        reconcile_all_async()
        log_event("vendors.normalize_names", count=result.get("count", 0))
    return jsonify(result)


# ── Keys ───────────────────────────────────────────────────

def _validate_key_model_config(data):
    for field in ("fetch_models", "skip_health_monitoring"):
        if field in data and not isinstance(data[field], bool):
            return f"{field} must be a boolean"
    if "model_aliases" in data:
        aliases = data["model_aliases"]
        if not isinstance(aliases, dict) or any(
            not str(mid).strip() or not isinstance(alias, str)
            for mid, alias in aliases.items()
        ):
            return "model_aliases must map model IDs to display names"
    if "model_metadata" in data:
        metadata = data["model_metadata"]
        if not isinstance(metadata, dict) or any(
            not str(model_id).strip() or not isinstance(record, dict)
            for model_id, record in metadata.items()
        ):
            return "model_metadata must map model IDs to objects"
    if "models" in data:
        if not isinstance(data["models"], list):
            return "models must be a list"
        if data.get("fetch_models") is False:
            from core.data import model_id_of
            data["models"] = list(dict.fromkeys(model_id_of(m).strip() for m in data["models"] if model_id_of(m).strip()))
    return None

@app.route("/api/vendors/<vendor_id>/keys", methods=["GET"])
def api_list_keys(vendor_id):
    keys = get_keys(vendor_id)
    if keys is None:
        return jsonify({"error": "vendor not found"}), 404
    if (request.args.get("archived") or "").lower() in ("1", "true", "yes"):
        return jsonify({"keys": [k for k in keys if k.get("archived")]})
    return jsonify({"keys": [k for k in keys if not k.get("archived")]})


@app.route("/api/vendors/<vendor_id>/keys", methods=["POST"])
def api_create_key(vendor_id):
    data = request.get_json()
    if not data or not data.get("name") or not data.get("api_key"):
        return jsonify({"error": "name and api_key are required"}), 400
    error = _validate_key_model_config(data)
    if error:
        return jsonify({"error": error}), 400
    k = add_key(vendor_id, data["name"], data["api_key"], notes=str(data.get("notes") or ""))
    if not k:
        return jsonify({"error": "vendor not found"}), 404
    if not k.get("_existing"):
        extra = {}
        for field in ("fetch_models", "models", "model_aliases", "model_metadata", "skip_health_monitoring"):
            if field in data:
                extra[field] = data[field]
        if data.get("role"):
            extra["role"] = data.get("role")
        # The balance system token is often filled in while adding the key; it
        # used to be dropped here, so the value only existed after a later edit.
        if "access_token" in data:
            extra["access_token"] = str(data.get("access_token") or "").strip()
        if "access_token_user_id" in data:
            extra["access_token_user_id"] = str(data.get("access_token_user_id") or "").strip()
        if "check_model" in data:
            extra["check_model"] = str(data.get("check_model") or "").strip()
        if "check_models" in data:
            cms = data.get("check_models")
            extra["check_models"] = [str(m).strip() for m in cms if str(m or "").strip()] if isinstance(cms, list) else []
        if extra:
            k = update_key(vendor_id, k["id"], **extra) or k

    skip_health = data.get("skip_health_check", False) or k.get("skip_health_monitoring")
    if skip_health:
        health = {"healthy": None, "error": "deferred"}
        reconcile_all_async()
        log_event("key.add", vendor_id=vendor_id, key_id=(k or {}).get("id"), name=(k or {}).get("name"))
        return jsonify({"key": _slim_key_for_list(k), "health": health}), 201

    health = check_key_health(vendor_id, k["id"])
    v = get_vendor(vendor_id)
    if health.get("healthy"):
        models = health.get("models", [])
        default_model = health.get("default_model", "")
        updates = {"enabled": True}
        if models:
            updates["models"] = models
        elif default_model:
            updates["models"] = [default_model]
        if default_model:
            updates["default_model"] = default_model
        update_key_data(vendor_id, k["id"], **updates)
    else:
        if bool((get_settings() or {}).get("health_auto_disable")):
            update_key_data(vendor_id, k["id"], enabled=False)
            k["enabled"] = False
    reconcile_all()
    log_event(
        "key.add",
        vendor_id=vendor_id,
        key_id=(k or {}).get("id"),
        name=(k or {}).get("name"),
        healthy=bool(health.get("healthy")),
    )
    return jsonify({"key": _slim_key_for_list(k), "health": health}), 201


@app.route("/api/vendors/<vendor_id>/keys/<key_id>", methods=["PUT"])
def api_update_key(vendor_id, key_id):
    data = request.get_json() or {}
    error = _validate_key_model_config(data)
    if error:
        return jsonify({"error": error}), 400
    allowed = {k: data[k] for k in (
        "name", "api_key", "enabled", "models", "default_model",
        "check_model", "check_models", "sync_models", "disabled_models", "model_health", "endpoint_capabilities", "model_metadata", "notes", "role",
        "archived", "skip_health_monitoring", "fetch_models", "model_aliases", "access_token", "access_token_user_id",
    ) if k in data}
    if "skip_health_monitoring" in allowed:
        allowed["skip_health_monitoring"] = bool(allowed["skip_health_monitoring"])
    k = update_key(vendor_id, key_id, **allowed)
    if not k:
        return jsonify({"error": "not found"}), 404
    # Reconcile from current persisted state so single-slot adapters apply the
    # same primary → backup → first-healthy selection as full push. Fire in the
    # background so key edits return immediately instead of blocking the UI.
    reconcile_all_async()
    return jsonify(_slim_key_for_list(k))


@app.route("/api/vendors/<vendor_id>/keys/<key_id>", methods=["DELETE"])
def api_delete_key(vendor_id, key_id):
    v = get_vendor(vendor_id)
    k = get_key(vendor_id, key_id)
    if not delete_key(vendor_id, key_id):
        return jsonify({"error": "not found"}), 404
    # Delete first, then rebuild from the new source of truth. This prevents a
    # removal callback from selecting the key that is about to disappear.
    reconcile_all_async()
    log_event("key.delete", vendor_id=vendor_id, key_id=key_id, name=(k or {}).get("name"))
    return jsonify({"success": True})


@app.route("/api/vendors/<vendor_id>/keys/<key_id>/health", methods=["GET"])
def api_check_key_health(vendor_id, key_id):
    # quick=1: shorter timeout, fewer fallbacks, skip model scan when inventory exists
    # (used by progressive bulk check). Single interactive check stays full by default.
    quick = request.args.get("quick", "0") in ("1", "true", "yes")
    scan = request.args.get("scan_models", "1" if not quick else "0") not in ("0", "false", "no")
    health = check_key_health(vendor_id, key_id, scan_models_flag=scan, quick=quick)
    if health.get('skipped') and health.get('skip_reason') == 'model_quarantined':
        return jsonify(health)
    log_event("health.check", vendor_id=vendor_id, key_id=key_id, healthy=bool(health.get("healthy")), error=(health.get("error") or "")[:200], quick=quick)
    v = get_vendor(vendor_id)
    k = get_key(vendor_id, key_id)
    should_reconcile = request.args.get("reconcile", "1") != "0"
    if v and k:
        # Healthy → auto-enable + push backends; unhealthy → strip from backends (keep in system)
        apply_health_to_backends(v, k, health, reconcile=False)
        # reload key after enable/models update so response reflects persisted state
        k = get_key(vendor_id, key_id) or k
        if k:
            health["key_enabled"] = k.get("enabled") is not False
            if k.get("models") is not None:
                health["models"] = k.get("models") or health.get("models") or []
            if k.get("default_model"):
                health["default_model"] = k.get("default_model")
            if k.get("disabled_models") is not None:
                health["disabled_models"] = k.get("disabled_models") or []
        if not health.get("healthy"):
            settings = get_settings() or {}
            # optional: promote backup when primary fails
            if bool(settings.get("health_auto_failover")):
                promoted = failover_primary(vendor_id, key_id)
                if promoted:
                    health["failover"] = {
                        "promoted_key_id": promoted.get("id"),
                        "promoted_name": promoted.get("name"),
                    }
                    log_event(
                        "key.failover",
                        vendor_id=vendor_id,
                        failed_key_id=key_id,
                        promoted_key_id=promoted.get("id"),
                    )
    # Progressive full-check skips per-key reconcile (client does one final /api/sync/push)
    if should_reconcile:
        reconcile_all()
        try:
            from core.downstream import rebuild_all_downstream_routes
            rebuild_all_downstream_routes()
        except Exception:
            pass
    return jsonify(health)


@app.route("/api/vendors/<vendor_id>/availability", methods=["POST"])
def api_vendor_availability(vendor_id):
    """Check a single vendor's network reachability (no auth required)."""
    from core.providers import check_vendor_availability
    from core.data import update_vendor

    v = get_vendor(vendor_id)
    if not v:
        return jsonify({"error": "not found"}), 404
    res = check_vendor_availability(v)
    update_vendor(vendor_id, availability=res, availability_checked_at=res.get("checked_at") or "")
    log_event("vendor.availability", vendor_id=vendor_id, reachable=res.get("reachable"))
    return jsonify(res)


@app.route("/api/vendors/availability", methods=["POST"])
def api_vendors_availability():
    """Check every vendor's reachability in parallel and persist results.

    Works regardless of check-in support (token / link are irrelevant).
    """
    from concurrent.futures import ThreadPoolExecutor, as_completed
    from core.providers import check_vendor_availability
    from core.data import update_vendor

    vendors = [v for v in get_vendors() if str(v.get("id"))]
    results = {}
    if not vendors:
        return jsonify({"results": {}, "reachable": 0, "unreachable": 0, "total": 0})

    def _check(v):
        return str(v.get("id")), check_vendor_availability(v)

    # Keep concurrency modest: bursting many TLS handshakes at once through a
    # local proxy/VPN triggers spurious SSL EOF errors. check_vendor_availability
    # also retries transient failures.
    workers = min(6, len(vendors))
    with ThreadPoolExecutor(max_workers=workers) as ex:
        futs = [ex.submit(_check, v) for v in vendors]
        for fut in as_completed(futs):
            try:
                vid, res = fut.result()
                update_vendor(vid, availability=res, availability_checked_at=res.get("checked_at") or "")
                results[vid] = res
            except Exception:
                continue

    reachable = sum(1 for r in results.values() if r.get("reachable"))
    log_event("vendors.availability", total=len(results), reachable=reachable)
    return jsonify({
        "results": results,
        "total": len(results),
        "reachable": reachable,
        "unreachable": len(results) - reachable,
    })


@app.route("/api/vendors/<vendor_id>/keys/<key_id>/balance", methods=["GET"])
def api_key_balance(vendor_id, key_id):
    """Fetch real-time balance/quota for a specific key from the provider's billing API."""
    from core.balance import get_balance_for_key, clear_balance_cache

    v = get_vendor(vendor_id)
    k = get_key(vendor_id, key_id)
    if not v or not k:
        return jsonify({"error": "not found"}), 404

    force = request.args.get("force", "0") in ("1", "true", "yes")
    if request.args.get("clear_cache") in ("1", "true"):
        clear_balance_cache()
    result = get_balance_for_key(v, k, force=force)
    return jsonify(result)


@app.route('/api/checkin/browser/jobs', methods=['GET'])
def api_browser_checkin_jobs():
    from core.browser_checkin import jobs
    return jsonify({'jobs': jobs()})


@app.route('/api/checkin/browser/extension/next', methods=['POST'])
def api_browser_checkin_extension_next():
    from core.browser_checkin import extension_next
    payload = request.get_json(silent=True)
    origins = payload.get('origins') if isinstance(payload, dict) else None
    if not isinstance(origins, list) or not all(isinstance(origin, str) for origin in origins):
        return jsonify({'error': 'origins array required'}), 400
    return jsonify(extension_next(origins))


@app.route('/api/checkin/browser/jobs/<ident>/extension-update', methods=['POST'])
def api_browser_checkin_extension_update(ident):
    from core.browser_checkin import extension_update, get_job
    if not request.is_json:
        return jsonify({'error': 'JSON body required'}), 415
    job = get_job(ident)
    if job and job.get('account_id'):
        return jsonify({'error': 'isolated_account_job'}), 409
    result = extension_update(ident, request.get_json(silent=True))
    return (jsonify(result), 200) if result else (jsonify({'error': 'stale_or_invalid_update'}), 409)


@app.route('/api/checkin/browser/extension/sites', methods=['GET'])
def api_browser_checkin_extension_sites():
    from core.browser_checkin import extension_sites
    return jsonify({'origins': extension_sites()})


@app.route('/api/vendors/<vendor_id>/checkin-browser', methods=['POST'])
def api_browser_checkin_start(vendor_id):
    from core.browser_checkin import start
    if not request.is_json:
        return jsonify({'error': 'JSON body required'}), 415
    try:
        body = request.get_json(silent=True) or {}
        if not isinstance(body, dict):
            return jsonify({'error': 'json_required'}), 400
        key_id = body.get('key_id')
        if key_id is not None and not isinstance(key_id, (str, int)):
            return jsonify({'error': 'invalid_key_id'}), 400
        account_id = body.get('account_id')
        if account_id is not None and (not isinstance(account_id, str) or not account_id):
            return jsonify({'error': 'invalid_account_id'}), 400
        job = start(vendor_id, str(key_id) if key_id is not None else None, account_id)
        if account_id:
            from core.checkin_accounts import launch
            launch(job['id'])
        return jsonify(job), 202
    except ValueError as exc:
        code = str(exc)
        return jsonify({'error': code}), 409 if code == 'browser_busy' else 403 if code == 'read_only' else 409 if code in ('already_checked_in', 'vendor_unavailable') else 400


@app.route('/api/vendors/<vendor_id>/checkin-accounts', methods=['GET', 'POST'])
def api_vendor_checkin_accounts(vendor_id):
    from core import data as data_store
    from core.data import list_checkin_accounts, save_checkin_account
    vendor = get_vendor(vendor_id)
    if not vendor or vendor.get('archived'):
        return jsonify({'error': 'vendor_not_found'}), 404
    if request.method == 'GET':
        accounts = list_checkin_accounts(vendor_id) or []
        return jsonify({'accounts': [_public_checkin_account(row) for row in accounts]})
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify({'error': 'json_required'}), 400
    status = data_store.secrets_status()
    if not status.get('encrypt_keys_at_rest'):
        return jsonify({'error': 'secrets_encryption_required'}), 409
    if not status.get('unlocked'):
        return jsonify({'error': 'secrets_vault_locked'}), 423
    username, password = body.get('username'), body.get('password', '')
    name, account_id = body.get('name', ''), body.get('id', '')
    if not isinstance(account_id, str):
        return jsonify({'error': 'invalid_account_id'}), 400
    if not isinstance(username, str) or not isinstance(password, str) or not isinstance(name, str):
        return jsonify({'error': 'invalid_account_fields'}), 400
    if len(username.strip()) > 320 or len(password) > 4096 or len(name) > 120:
        return jsonify({'error': 'account_field_too_long'}), 400
    try:
        from core.browser_checkin import jobs, ACTIVE
        if account_id and any(job.get('account_id') == account_id and job.get('vendor_id') == vendor_id
                              and job['status'] in ACTIVE for job in jobs()):
            return jsonify({'error': 'account_busy'}), 409
        account = save_checkin_account(vendor_id, str(account_id or ''), username=username,
                                       password=password, name=name, login=body.get('login'))
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400
    except RuntimeError:
        return jsonify({'error': 'secrets_vault_locked'}), 423
    if account is None:
        return jsonify({'error': 'vendor_not_found'}), 404
    log_event('checkin.account.save', vendor_id=vendor_id, account_id=account.get('id'))
    return jsonify({'account': _public_checkin_account(account)}), 200 if account_id else 201


@app.route('/api/vendors/<vendor_id>/checkin-accounts/<account_id>', methods=['DELETE'])
def api_vendor_checkin_account_delete(vendor_id, account_id):
    from core.data import delete_checkin_account, list_checkin_accounts
    if list_checkin_accounts(vendor_id) is None:
        return jsonify({'error': 'vendor_not_found'}), 404
    from core.browser_checkin import jobs, ACTIVE
    if any(job.get('account_id') == account_id and job.get('vendor_id') == vendor_id
           and job['status'] in ACTIVE for job in jobs()):
        return jsonify({'error': 'account_busy'}), 409
    try:
        deleted = delete_checkin_account(vendor_id, account_id)
    except RuntimeError:
        return jsonify({'error': 'secrets_vault_locked'}), 423
    if not deleted:
        return jsonify({'error': 'account_not_found'}), 404
    log_event('checkin.account.delete', vendor_id=vendor_id, account_id=account_id)
    return jsonify({'success': True})


@app.route('/api/checkin/browser/jobs/<ident>/cancel', methods=['POST'])
def api_browser_checkin_cancel(ident):
    from core.browser_checkin import cancel
    payload = request.get_json(silent=True) or {}
    result = cancel(ident, timeout=payload.get('reason') == 'timeout')
    return (jsonify(result), 200) if result else (jsonify({'error': 'not found'}), 404)


@app.route("/api/vendors/<vendor_id>/keys/<key_id>/checkin", methods=["POST"])
def api_key_checkin(vendor_id, key_id):
    """Perform a daily sign-in on a relay site (New API / One API / sub2api).

    Requires the key to have an ``access_token`` (system token) set.
    """
    from core.balance import checkin
    from core.data import record_key_checkin

    v = get_vendor(vendor_id)
    k = get_key(vendor_id, key_id)
    if not v or not k:
        return jsonify({"error": "not found"}), 404
    if v.get("checkin_enabled") is False:
        return jsonify({"error": "checkin_disabled", "status": "disabled"}), 409
    result = checkin(v, k)

    import datetime as _dt
    from core.checkin_time import checkin_day
    _now = _dt.datetime.now(_dt.timezone.utc)
    _today = result.get("checkin_date") or checkin_day(_now)

    # Normalize the outcome into a persistable status
    if result.get("claimed"):
        status = "success"
    elif result.get("checkin_date"):
        status = "done"
    elif result.get("needs_access_token"):
        status = "no_token"
    elif result.get("error"):
        status = "failed"
    else:
        status = "unsupported"

    result["status"] = status
    result["checkin_date"] = _today if status in ("success", "done") else result.get("checkin_date")

    # Persist a rich per-day record (survives restart, auto-resets daily)
    try:
        record_key_checkin(vendor_id, key_id, _today, {
            "status": status,
            "reward": result.get("quota_awarded"),
            "error": result.get("error") or ("" if status in ("success", "done") else
                "needs_access_token" if result.get("needs_access_token") else
                "needs_turnstile" if result.get("needs_turnstile") else
                "needs_user_id" if result.get("needs_user_id") else "unsupported"),
            "ts": _now.isoformat(),
            "method": "api",
        })
    except Exception:
        log.exception("Failed to record check-in for %s", vendor_id)
    saved_key = get_key(vendor_id, key_id) or k
    result["checkin_log"] = saved_key.get("checkin_log") or {}
    result["checkin_last"] = saved_key.get("checkin_last") or ""

    if result.get("claimed"):
        log_event("key.checkin_claimed", vendor_id=vendor_id, key_id=key_id, quota=result.get("quota_awarded"))
    return jsonify(result)


@app.route("/api/vendors/<vendor_id>/keys/<key_id>/ratios", methods=["GET"])
def api_key_ratios(vendor_id, key_id):
    """Fetch a relay site's model ratios + group ratios (New API /api/pricing)."""
    from core.balance import fetch_ratios

    v = get_vendor(vendor_id)
    k = get_key(vendor_id, key_id)
    if not v or not k:
        return jsonify({"error": "not found"}), 404
    force = request.args.get("force", "0") in ("1", "true", "yes")
    return jsonify(fetch_ratios(v, k, force=force))


@app.route("/api/vendors/<vendor_id>/keys/<key_id>/checkin-status", methods=["GET"])
def api_key_checkin_status(vendor_id, key_id):
    """Query today's check-in status without claiming a reward.

    Returns the same shape as POST /checkin (claimed=False, checkin_date set
    when already signed in today), so the UI can show a badge.
    """
    from core.balance import checkin_status

    v = get_vendor(vendor_id)
    k = get_key(vendor_id, key_id)
    if not v or not k:
        return jsonify({"error": "not found"}), 404
    if v.get("checkin_enabled") is False:
        return jsonify({"enabled": False, "unsupported": True, "checkin_disabled": True})
    from core.checkin_time import checkin_day
    observed_date = checkin_day()
    result = checkin_status(v, k)
    result["observed_date"] = observed_date
    result["checkin_log"] = k.get("checkin_log") or {}
    result["checkin_last"] = k.get("checkin_last") or ""
    return jsonify(result)


@app.route("/api/vendors/<vendor_id>/keys/<key_id>/consumption", methods=["GET"])
def api_key_consumption(vendor_id, key_id):
    """Fetch consumption logs from a relay site's ``/api/log/self``.

    Query params:
      - days=N  (default 7)
      - max=N   (default 500)
    """
    from core.balance import fetch_consumption_logs

    v = get_vendor(vendor_id)
    k = get_key(vendor_id, key_id)
    if not v or not k:
        return jsonify({"error": "not found"}), 404
    days = request.args.get("days", "7", type=str)
    try:
        days = max(1, min(90, int(days)))
    except (ValueError, TypeError):
        days = 7
    max_entries = request.args.get("max", "500", type=str)
    try:
        max_entries = max(10, min(5000, int(max_entries)))
    except (ValueError, TypeError):
        max_entries = 500
    result = fetch_consumption_logs(v, k, days=days, max_entries=max_entries)
    return jsonify(result)


@app.route("/api/vendors/<vendor_id>/keys/<key_id>/opencode-config", methods=["GET"])
def api_key_opencode_config(vendor_id, key_id):
    """Generate OpenCode config snippet for a single vendor/key pair.

    Custom keys copy entries for provider (v1) or providers (v2, default).
    An optional model_id restricts the export to a single inventory model.
    Built-in providers copy a complete, strict JSON object for auth.json.
    """
    from backends.opencode import OpenCodeAdapter
    from core.data import model_id_of
    from core.endpoints import pinned_openai_endpoint

    version = request.args.get('version', 'v2')
    if version not in ('v1', 'v2'):
        return jsonify(error='Expected version v1 or v2'), 400
    mid = request.args.get('model_id')
    if mid is not None and (not mid.strip() or mid != mid.strip() or len(request.args.getlist('model_id')) != 1):
        return jsonify(error='Expected one model_id'), 400

    v = get_vendor(vendor_id)
    k = get_key(vendor_id, key_id)
    if not v or not k:
        return jsonify({"error": "not found"}), 404

    if mid is not None and mid not in list_model_ids(k):
        return jsonify(error='Model not found', code='model_unavailable'), 404
    adapter = OpenCodeAdapter()
    pid = OpenCodeAdapter._key_provider_id(v, k)
    api_key = k.get("api_key", "")
    auth = adapter._auth_entry(api_key)
    if not adapter._is_custom(v):
        auth_entry = {pid: auth}
        return jsonify({
            "vendor_id": vendor_id,
            "key_id": key_id,
            "provider_id": pid,
            "is_custom": False,
            "config_text": json.dumps(auth_entry, indent=2),
            "auth_entry": auth_entry,
            "provider_block": None,
        }), 200, {'Cache-Control': 'no-store'}

    pinned = pinned_openai_endpoint(v)
    if pinned and not adapter.selected_model_endpoint(v, {'enabled': True}, 'default'):
        return jsonify({'error': 'Incompatible vendor endpoint'}), 400
    if mid is not None:
        # Explicit copy is independent of the sync checkboxes. Limit the source
        # itself, including the implicit default, even during a forced sync.
        inventory = [m for m in k.get('models') or [] if model_id_of(m) == mid]
        k = dict(k, models=inventory or [mid], default_model=mid, sync_models=[mid])
        # Only parked models need the same opt-out as an explicit push.
        # Otherwise preserve fresh protocol probes, just like a whole-key copy.
        if mid in (k.get('disabled_models') or []):
            k['skip_health_monitoring'] = True
        pid = adapter.model_provider_id(pid, mid)
    blocks = adapter._build_provider_blocks(v, k, pid)
    if not blocks:
        if mid is not None:
            return jsonify(error='No compatible OpenCode endpoint for this model', code='model_unavailable'), 400
        # Allow copying a connection before its first inventory refresh.
        api_url = v.get('proxy_target') or v.get('api_url') or ''
        ep = (v.get('endpoint_type') or 'openai').lower()
        if ep == 'openai' and ('/anthropic' in api_url.lower() or 'api.anthropic.com' in api_url.lower()):
            ep = 'anthropic'
        if pinned == 'openai_responses':
            ep = 'responses'
        base_url = adapter._normalize_base_url(api_url, ep) or 'https://api.openai.com/v1'
        blocks[pid] = {'npm': adapter._npm_for_endpoint(ep), 'name': v.get('name') or adapter._provider_id(v),
                       'models': {}, 'options': {'baseURL': base_url, 'apiKey': api_key, '_managed': adapter.MANAGED_TAG}}
        adapter._apply_vendor_headers(blocks[pid], v)
    convert = adapter.legacy_provider_block if version == 'v1' else adapter.native_provider_block
    entries = {name: convert(block) for name, block in blocks.items()}
    config_text = ',\n'.join(
        f'{json.dumps(name, ensure_ascii=False)}: {json.dumps(block, ensure_ascii=False, indent=2)}'
        for name, block in entries.items()
    )
    # Unversioned clients also consume the original structured fields.
    snippets = entries if pinned or 'version' in request.args or mid is not None else blocks

    return jsonify({
        "vendor_id": vendor_id,
        "key_id": key_id,
        "provider_id": pid,
        "is_custom": True,
        "version": version,
        "config_text": config_text,
        "provider_snippet": snippets,
        "auth_entry": {name: auth for name in blocks},
        "provider_block": next(iter(snippets.values())),
    }), 200, {'Cache-Control': 'no-store'}


@app.route("/api/vendors/<vendor_id>/keys/<key_id>/check-models", methods=["POST"])
def api_check_key_models(vendor_id, key_id):
    """Per-model health check. Failed models are disabled for backends but kept in system."""
    result = check_key_models(vendor_id, key_id)
    if result.get("error"):
        return jsonify(result), 404
    return jsonify(result)


@app.route("/api/vendors/<vendor_id>/keys/<key_id>/quality", methods=["POST"])
def api_check_key_quality(vendor_id, key_id):
    try:
        payload = request.get_json(silent=True)
        if payload is None and request.data:
            raise ValueError("Request body must be valid JSON")
        profile, repeats = quality_options(payload if payload is not None else {})
        if profile == 'quick':
            raise ValueError('Quick retired; choose standard, center or community')
        selection = {'case_ids': payload['case_ids']} if profile == 'center' else {}
    except (ValueError, TypeError) as exc:
        return jsonify({"error": str(exc)}), 400
    if request.args.get("async") == "1":
        from core.quality_jobs import start_job
        try:
            return jsonify(start_job(vendor_id, key_id, profile=profile, repeats=repeats, **selection)), 202
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 429
    result = evaluate_key_quality(vendor_id, key_id, profile=profile, repeats=repeats, **selection)
    log_event(
        "quality.check_key",
        vendor_id=vendor_id,
        key_id=key_id,
        ok=result.get("ok", 0),
        fail=result.get("fail", 0),
    )
    return jsonify(result), (400 if result.get("error") else 200)


@app.route("/api/vendors/<vendor_id>/keys/<key_id>/models/<path:model_id>/quality", methods=["POST"])
def api_check_model_quality(vendor_id, key_id, model_id):
    from core.model_guard import blocked
    if blocked(vendor_id, model_id):
        return jsonify(error='model_quarantined'), 403
    try:
        payload = request.get_json(silent=True)
        if payload is None and request.data:
            raise ValueError("Request body must be valid JSON")
        profile, repeats = quality_options(payload if payload is not None else {})
        if profile == 'quick':
            raise ValueError('Quick retired; choose standard, center or community')
        selection = {'case_ids': payload['case_ids']} if profile == 'center' else {}
    except (ValueError, TypeError) as exc:
        return jsonify({"error": str(exc)}), 400
    if request.args.get("async") == "1":
        from core.quality_jobs import start_job
        try:
            return jsonify(start_job(vendor_id, key_id, model_id, profile=profile, repeats=repeats, **selection)), 202
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 429
    result = evaluate_model_quality(vendor_id, key_id, model_id, profile=profile, repeats=repeats, **selection)
    log_event(
        "quality.check_model",
        vendor_id=vendor_id,
        key_id=key_id,
        model=model_id,
        score=result.get("score"),
        error=(result.get("error") or "")[:200],
    )
    return jsonify(result), (400 if result.get("error") else 200)


@app.route("/api/quality/jobs/<job_id>", methods=["GET"])
def api_quality_job(job_id):
    from core.quality_jobs import get_job
    job = get_job(job_id)
    return (jsonify(job), 200) if job else (jsonify({"error": "Evaluation job not found; service may have restarted"}), 404)


@app.route("/api/quality/jobs/<job_id>/cancel", methods=["POST"])
def api_cancel_quality_job(job_id):
    from core.quality_jobs import cancel_job
    job = cancel_job(job_id)
    return (jsonify(job), 200) if job else (jsonify({"error": "Evaluation job not found"}), 404)


@app.get('/api/monitoring/agents')
def api_monitoring_agents():
    from core.monitoring import list_agents
    status = request.args.get('status') or None
    query = request.args.get('q') or None
    return jsonify(items=list_agents(status=status, query=query))


@app.post('/api/monitoring/agents')
def api_monitoring_agent_register():
    from core.monitoring import upsert_agent
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify(error='JSON object required'), 400
    try:
        return jsonify(upsert_agent(body.get('id'), body)), 202
    except RuntimeError as exc:
        return jsonify(error=str(exc)), 409
    except OverflowError:
        return jsonify(error='monitor_capacity'), 429
    except ValueError as exc:
        return jsonify(error=str(exc)), 400


@app.get('/api/monitoring/agents/<agent_id>')
def api_monitoring_agent_detail(agent_id):
    from core.monitoring import get_agent
    agent = get_agent(agent_id)
    return (jsonify(agent), 200) if agent else (jsonify(error='agent_not_found'), 404)


@app.post('/api/monitoring/agents/<agent_id>/commands')
def api_monitoring_agent_command(agent_id):
    from core.monitoring import command_agent
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify(error='JSON object required'), 400
    try:
        command = command_agent(agent_id, body.get('command'))
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    except RuntimeError as exc:
        return jsonify(error=str(exc)), 409
    if not command:
        return jsonify(error='agent_not_found'), 404
    return jsonify(command), 202 if command['state'] == 'pending' else 200


@app.get('/api/monitoring/agents/<agent_id>/commands')
def api_monitoring_agent_commands(agent_id):
    from core.monitoring import pending_commands
    try:
        after = max(0, int(request.args.get('after', '0')))
    except ValueError:
        return jsonify(error='invalid_after'), 400
    commands = pending_commands(agent_id, after)
    return (jsonify(items=commands), 200) if commands is not None else (jsonify(error='agent_not_found'), 404)


@app.post('/api/monitoring/agents/<agent_id>/commands/<command_id>/ack')
def api_monitoring_agent_command_ack(agent_id, command_id):
    from core.monitoring import acknowledge
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify(error='JSON object required'), 400
    try:
        command = acknowledge(agent_id, command_id, body.get('state'))
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    except RuntimeError as exc:
        return jsonify(error=str(exc)), 409
    return (jsonify(command), 200) if command else (jsonify(error='command_not_found'), 404)


@app.get('/api/monitoring/tasks')
def api_monitoring_tasks():
    from core.monitoring import STATUSES, monitor_items
    status = request.args.get('status')
    if status and status not in STATUSES and status != 'open':
        return jsonify(error='invalid_status'), 400
    query = request.args.get('q') or None
    if query and len(query) > 200:
        return jsonify(error='invalid_query'), 400
    include_history = request.args.get('include_history', '').lower() in ('1', 'true', 'yes')
    return jsonify(items=monitor_items(status=status, query=query, include_history=include_history))


@app.route('/api/monitoring/sessions', methods=['GET', 'POST'])
def api_monitoring_sessions():
    from core.monitor_sessions import list_sessions, update
    if request.method == 'GET':
        from core.monitor_sessions import ACTIVE_SECONDS
        rows = list_sessions()
        from core.native_monitoring import native_sessions
        rows.extend(native_sessions())
        rows.sort(key=lambda item: item.get('updated_at', ''), reverse=True)
        active = [item for item in rows if item['active']]
        groups = {}
        for item in active:
            native = item.get('source') in ('opencode', 'codex_cli', 'codex_agent')
            direct_turn = item['status'] == 'running' and item['backend'] != 'gateway_group'
            vendor_id = item.get('vendor_id') if native or direct_turn else item.get('actual_vendor_id')
            key_id = item.get('key_id') if native or direct_turn else item.get('actual_key_id')
            vendor = item.get('vendor_name') if native else item.get('selected_vendor') if direct_turn else item.get('actual_vendor')
            key = item.get('key_name') if native else item.get('selected_key') if direct_turn else item.get('actual_key')
            if not (vendor_id or key_id or vendor or key):
                continue
            vendor, key = vendor or 'unknown', key or 'unknown'
            ident = (vendor_id, key_id, vendor, key)
            group = groups.setdefault(ident, dict(vendor=vendor, key=key, vendor_id=vendor_id,
                                      key_id=key_id, session_count=0, running_count=0))
            group['session_count'] += 1
            group['running_count'] += item.get('status') == 'running'
        return jsonify(items=rows, groups=list(groups.values()), total=len(rows),
                       active_count=len(active), active_window_seconds=ACTIVE_SECONDS)
    body = request.get_json(silent=True)
    try:
        return jsonify(update(body)), 202
    except OverflowError:
        return jsonify(error='session_capacity'), 429
    except ValueError as exc:
        return jsonify(error=str(exc)), 400


@app.get('/api/monitoring/engines')
def api_monitoring_engines():
    from backends import get_all
    from core.native_monitoring import engine_inventory, native_sessions
    sessions = native_sessions()
    return jsonify(items=engine_inventory(get_all(), sessions), total=len(get_all()))


@app.get('/api/monitoring/sessions/<session_id>')
def api_monitoring_session_detail(session_id):
    from core.monitor_sessions import list_sessions
    rows = list_sessions(session_id, history=True)
    if not rows:
        from core.native_monitoring import native_sessions
        rows = [item for item in native_sessions() if item['session_id'] == session_id]
        if rows:
            rows[0]['events'] = [{'at': rows[0]['updated_at'], 'status': rows[0]['status'],
                                  'source': rows[0]['source']}]
    return (jsonify(rows[0]), 200) if rows else (jsonify(error='session_not_found'), 404)


@app.post('/api/monitoring/sessions/<session_id>/instructions')
def api_monitoring_session_instruction(session_id):
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify(error='json_object_required'), 400
    text = body.get('text')
    if not isinstance(text, str) or not text.strip() or len(text) > 12000:
        return jsonify(error='invalid_instruction'), 400
    from core.native_monitoring import send_native_instruction
    try:
        result = send_native_instruction(session_id, text)
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    except LookupError as exc:
        return jsonify(error=str(exc)), 404
    except NotImplementedError as exc:
        return jsonify(error=str(exc)), 501
    except RuntimeError as exc:
        return jsonify(error=str(exc)), 409 if str(exc) == 'session_busy' else 502
    return jsonify(result), 202


@app.post('/api/monitoring/tasks/<source>/<task_id>/commands')
def api_monitoring_task_command(source, task_id):
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify(error='JSON object required'), 400
    command = body.get('command')
    if command != 'end':
        return jsonify(error='unsupported_command'), 400
    if source == 'quality':
        from core.quality_jobs import cancel_job
        from core.quality_jobs import get_job
        current = get_job(task_id)
        if not current:
            return jsonify(error='task_not_found'), 404
        if current.get('status') != 'running':
            return jsonify(error='invalid_transition'), 409
        job = cancel_job(task_id)
        if not job or job.get('status') != 'cancelled':
            return jsonify(error='invalid_transition', task_status=(job or {}).get('status')), 409
        return jsonify(command='end', state='requested', task_id=task_id, task_status=job.get('status')), 202
    if source == 'browser_checkin':
        from core.browser_checkin import cancel, get_job
        job = get_job(task_id)
        if not job:
            return jsonify(error='task_not_found'), 404
        from core.browser_checkin import ACTIVE
        if job.get('status') not in ACTIVE:
            return jsonify(error='invalid_transition'), 409
        result = cancel(task_id)
        if not result or not result.get('cancel_requested'):
            return jsonify(error='invalid_transition', task_status=(result or {}).get('status')), 409
        return jsonify(command='end', state='requested', task_id=task_id,
                       task_status=result.get('status')), 202
    if source == 'external_agent':
        from core.monitoring import command_agent
        try:
            result = command_agent(task_id, 'end')
        except RuntimeError as exc:
            return jsonify(error=str(exc)), 409
        if not result:
            return jsonify(error='task_not_found'), 404
        return jsonify(result), 202
    return jsonify(error='unsupported_task_source'), 400


@app.route("/api/vendors/<vendor_id>/keys/<key_id>/models/<path:model_id>/quality", methods=["GET"])
def api_get_model_quality_report(vendor_id, key_id, model_id):
    from core.model_quality import saved_quality_report

    vendor = get_vendor(vendor_id)
    key = next((item for item in (vendor or {}).get("keys") or [] if str(item.get("id")) == str(key_id)), None)
    if not key or key.get('archived') or vendor.get('archived'):
        return jsonify({"error": "Vendor or key not found"}), 404
    record = (key.get("quality_scores") or {}).get(model_id)
    if not isinstance(record, dict):
        return jsonify({"error": "Quality report not found"}), 404
    if (record.get('results') or record.get('response_models')) and not record.get('identity_evidence'):
        from core.model_quality import identity_evidence, fingerprint_index
        record = dict(record, identity_evidence=identity_evidence(model_id, record, fingerprint_index(get_vendors())))
    return jsonify(saved_quality_report(vendor, key, model_id, record))


@app.route("/api/vendors/<vendor_id>/keys/<key_id>/models/<path:model_id>/endpoints", methods=["GET"])
def api_get_model_endpoints(vendor_id, key_id, model_id):
    """Return the model×endpoint capability record and current effective choice."""
    from core.endpoints import endpoint_candidates, effective_model_endpoints, model_capability_record
    v = get_vendor(vendor_id)
    k = get_key(vendor_id, key_id)
    if not v or not k:
        return jsonify({"error": "not found"}), 404
    state = (k.get("endpoint_capabilities") or {}).get(model_id) or {}
    return jsonify({
        "vendor_id": vendor_id,
        "key_id": key_id,
        "model": model_id,
        "capability_record": model_capability_record(v, k, model_id),
        "candidates": endpoint_candidates(v, model_id),
        "capabilities": state,
        "raw_errors": {
            endpoint: rec.get("raw_error") or rec.get("error")
            for endpoint, rec in (state.get("checks") or {}).items()
            if isinstance(rec, dict) and (rec.get("raw_error") or rec.get("error"))
        },
        "effective": effective_model_endpoints(v, k, model_id),
    })


@app.route("/api/vendors/<vendor_id>/keys/<key_id>/models/<path:model_id>/endpoints/check", methods=["POST"])
def api_check_model_endpoints(vendor_id, key_id, model_id):
    result = check_model_endpoints(vendor_id, key_id, model_id)
    if result.get("error"):
        return jsonify(result), 404
    reconcile_all_async()
    return jsonify(result)


@app.route("/api/vendors/<vendor_id>/keys/<key_id>/models/<path:model_id>/endpoints", methods=["PUT"])
def api_update_model_endpoints(vendor_id, key_id, model_id):
    data = request.get_json(silent=True) or {}
    mode = str(data.get("mode") or "auto").lower()
    if mode not in ("auto", "manual"):
        return jsonify({"error": "mode must be auto or manual"}), 400
    selected = data.get("selected")
    if selected is not None and not isinstance(selected, list):
        return jsonify({"error": "selected must be an array"}), 400
    from core.endpoints import endpoint_candidates, expand_endpoint_values
    selected = expand_endpoint_values(selected or []) if selected is not None else None
    v = get_vendor(vendor_id)
    k = get_key(vendor_id, key_id)
    if not v or not k:
        return jsonify({"error": "not found"}), 404
    allowed = set(endpoint_candidates(v, model_id))
    # Manual picks may include any known endpoint the key previously detected
    from core.endpoints import ALL_ENDPOINTS
    allowed.update(ALL_ENDPOINTS)
    if selected is not None and any(x not in allowed for x in selected):
        return jsonify({"error": "selected endpoint is not valid for this vendor"}), 400
    updated = update_model_endpoint_capabilities(
        vendor_id, key_id, model_id,
        mode=mode,
        selected=selected,
    )
    if not updated:
        return jsonify({"error": "not found"}), 404
    reconcile_all()
    state = (updated.get("endpoint_capabilities") or {}).get(model_id) or {}
    from core.endpoints import effective_model_endpoints
    return jsonify({"key": updated, "model": model_id, "capabilities": state, "effective": effective_model_endpoints(v, updated, model_id)})


@app.route("/api/vendors/<vendor_id>/keys/<key_id>/models/<path:model_id>", methods=["PUT"])
def api_toggle_key_model(vendor_id, key_id, model_id):
    """Enable/disable a model for backend sync. System always keeps the model in inventory."""
    data = request.get_json() or {}
    if "enabled" not in data:
        return jsonify({"error": "enabled required"}), 400
    v = get_vendor(vendor_id)
    k = get_key(vendor_id, key_id)
    if not v or not k:
        return jsonify({"error": "not found"}), 404
    known = set(list_model_ids(k))
    if model_id not in known:
        return jsonify({"error": "model not found on key"}), 404
    updated = set_model_enabled(vendor_id, key_id, model_id, bool(data["enabled"]))
    if not updated:
        return jsonify({"error": "not found"}), 404
    reconcile_all_async()
    return jsonify({
        "key": updated,
        "model": model_id,
        "enabled": model_id not in set(updated.get("disabled_models") or []),
        "enabled_models": get_enabled_models(updated),
        "disabled_models": updated.get("disabled_models") or [],
    })


@app.route("/api/vendors/<vendor_id>/keys/<key_id>/enable", methods=["POST"])
def api_enable_key(vendor_id, key_id):
    v = get_vendor(vendor_id)
    k = get_key(vendor_id, key_id)
    if not v or not k:
        return jsonify({"error": "not found"}), 404
    k = update_key(vendor_id, key_id, enabled=True)
    reconcile_all_async()
    return jsonify(k)


@app.route("/api/vendors/<vendor_id>/keys/<key_id>/promote", methods=["POST"])
def api_promote_key(vendor_id, key_id):
    """Mark key as primary; demote other primaries on vendor to backup."""
    body = request.get_json(silent=True) or {}
    demote = body.get("demote_others", True)
    v = get_vendor(vendor_id)
    if not v or not get_key(vendor_id, key_id):
        return jsonify({"error": "not found"}), 404
    k = promote_key(vendor_id, key_id, demote_others=bool(demote))
    if not k:
        return jsonify({"error": "not found"}), 404
    v = get_vendor(vendor_id) or v
    # Re-sync from the post-promotion state. Backup keys remain available to
    # multi-slot backends, while single-slot backends prefer the new primary.
    reconcile_all_async()
    log_event("key.promote", vendor_id=vendor_id, key_id=key_id, name=k.get("name"))
    return jsonify({"key": k, "vendor": v})


@app.route("/api/vendors/<vendor_id>/keys/<key_id>/disable", methods=["POST"])
def api_disable_key(vendor_id, key_id):
    v = get_vendor(vendor_id)
    k = get_key(vendor_id, key_id)
    if not v or not k:
        return jsonify({"error": "not found"}), 404
    k = update_key(vendor_id, key_id, enabled=False)
    reconcile_all_async()
    return jsonify(k)


@app.route("/api/vendors/<vendor_id>/keys/batch", methods=["POST"])
def api_batch_keys(vendor_id):
    data = request.get_json() or {}
    key_ids = data.get("key_ids", [])
    action = data.get("action", "")
    if not key_ids or action not in ("enable", "disable", "delete"):
        return jsonify({"error": "key_ids and action (enable/disable/delete) required"}), 400
    v = get_vendor(vendor_id)
    if not v:
        return jsonify({"error": "vendor not found"}), 404
    results = []
    for kid in key_ids:
        k = get_key(vendor_id, kid)
        if not k:
            results.append({"key_id": kid, "success": False, "error": "not found"})
            continue
        if action == "enable":
            update_key(vendor_id, kid, enabled=True)
            results.append({"key_id": kid, "success": True, "action": "enabled"})
        elif action == "disable":
            update_key(vendor_id, kid, enabled=False)
            results.append({"key_id": kid, "success": True, "action": "disabled"})
        elif action == "delete":
            delete_key(vendor_id, kid)
            results.append({"key_id": kid, "success": True, "action": "deleted"})
    reconcile_all_async()
    return jsonify({"results": results, "count": len(results)})


# ── Health ─────────────────────────────────────────────────

@app.route("/api/health/check-targets", methods=["GET"])
def api_health_check_targets():
    """List vendor/key pairs for progressive health checks.

    Default: all keys (including disabled) so full check covers every vendor.
    Pass include_disabled=0 to only enabled keys.
    """
    include_disabled = request.args.get("include_disabled", "1") != "0"
    targets = []
    for v in get_vendors():
        for k in v.get("keys") or []:
            if not include_disabled and k.get("enabled") is False:
                continue
            if k.get("skip_health_monitoring"):
                # Per-key opt-out: bulk/scheduled rounds must not probe it.
                continue
            targets.append({
                "vendor_id": v["id"],
                "vendor_name": v.get("name") or "",
                "key_id": k["id"],
                "key_name": k.get("name") or "",
                "enabled": k.get("enabled", True) is not False,
            })
    return jsonify({"targets": targets, "count": len(targets)})


@app.route("/api/health/check-all", methods=["POST"])
def api_health_check_all():
    """Bulk check (blocking). Prefer progressive client checks for UI progress."""
    from core.scheduler import run_health_check
    body = request.get_json(silent=True) or {}
    include_disabled = body.get("include_disabled", True)
    # record history via scheduler helper
    out = run_health_check(source="manual", include_disabled=bool(include_disabled))
    if out.get("busy"):
        return jsonify({"success": False, "busy": True, "error": out.get("error")}), 409
    results = out.get("results") or []
    if body.get("reconcile", True) and not out.get("error"):
        reconcile_all_async()
    log_event(
        "health.check_all",
        ok=(out.get("summary") or {}).get("ok"),
        fail=(out.get("summary") or {}).get("fail"),
        total=len(results),
    )
    return jsonify({
        "results": results,
        "count": len(results),
        "run_id": out.get("run_id"),
        "summary": out.get("summary"),
        "success": bool(out.get("ok")),
        "error": out.get("error"),
    })


@app.route("/api/health/monitor/status", methods=["GET"])
def api_health_monitor_status():
    from core.scheduler import get_status
    from core.health_checker import get_all_health_status
    from core.data import get_storage_status, get_vendors
    storage = get_storage_status()
    status = get_status(storage_status=storage)
    if status['state'] == 'storage_unavailable':
        return jsonify(status)
    health = get_all_health_status()
    keys = []
    for v in get_vendors():
        for k in v.get("keys") or []:
            ck = f"{v['id']}:{k['id']}"
            h = health.get(ck) or {}
            keys.append({
                "vendor_id": v.get("id"),
                "vendor_name": v.get("name") or "",
                "provider": v.get("provider") or "",
                "key_id": k.get("id"),
                "key_name": k.get("name") or "",
                "enabled": k.get("enabled") is not False,
                "role": k.get("role") or "",
                "skip_health_monitoring": bool(k.get("skip_health_monitoring")),
                "healthy": h.get("healthy"),
                "latency_ms": h.get("latency_ms"),
                "error": h.get("error"),
                "checked_at": h.get("checked_at"),
            })
    ok = sum(1 for x in keys if x.get("healthy") is True)
    fail = sum(1 for x in keys if x.get("healthy") is False)
    unchecked = sum(1 for x in keys if x.get("healthy") is None)
    status["current"] = {
        "total_keys": len(keys),
        "healthy": ok,
        "unhealthy": fail,
        "unchecked": unchecked,
        "keys": keys,
    }
    return jsonify(status)


@app.route("/api/health/monitor/start", methods=["POST"])
def api_health_monitor_start():
    from core.scheduler import enable_monitoring, resume_scheduler
    body = request.get_json(silent=True) or {}
    interval = body.get("interval") or body.get("check_interval_seconds")
    try:
        interval_i = int(interval) if interval is not None else None
    except Exception:
        interval_i = None
    status = enable_monitoring(interval=interval_i)
    # if only resume requested
    if body.get("resume_only"):
        status = resume_scheduler()
    log_event("health.monitor_start", interval=status.get("interval_seconds"))
    return jsonify({"ok": True, **status})


@app.route("/api/health/monitor/stop", methods=["POST"])
def api_health_monitor_stop():
    from core.scheduler import disable_monitoring
    status = disable_monitoring()
    log_event("health.monitor_stop")
    return jsonify({"ok": True, **status})


@app.route("/api/health/monitor/pause", methods=["POST"])
def api_health_monitor_pause():
    from core.scheduler import pause_scheduler
    status = pause_scheduler()
    log_event("health.monitor_pause")
    return jsonify({"ok": True, **status})


@app.route("/api/health/monitor/resume", methods=["POST"])
def api_health_monitor_resume():
    from core.scheduler import resume_scheduler, enable_monitoring, get_status
    body = request.get_json(silent=True) or {}
    if body.get("enable"):
        status = enable_monitoring()
    else:
        status = resume_scheduler()
        # if settings still off, report clearly
        if not status.get("enabled"):
            return jsonify({
                "ok": True,
                "warning": "monitoring still disabled in settings; pass enable=true to turn on",
                **status,
            })
    log_event("health.monitor_resume", enabled=status.get("enabled"))
    return jsonify({"ok": True, **status})


@app.route("/api/health/monitor/run", methods=["POST"])
def api_health_monitor_run_now():
    """Trigger one immediate full check (records history)."""
    from core.scheduler import run_health_check
    body = request.get_json(silent=True) or {}
    include_disabled = body.get("include_disabled", True)
    out = run_health_check(source=str(body.get("source") or "manual"), include_disabled=bool(include_disabled))
    if out.get("busy"):
        return jsonify({"success": False, "busy": True, "error": out.get("error")}), 409
    log_event(
        "health.run_now",
        ok=(out.get("summary") or {}).get("ok"),
        fail=(out.get("summary") or {}).get("fail"),
    )
    return jsonify({
        "success": bool(out.get("ok")),
        "busy": False,
        "run_id": out.get("run_id"),
        "summary": out.get("summary"),
        "error": out.get("error"),
        "count": len(out.get("results") or []),
    })


@app.route("/api/health/history", methods=["GET"])
def api_health_history():
    from core.health_history import list_runs
    limit = request.args.get("limit", 50)
    offset = request.args.get("offset", 0)
    try:
        limit_i = int(limit)
    except Exception:
        limit_i = 50
    try:
        offset_i = int(offset)
    except Exception:
        offset_i = 0
    return jsonify(list_runs(limit=limit_i, offset=offset_i))


@app.route("/api/health/history", methods=["POST"])
def api_health_history_append():
    """Record a progressive / UI-driven full check into history.

    Body: { source?, started_at?, results?: [{vendor_id,key_id,healthy,latency_ms,error}] }
    or { ok, fail, total, duration_ms, failures? }
    """
    from core.health_history import append_run, summarize_results
    from datetime import datetime, timezone
    body = request.get_json(silent=True) or {}
    source = str(body.get("source") or "manual").strip() or "manual"
    results = body.get("results") if isinstance(body.get("results"), list) else []
    compact = []
    for r in results:
        if not isinstance(r, dict):
            continue
        compact.append({
            "vendor_id": r.get("vendor_id"),
            "key_id": r.get("key_id"),
            "healthy": r.get("healthy"),
            "latency_ms": r.get("latency_ms"),
            "error": (r.get("error") or "")[:200] if r.get("healthy") is False else None,
        })
    if compact:
        summary = summarize_results(compact)
    else:
        summary = {
            "ok": int(body.get("ok") or 0),
            "fail": int(body.get("fail") or 0),
            "unknown": int(body.get("unknown") or 0),
            "total": int(body.get("total") or 0),
            "failures": body.get("failures") if isinstance(body.get("failures"), list) else [],
        }
    started = body.get("started_at") or datetime.now(timezone.utc).isoformat()
    finished = body.get("finished_at") or datetime.now(timezone.utc).isoformat()
    duration_ms = body.get("duration_ms")
    try:
        duration_ms = int(duration_ms) if duration_ms is not None else None
    except Exception:
        duration_ms = None
    rec = append_run({
        "source": source,
        "started_at": started,
        "finished_at": finished,
        "duration_ms": duration_ms,
        "ok": summary.get("ok", 0),
        "fail": summary.get("fail", 0),
        "unknown": summary.get("unknown", 0),
        "total": summary.get("total", 0),
        "failures": summary.get("failures") or [],
        "results": compact,
    })
    # update in-memory scheduler summary so status page shows last run
    try:
        from core import scheduler as _sched
        _sched._state["last_finished_at"] = rec.get("finished_at")
        _sched._state["last_summary"] = {
            "ok": summary.get("ok", 0),
            "fail": summary.get("fail", 0),
            "unknown": summary.get("unknown", 0),
            "total": summary.get("total", 0),
            "duration_ms": duration_ms,
            "source": source,
        }
        _sched._state["last_run_id"] = rec.get("id")
        _sched._state["runs_count"] = int(_sched._state.get("runs_count") or 0) + 1
    except Exception:
        pass
    log_event("health.history_append", source=source, ok=summary.get("ok"), fail=summary.get("fail"))
    return jsonify({"ok": True, "run_id": rec.get("id"), "summary": summary})


@app.route("/api/health/history/<run_id>", methods=["GET"])
def api_health_history_detail(run_id):
    from core.health_history import get_run
    rec = get_run(run_id)
    if not rec:
        return jsonify({"error": "not found"}), 404
    return jsonify(rec)


@app.route("/api/health/history", methods=["DELETE"])
def api_health_history_clear():
    from core.health_history import clear_history
    n = clear_history()
    log_event("health.history_clear", removed=n)
    return jsonify({"ok": True, "removed": n})


# ── Batch Import ───────────────────────────────────────────

@app.route("/api/batch/parse", methods=["POST"])
def api_batch_parse():
    data = request.get_json() or {}
    text = data.get("text", "")
    if not text.strip():
        return jsonify({"error": "text is required"}), 400
    entries = parse_batch_text(text)
    return jsonify({"entries": entries, "count": len(entries)})


@app.route("/api/batch/import", methods=["POST"])
def api_batch_apply():
    """Import only — no health checks, no backend reconcile.

    Writes vendors/keys in one disk save. Client should run health only on
    returned pending keys, then optionally push backends once.
    """
    data = request.get_json() or {}
    entries = data.get("entries", [])
    if not entries:
        entries = parse_batch_text(data.get("text", ""))
    if not entries:
        return jsonify({"error": "no entries to import"}), 400

    from core.data import batch_import_entries, import_transaction

    try:
        with import_transaction({"source": "batch.import", "entries": len(entries)}):
            result = batch_import_entries(entries)
    except Exception as e:
        log.exception("batch import aborted and rolled back")
        return jsonify({
            "error": str(e),
            "rolled_back": True,
            "created": [],
            "errors": [{"entry": "transaction", "error": str(e)}],
            "count": 0,
            "pending_health": 0,
            "focus_vendor_id": "",
            "check_targets": [],
        }), 500

    created = result.get("created") or []
    errors = result.get("errors") or []
    pending = int(result.get("pending_health") or 0)
    focus_vendor_id = result.get("focus_vendor_id") or ""

    # Targets for client-side progressive health (imported keys only)
    check_targets = []
    for c in created:
        if c.get("skipped") or not c.get("pending_health"):
            continue
        if c.get("vendor_id") is None or c.get("key_id") is None:
            continue
        check_targets.append({
            "vendor_id": str(c.get("vendor_id")),
            "key_id": str(c.get("key_id")),
            "vendor_name": c.get("vendor") or "",
            "key_name": c.get("key") or "",
        })

    log_event(
        "batch.import",
        imported=sum(1 for c in created if not c.get("skipped")),
        skipped=sum(1 for c in created if c.get("skipped")),
        errors=len(errors),
        pending_health=pending,
        focus_vendor_id=focus_vendor_id or "",
    )
    return jsonify({
        "created": created,
        "errors": errors,
        "count": len(created),
        "pending_health": pending,
        "focus_vendor_id": focus_vendor_id,
        "check_targets": check_targets,
        "message": (
            f"Imported {sum(1 for c in created if not c.get('skipped'))} key(s); "
            f"health check deferred for {pending}"
            if pending else None
        ),
        "undo_available": True,
    })


# Legacy sequential path kept only if something still imports the symbol (tests).
def _batch_import_apply(entries, created, errors):
    from core.data import batch_import_entries
    result = batch_import_entries(entries)
    created.extend(result.get("created") or [])
    errors.extend(result.get("errors") or [])
    return jsonify({
        "created": created,
        "errors": errors,
        "count": len(created),
        "pending_health": result.get("pending_health") or 0,
        "focus_vendor_id": result.get("focus_vendor_id") or "",
        "check_targets": [
            {
                "vendor_id": str(c.get("vendor_id")),
                "key_id": str(c.get("key_id")),
                "vendor_name": c.get("vendor") or "",
                "key_name": c.get("key") or "",
            }
            for c in (result.get("created") or [])
            if c.get("pending_health") and c.get("vendor_id") is not None and c.get("key_id") is not None
        ],
        "undo_available": True,
    })




@app.route("/api/keys/dedupe", methods=["GET"])
def api_keys_dedupe_preview():
    from core.data import dedupe_keys
    result = dedupe_keys(dry_run=True)
    # strip any secrets if present
    return jsonify(result)


@app.route("/api/keys/dedupe", methods=["POST"])
def api_keys_dedupe_apply():
    from core.data import dedupe_keys
    result = dedupe_keys(dry_run=False)
    reconcile_all()
    log_event("keys.dedupe", removed=result.get("removed", 0), groups=result.get("groups", 0))
    return jsonify(result)


@app.route("/api/import/undo", methods=["GET"])
def api_import_undo_status():
    from core.data import load_import_snapshot
    snap = load_import_snapshot()
    if not snap:
        return jsonify({"available": False})
    meta = snap.get("meta") or {}
    bak = snap.get("backup") or {}
    return jsonify({
        "available": True,
        "meta": meta,
        "exported_at": (bak.get("exported_at") if isinstance(bak, dict) else None),
    })


@app.route("/api/import/undo", methods=["POST"])
def api_import_undo_apply():
    from core.data import undo_last_import
    try:
        result = undo_last_import()
        reconcile_all()
        log_event("import.undo", **{k: result.get(k) for k in ("restored",) if k in result})
        return jsonify({"success": True, **result})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 400


@app.route("/api/vendors/<vendor_id>/export-text", methods=["GET"])
def api_vendor_export_text(vendor_id):
    """Export vendor keys as smart-import compatible text lines."""
    v = get_vendor(vendor_id)
    if not v:
        return jsonify({"error": "not found"}), 404
    lines = []
    provider = v.get("provider") or "custom"
    url = (v.get("api_url") or "").rstrip("/")
    ep = (v.get("endpoint_type") or "openai").lower()
    for k in v.get("keys") or []:
        key = (k.get("api_key") or "").strip()
        if not key:
            continue
        # format: provider url key  (+ endpoint for anthropic)
        if ep == "anthropic":
            lines.append(f"{provider} {url} {key} endpoint: anthropic")
        else:
            lines.append(f"{provider} {url} {key}")
    text = "\n".join(lines)
    return jsonify({
        "vendor_id": vendor_id,
        "vendor_name": v.get("name"),
        "count": len(lines),
        "text": text,
    })


# ── Sync ───────────────────────────────────────────────────

@app.route("/api/sync/preview", methods=["GET", "POST"])
def api_sync_preview():
    """Preview reverse-import from backends without writing.

    Returns candidates with duplicate flags (system-wide secret match).
    """
    from backends import get_all as get_all_backends
    from core.data import find_key_anywhere, find_vendor_for_import, _norm_secret

    items = []
    totals = {"new": 0, "duplicate": 0, "backends": 0}
    for name, adapter in get_all_backends().items():
        try:
            candidates = adapter.sync_from_backend() or []
        except Exception as e:
            log.warning("sync preview %s failed: %s", name, e)
            continue
        totals["backends"] += 1
        for v in candidates:
            provider = (v.get("provider") or "custom").strip() or "custom"
            api_url = v.get("api_url") or ""
            vendor_name = v.get("name") or provider
            matched = find_vendor_for_import(provider, api_url, vendor_name)
            for k in v.get("keys") or []:
                secret = _norm_secret(k.get("api_key") or "")
                if not secret:
                    continue
                raw_name = (k.get("name") or "").strip() or f"from {name}"
                hit = find_key_anywhere(secret)
                is_dup = bool(hit)
                if is_dup:
                    totals["duplicate"] += 1
                else:
                    totals["new"] += 1
                items.append({
                    "backend": name,
                    "provider": provider,
                    "vendor_name": vendor_name,
                    "api_url": api_url,
                    "endpoint_type": v.get("endpoint_type") or "openai",
                    "key_name": raw_name,
                    "api_key_preview": (secret[:8] + "…" + secret[-4:]) if len(secret) > 14 else secret[:4] + "…",
                    "api_key": secret,  # needed for selective apply; UI should not display full
                    "duplicate": is_dup,
                    "existing_vendor": (hit[0].get("name") if hit else None),
                    "existing_key": (hit[1].get("name") if hit else None),
                    "will_match_vendor": (matched.get("name") if matched else None),
                    "selected": not is_dup,
                })
    return jsonify({"items": items, "totals": totals, "manual_only": True})


@app.route("/api/sync", methods=["POST"])
def api_sync():
    """Apply reverse-import (manual only).

    Body optional:
      { "items": [ {provider, api_url, vendor_name, endpoint_type, key_name, api_key}, ... ] }
    If items omitted, imports all non-duplicate candidates (legacy behavior).
    """
    from backends import get_all as get_all_backends
    from core.data import (
        add_vendor, add_key, find_vendor_for_import, find_key_anywhere,
        _norm_secret, update_key_data, get_vendor,
    )

    body = request.get_json(silent=True) or {}
    selected = body.get("items")

    from core.data import import_transaction
    try:
        with import_transaction({"source": "sync.import", "selective": isinstance(selected, list)}):
            return _sync_import_apply(selected)
    except Exception as e:
        log.exception("sync import aborted and rolled back")
        return jsonify({
            "error": str(e),
            "rolled_back": True,
            "synced": 0,
            "skipped": 0,
            "results": {},
            "manual_only": True,
            "focus_vendor_id": None,
            "focus_vendor_ids": [],
        }), 500


def _sync_import_apply(selected):
    from backends import get_all as get_all_backends
    from core.data import (
        add_vendor, add_key, find_vendor_for_import, find_key_anywhere,
        _norm_secret, update_key_data,
    )

    total_added = 0
    total_skipped = 0
    results = {}

    focus_vendor_ids = []

    def _import_one(src_backend: str, v: dict, k: dict) -> str:
        """Return 'added' | 'skipped'."""
        nonlocal total_added, total_skipped
        secret = _norm_secret(k.get("api_key") or "")
        from core.downstream import find_downstream_by_secret
        if secret and find_downstream_by_secret(secret):
            total_skipped += 1
            return 'skipped'
        if not secret:
            total_skipped += 1
            return "skipped"
        if find_key_anywhere(secret):
            total_skipped += 1
            return "skipped"
        provider = (v.get("provider") or "custom").strip() or "custom"
        api_url = v.get("api_url") or ""
        vendor = find_vendor_for_import(provider, api_url, v.get("name") or v.get("vendor_name") or "")
        if not vendor:
            # Generate vendor name from URL domain or IP
            try:
                from core.batch_import import smart_vendor_name_from_url
                _name = smart_vendor_name_from_url(api_url) or provider.replace("-", " ").title()
            except Exception:
                _name = provider.replace("-", " ").title()
            vendor = add_vendor(
                v.get("name") or v.get("vendor_name") or _name,
                provider,
                api_url,
                v.get("endpoint_type") or "openai",
            )
        if not vendor:
            total_skipped += 1
            return "skipped"
        vendor_id = vendor["id"]
        raw_name = (k.get("name") or k.get("key_name") or "").strip() or f"from {src_backend}"
        entry = add_key(vendor_id, raw_name, secret)
        if not entry or entry.get("_existing"):
            total_skipped += 1
            # Still track vendor_id for focus even when key already exists
            if vendor_id and vendor_id not in focus_vendor_ids:
                focus_vendor_ids.append(vendor_id)
            return "skipped"
        total_added += 1
        if vendor_id and vendor_id not in focus_vendor_ids:
            focus_vendor_ids.append(vendor_id)
        models = k.get("models")
        if models:
            try:
                update_key_data(vendor_id, entry["id"], models=models)
            except Exception:
                pass
        return "added"

    if isinstance(selected, list):
        # Selective apply from preview
        by_backend = {}
        for it in selected:
            if not isinstance(it, dict):
                continue
            if it.get("selected") is False or it.get("duplicate"):
                total_skipped += 1
                continue
            b = it.get("backend") or "import"
            v = {
                "provider": it.get("provider"),
                "api_url": it.get("api_url"),
                "name": it.get("vendor_name") or it.get("name"),
                "endpoint_type": it.get("endpoint_type") or "openai",
            }
            k = {
                "name": it.get("key_name") or it.get("name"),
                "api_key": it.get("api_key"),
                "models": it.get("models"),
            }
            status = _import_one(b, v, k)
            by_backend.setdefault(b, {"added": 0, "skipped": 0})
            by_backend[b][status if status in ("added", "skipped") else "skipped"] += 1
        results = by_backend
    else:
        for name, adapter in get_all_backends().items():
            try:
                candidates = adapter.sync_from_backend() or []
                added = skipped = 0
                for v in candidates:
                    for k in v.get("keys") or []:
                        st = _import_one(name, v, k)
                        if st == "added":
                            added += 1
                        else:
                            skipped += 1
                results[name] = {"added": added, "skipped": skipped, "candidates": len(candidates)}
            except Exception as e:
                log.exception("sync_from_backend failed for %s", name)
                # hard failure after partial writes → abort transaction
                raise RuntimeError(f"sync import failed for backend {name}: {e}") from e

    log_event("sync.import", added=total_added, skipped=total_skipped)
    focus_vendor_id = focus_vendor_ids[-1] if focus_vendor_ids else None
    return jsonify({
        "synced": total_added,
        "skipped": total_skipped,
        "results": results,
        "manual_only": True,
        "focus_vendor_id": focus_vendor_id,
        "focus_vendor_ids": focus_vendor_ids,
        "undo_available": True,
    })


@app.route("/api/sync/push/preview", methods=["GET", "POST"])
def api_sync_push_preview():
    """Dry-run push: list backends that would be written or skipped (no writes)."""
    try:
        from backends import preview_push_all
        return jsonify(preview_push_all())
    except Exception as e:
        log.exception("push preview failed")
        return jsonify({"error": str(e)}), 500


@app.route("/api/sync/push", methods=["POST"])
def api_sync_push():
    """Push system keys to backend engines (reconcile).

    Default is async so the UI (and health-check finish path) is not blocked by
    slow backends such as OpenClaw full rewrites. Pass ``{"wait": true}`` for
    a blocking push that returns per-backend results.

    Optional body:
      - ``{"vendor_ids": [...]}`` limits the push to those vendors
      - ``{"key_ids": ["vid:kid", ...]}`` pushes only specific vendor:key pairs
        (single-key sync always uses wait mode to guarantee config is written).
      - ``{"model_ids": [...]}`` limits the push to specific models (best-effort,
        only adapters that support per-key model filtering honour it).

    ``vendor_ids`` / ``key_ids`` are currently **promoted to a full reconcile**
    for safety (see ``backends.normalize_push_scope``): honouring them would let
    most adapters delete other vendors' entries from the engine config files.
    When that happens the response carries ``scope_promoted: true``.
    """
    try:
        body = request.get_json(silent=True) or {}
        stats = {}
        vendor_ids = body.get("vendor_ids")
        if isinstance(vendor_ids, list):
            vendor_ids = [str(v) for v in vendor_ids if str(v).strip()] or None
        else:
            vendor_ids = None
        key_ids = body.get("key_ids")
        if isinstance(key_ids, list):
            key_ids = [str(k) for k in key_ids if str(k).strip()] or None
        else:
            key_ids = None
        model_ids = body.get("model_ids")
        if isinstance(model_ids, list):
            model_ids = [str(m) for m in model_ids if str(m).strip()] or None
        else:
            model_ids = None
        # Explicit "sync this key/vendor now" buttons skip health verdicts:
        # clicking sync is an instruction, not a request for another probe.
        force = bool(body.get("force"))
        # Remember whether the caller asked for a scope: reconcile_all() promotes
        # scoped pushes to a full reconcile for safety, so report it back.
        scope_requested = bool(vendor_ids or key_ids)
        wait = bool(body.get("wait")) or request.args.get("wait") in ("1", "true", "yes")
        # Single-key pushes use wait mode to
        # guarantee the backend config file is written before the frontend
        # marks the sync task as complete.
        if not wait and (key_ids or model_ids):
            wait = True
        if not wait:
            reconcile_all_async(vendor_ids=vendor_ids, key_ids=key_ids, model_ids=model_ids)
            log_event("sync.push", mode="async", vendors=len(vendor_ids) if vendor_ids else "all")
            return jsonify({
                "success": True,
                "async": True,
                "message": "Backend sync started in background",
                "ok": 0,
                "fail": 0,
                "skipped": 0,
                "scope_promoted": bool(scope_requested),
            })
        results = reconcile_all(vendor_ids=vendor_ids, key_ids=key_ids, model_ids=model_ids,
                                stats=stats, force=force)
        log_event("sync.push", backends=len(results or {}), mode="wait", vendors=len(vendor_ids) if vendor_ids else "all")
        ok = sum(1 for r in (results or {}).values() if r.get("ok"))
        fail = sum(1 for r in (results or {}).values() if not r.get("ok") and not r.get("skipped"))
        skipped = sum(1 for r in (results or {}).values() if r.get("skipped"))
        return jsonify({
            "success": fail == 0,
            "async": False,
            "message": f"Pushed: {ok} ok, {fail} failed, {skipped} skipped",
            "results": results or {},
            "ok": ok,
            "fail": fail,
            "skipped": skipped,
            "keys": stats,
            "force": force,
            # Scoped pushes are promoted to a full reconcile (see
            # backends.normalize_push_scope) so no other vendor's entries are
            # deleted. Tell the caller its scope was widened.
            "scope_promoted": bool(scope_requested),
        })
    except Exception as e:
        log.exception("push failed")
        return jsonify({"success": False, "error": str(e)}), 500


@app.route("/api/sync/push/stream", methods=["POST"])
def api_sync_push_stream():
    """SSE stream of per-backend reconcile progress for the task center.

    Body may includ ``vendor_ids`` / ``key_ids`` / ``model_ids`` scope (single
    key / single vendor / single model sync). Emits one ``data:`` event per
    backend as it finishes, e.g. ``{"done":2,"total":11,"name":"opencode","ok":true}``.
    """
    from flask import Response, stream_with_context
    import queue, threading

    def _events():
        q = queue.Queue()
        body = request.get_json(silent=True) or {}
        vendor_ids = body.get("vendor_ids") if isinstance(body.get("vendor_ids"), list) else None
        key_ids = body.get("key_ids") if isinstance(body.get("key_ids"), list) else None
        model_ids = body.get("model_ids") if isinstance(body.get("model_ids"), list) else None
        vendor_ids = [str(v) for v in vendor_ids if str(v).strip()] or None if vendor_ids else None
        key_ids = [str(k) for k in key_ids if str(k).strip()] or None if key_ids else None
        model_ids = [str(m) for m in model_ids if str(m).strip()] or None if model_ids else None
        force = bool(body.get("force"))

        results = {}
        stats = {}

        def cb(done, total, name, res):
            results[name] = dict(res)
            q.put(("progress", done, total, name, dict(res)))

        def _worker():
            try:
                reconcile_all(
                    vendor_ids=vendor_ids, key_ids=key_ids, model_ids=model_ids,
                    progress_callback=cb, stats=stats, force=force,
                )
            except Exception as e:
                q.put(("error", str(e)[:500]))
            finally:
                # Authoritative end-of-stream signal. Never infer completion
                # from the progress counter: skipped backends used to move the
                # counter past ``total``, so the terminal event was never sent
                # and this generator blocked on q.get() forever.
                q.put(("done", dict(results)))

        t = threading.Thread(target=_worker, daemon=True)
        t.start()

        while True:
            try:
                msg = q.get(timeout=15)
            except queue.Empty:
                if not t.is_alive():
                    break
                # SSE comment keeps the connection alive (and surfaces dead
                # clients/proxies) even when one adapter is slow.
                yield ": keepalive\n\n"
                continue
            if msg[0] == "progress":
                _, done, total, name, res = msg
                yield f"data: {json.dumps({'done': done, 'total': total, 'name': name, 'ok': bool(res.get('ok')), 'skipped': bool(res.get('skipped')), 'error': (res.get('error') or '')[:200]})}\n\n"
            elif msg[0] == "done":
                final = msg[1]
                ok = sum(1 for r in final.values() if r.get("ok"))
                fail = sum(1 for r in final.values() if not r.get("ok") and not r.get("skipped"))
                skipped = sum(1 for r in final.values() if r.get("skipped"))
                yield f"data: {json.dumps({'done': 'done', 'ok': ok, 'fail': fail, 'skipped': skipped, 'total': ok + fail, 'keys': stats, 'force': force, 'results': final})}\n\n"
                break
            elif msg[0] == "error":
                yield f"data: {json.dumps({'error': msg[1]})}\n\n"
                break

    return Response(stream_with_context(_events()), mimetype="text/event-stream",
                    headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.route("/api/sync/last-push", methods=["GET"])
def api_last_push():
    from core.data import get_settings
    return jsonify(get_settings().get("last_push") or {})


@app.route("/api/data/recovery", methods=["GET"])
def api_data_recovery():
    from core.data import get_data_recovery_notice
    notice = get_data_recovery_notice()
    return jsonify({"notice": notice})


@app.route("/api/data/recovery/ack", methods=["POST"])
def api_data_recovery_ack():
    from core.data import ack_data_recovery
    return jsonify({"success": True, "notice": ack_data_recovery()})


@app.route("/api/backup/export", methods=["GET", "POST"])
def api_backup_export():
    from core.data import export_backup
    from core.crypto_backup import is_encrypted_backup
    import json as _json
    password = ""
    if request.method == "POST":
        body = request.get_json(silent=True) or {}
        password = str(body.get("password") or "")
    else:
        password = str(request.args.get("password") or "")
    try:
        payload = export_backup(password=password)
    except RuntimeError as exc:
        return jsonify({'error': str(exc)}), 423
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 409
    encrypted = is_encrypted_backup(payload)
    if encrypted:
        n_vendors = "?"
        log_event("backup.export", encrypted=True)
        fname = "ai-switch-backup.enc.json"
    else:
        n_vendors = len((payload.get("data") or {}).get("vendors") or [])
        log_event("backup.export", encrypted=False, vendors=n_vendors)
        fname = "ai-switch-backup.json"
    body = _json.dumps(payload, ensure_ascii=False, indent=2)
    resp = make_response(body)
    resp.headers["Content-Type"] = "application/json; charset=utf-8"
    resp.headers["Content-Disposition"] = f"attachment; filename={fname}"
    return resp


@app.route("/api/backup/import", methods=["POST"])
def api_backup_import():
    from core.data import import_backup, import_transaction
    body = request.get_json(silent=True) or {}
    mode = (body.get("mode") or request.args.get("mode") or "merge").lower()
    password = str(body.get("password") or "")
    # allow either full payload or {backup: {...}, mode}
    payload = body.get("backup") if isinstance(body.get("backup"), dict) else body
    try:
        with import_transaction({"source": "backup_import", "mode": mode}):
            result = import_backup(payload, mode=mode, password=password)
        reconcile_all()
        log_event("backup.import", mode=mode, **{k: result.get(k) for k in result if k != "items"})
        return jsonify({"success": True, "undo_available": True, **result})
    except Exception as e:
        return jsonify({"success": False, "error": str(e), "rolled_back": True}), 400


@app.route("/api/policies", methods=["GET"])
def api_list_policies():
    from core.data import list_policy_templates
    return jsonify(list_policy_templates())


@app.route("/api/policies", methods=["POST"])
def api_save_policy():
    from core.data import save_policy_template
    data = request.get_json(silent=True) or {}
    name = (data.get("name") or "").strip()
    if not name:
        return jsonify({"error": "name required"}), 400
    try:
        entry = save_policy_template(
            name,
            description=str(data.get("description") or ""),
            settings=data.get("settings") if isinstance(data.get("settings"), dict) else None,
        )
        log_event("policy.save", id=entry.get("id"), name=entry.get("name"))
        return jsonify(entry)
    except Exception as e:
        return jsonify({"error": str(e)}), 400


@app.route("/api/policies/<template_id>/apply", methods=["POST"])
def api_apply_policy(template_id):
    from core.data import apply_policy_template
    from core.scheduler import restart_scheduler
    try:
        settings = apply_policy_template(template_id)
        try:
            restart_scheduler()
        except Exception:
            pass
        log_event("policy.apply", id=template_id)
        # never echo access_token
        out = dict(settings or {})
        if "access_token" in out:
            out["access_token_set"] = bool(out.pop("access_token"))
        return jsonify({"ok": True, "settings": out})
    except ValueError as e:
        return jsonify({"error": str(e)}), 404
    except Exception as e:
        return jsonify({"error": str(e)}), 400


@app.route("/api/policies/<template_id>", methods=["DELETE"])
def api_delete_policy(template_id):
    from core.data import delete_policy_template
    try:
        if not delete_policy_template(template_id):
            return jsonify({"error": "not found"}), 404
        log_event("policy.delete", id=template_id)
        return jsonify({"ok": True})
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        return jsonify({"error": str(e)}), 400


# ── Gateway ────────────────────────────────────────────────

@app.route("/api/gateway/status", methods=["GET"])
def api_gateway_status():
    ocp = get_backend("openclaw")
    if ocp:
        status = ocp.get_status()
        health = get_all_health_status()
        status["health"] = health
        status["openclaw_version"] = ocp.get_version()
        status["manager_version"] = "2.0.5"
        status["min_openclaw_version"] = "2026.3.0"
        status["recommended_openclaw_version"] = "2026.6.11"
        return jsonify(status)
    return jsonify({"running": False, "enabled": False, "message": "OpenClaw backend not available"})


@app.route("/api/gateway/restart", methods=["POST"])
def api_gateway_restart():
    lang = _current_lang()
    ocp = get_backend("openclaw")
    if ocp:
        result = ocp.restart()
        if result.get("success"):
            result["message"] = _t("alert.restartSuccess", lang)
        else:
            result["message"] = result.get("message") or _t("alert.restartFailed", lang)
        return jsonify(result)
    return jsonify({"success": False, "message": "OpenClaw backend not available"})


@app.route("/api/gateway/config", methods=["GET"])
def api_get_gateway_config():
    settings = get_settings()
    return jsonify(settings.get("gateway", {"mode": "local"}))


@app.route("/api/gateway/config", methods=["POST"])
def api_save_gateway_config():
    data = request.get_json() or {}
    update_settings(gateway=data)
    return jsonify({"ok": True})


@app.route("/api/gateway/remote/test", methods=["POST"])
def api_test_remote_gateway():
    from core.remote import ssh_test_connection, gateway_test_connection
    data = request.get_json() or {}
    conn_type = data.get("type", "")
    if conn_type == "ssh":
        result = ssh_test_connection(data)
        log_event("gateway.remote_test", type="ssh", success=bool(result.get("success")))
        return jsonify(result)
    elif conn_type == "gateway":
        result = gateway_test_connection(data)
        log_event("gateway.remote_test", type="gateway", success=bool(result.get("success")))
        return jsonify(result)
    return jsonify({"success": False, "message": "unknown type"})


@app.route("/api/gateway/remote/save", methods=["POST"])
def api_save_remote_gateway():
    """Persist remote gateway connection into settings.gateway."""
    data = request.get_json() or {}
    conn_type = data.get("type", "ssh")
    gateway = {
        "mode": "remote",
        "type": conn_type,
    }
    if conn_type == "ssh":
        gateway.update({
            "host": str(data.get("host") or "").strip(),
            "port": int(data.get("port") or 22),
            "user": str(data.get("user") or "").strip(),
            "key_file": str(data.get("key_file") or "").strip(),
            "config_path": str(data.get("config_path") or "~/.openclaw").strip(),
        })
        if not gateway["host"]:
            return jsonify({"error": "host required"}), 400
    else:
        gateway.update({
            "url": str(data.get("url") or "").strip(),
            "token": str(data.get("token") or "").strip(),
        })
        if not gateway["url"]:
            return jsonify({"error": "url required"}), 400
    update_settings(gateway=gateway)
    log_event("gateway.remote_save", type=conn_type, mode="remote")
    # never echo secrets fully
    out = dict(gateway)
    if out.get("token"):
        out["token"] = "***"
    return jsonify({"ok": True, "gateway": out})


@app.route("/api/profiles", methods=["GET"])
def api_list_profiles():
    return jsonify(list_profiles())


@app.route("/api/profiles", methods=["POST"])
def api_save_profile():
    data = request.get_json() or {}
    name = (data.get("name") or "").strip()
    if not name:
        return jsonify({"error": "name required"}), 400
    try:
        result = save_profile(name, label=str(data.get("label") or ""))
        log_event("profile.save", name=result.get("name"))
        return jsonify(result)
    except Exception as e:
        return jsonify({"error": str(e)}), 400


@app.route("/api/profiles/<name>/switch", methods=["POST"])
def api_switch_profile(name):
    try:
        result = switch_profile(name)
        reconcile_all()
        log_event("profile.switch", name=name)
        return jsonify(result)
    except FileNotFoundError as e:
        return jsonify({"error": str(e)}), 404
    except Exception as e:
        return jsonify({"error": str(e)}), 400


@app.route("/api/profiles/<name>", methods=["DELETE"])
def api_delete_profile(name):
    if not delete_profile(name):
        return jsonify({"error": "not found"}), 404
    log_event("profile.delete", name=name)
    return jsonify({"ok": True})


@app.route("/api/profiles/export", methods=["GET", "POST"])
def api_export_profile():
    """Export named profile or current workspace. Optional password encrypts file."""
    from core.data import export_profile
    from core.crypto_backup import is_encrypted_backup
    import json as _json
    password = ""
    name = ""
    if request.method == "POST":
        body = request.get_json(silent=True) or {}
        password = str(body.get("password") or "")
        name = str(body.get("name") or "")
    else:
        password = str(request.args.get("password") or "")
        name = str(request.args.get("name") or "")
    try:
        payload = export_profile(name, password=password)
    except FileNotFoundError as e:
        return jsonify({"error": str(e)}), 404
    except Exception as e:
        return jsonify({"error": str(e)}), 400
    encrypted = is_encrypted_backup(payload)
    label = name or "workspace"
    fname = f"ai-switch-profile-{label}{'.enc' if encrypted else ''}.json"
    body = _json.dumps(payload, ensure_ascii=False, indent=2)
    resp = app.response_class(body, mimetype="application/json; charset=utf-8")
    resp.headers["Content-Disposition"] = f'attachment; filename="{fname}"'
    log_event("profile.export", name=label or "workspace", encrypted=encrypted)
    return resp


@app.route("/api/profiles/import", methods=["POST"])
def api_import_profile():
    """Import shared profile file (optionally encrypted).

    Body: { profile|backup, password?, name?, activate?, mode? }
    """
    from core.data import import_profile_file
    body = request.get_json(silent=True) or {}
    password = str(body.get("password") or "")
    name = str(body.get("name") or "")
    activate = bool(body.get("activate"))
    mode = str(body.get("mode") or "replace")
    payload = body.get("profile") if isinstance(body.get("profile"), dict) else body.get("backup")
    if not isinstance(payload, dict):
        payload = body if isinstance(body, dict) else None
    if not isinstance(payload, dict):
        return jsonify({"error": "profile payload required"}), 400
    # strip control fields if full body was used as payload
    if "profile" in payload or "backup" in payload:
        payload = payload.get("profile") or payload.get("backup") or payload
    try:
        result = import_profile_file(
            payload,
            password=password,
            name=name,
            activate=activate,
            mode=mode,
        )
        reconcile_all()
        log_event(
            "profile.import",
            name=result.get("name"),
            activated=bool(result.get("activated")),
            vendors=result.get("vendors"),
        )
        return jsonify({"success": True, **result})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 400


# ── Downstream keys (routing aggregate) ─────────────────────

@app.route("/api/gateway", methods=["GET"])
def api_gateway_state():
    from core import gateway
    from core.gateway_budget import snapshot
    data = gateway._load_data()
    groups = [dict(group, status=gateway.group_status(group, data)) for group in gateway.groups()]
    return jsonify(groups=groups, catalog=gateway.catalog(), cooldowns=list(gateway.cooldowns().values()), budgets=snapshot())


@app.get('/api/gateway/plugins/usage')
def api_plugin_usage():
    from core import gateway
    items = []
    for trace in gateway.traces():
        plugin = trace.get('plugin')
        if plugin:
            items.append(dict(at=trace.get('at'), status=trace.get('status'), id=plugin['id'],
                              fields=plugin['fields'], model=trace.get('requested_model')))
    return jsonify(items=items)


@app.route('/api/gateway/plugins', methods=['GET', 'POST'])
def api_gateway_plugins():
    from core import gateway_plugins
    if request.method == 'GET':
        return jsonify(gateway_plugins.catalog())
    if request.content_length and request.content_length > 8192:
        return jsonify(error='manifest_too_large'), 413
    try:
        return jsonify(gateway_plugins.change(request.get_json(silent=True)))
    except LookupError:
        return jsonify(error='stale_revision'), 409
    except ValueError as exc:
        return jsonify(error=str(exc)), 400


@app.route('/api/gateway/alias', methods=['GET', 'POST'])
def api_gateway_alias():
    from core import gateway_alias
    if request.method == 'GET':
        return jsonify(history=gateway_alias.history())
    try:
        return jsonify(gateway_alias.change(request.get_json(silent=True)))
    except LookupError:
        return jsonify(error='stale_revision'), 409
    except ValueError as exc:
        return jsonify(error=str(exc)), 400


@app.route("/api/gateway/groups", methods=["POST"])
@app.route("/api/gateway/groups/<group_id>", methods=["PUT", "DELETE"])
def api_gateway_group(group_id=None):
    from core import gateway
    if request.method == "DELETE":
        gateway.delete_group(group_id)
        log_event("gateway.group.delete", id=group_id)
        return jsonify(ok=True)
    try:
        row = gateway.save_group(request.get_json(silent=True), group_id)
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    except LookupError as exc:
        return jsonify(error=str(exc)), 404
    log_event("gateway.group.save", id=row["id"], name=row["name"])
    return jsonify(row), 201 if request.method == "POST" else 200


@app.route("/api/gateway/requests", methods=["GET"])
def api_gateway_requests():
    from core.gateway import traces
    rows = traces()
    query = request.args.get("q", "").strip().lower()[:200]
    status = request.args.get("status", "")
    if query:
        rows = [r for r in rows if query in json.dumps(r, ensure_ascii=False).lower()]
    if status:
        rows = [r for r in rows if r["status"] == status]
    try:
        page = max(1, int(request.args.get("page", 1)))
    except ValueError:
        return jsonify(error="Invalid page"), 400
    return jsonify(items=rows[(page - 1) * 25:page * 25], total=len(rows), page=page)


@app.get('/api/gateway/metrics')
def api_gateway_metrics():
    from core.gateway import traces
    from core.gateway_metrics import request_metrics
    return jsonify(request_metrics(traces()))


@app.get('/api/gateway/requests/active')
def api_gateway_active_requests():
    from core.gateway import active_requests
    response = jsonify(active_requests())
    response.cache_control.no_store = True
    return response


@app.route("/api/gateway/requests/<request_id>", methods=["GET"])
def api_gateway_request(request_id):
    from core.gateway import traces
    row = next((r for r in traces() if r["id"] == request_id), None)
    return (jsonify(row), 200) if row else (jsonify(error="Request not found"), 404)

@app.route("/api/downstream", methods=["GET"])
def api_list_downstream():
    from core.downstream import list_downstream_keys
    return jsonify({"keys": list_downstream_keys(include_secret=False)})


@app.route("/api/downstream", methods=["POST"])
def api_create_downstream():
    from core.downstream import create_downstream_key
    data = request.get_json(silent=True) or {}
    name = (data.get("name") or "").strip()
    if not name:
        return jsonify({"error": "name required"}), 400
    from core.gateway_budget import policy
    try:
        daily = policy(data.get('daily_budget', {}))
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    entry = create_downstream_key(
        name,
        endpoint_types=data.get("endpoint_types"),
        selected_models=data.get("selected_models"),
        auto_update=bool(data.get("auto_update", True)),
        notes=str(data.get("notes") or ""),
        enabled=bool(data.get("enabled", True)),
        model_prices=data.get("model_prices"),
        daily_budget=daily,
    )
    log_event("downstream.create", id=entry.get("id"), name=entry.get("name"))
    # return secret once on create
    return jsonify(entry), 201


@app.route("/api/downstream/models", methods=["GET"])
def api_downstream_models():
    from core.downstream import available_models_catalog
    endpoint = (request.args.get("endpoint") or request.args.get("endpoints") or "").strip()
    return jsonify(available_models_catalog(endpoint=endpoint or None))


@app.route("/api/downstream/<key_id>", methods=["GET"])
def api_get_downstream(key_id):
    from core.downstream import get_downstream_key
    include = request.args.get("secret") == "1"
    d = get_downstream_key(key_id, include_secret=include)
    if not d:
        return jsonify({"error": "not found"}), 404
    return jsonify(d)


@app.route("/api/downstream/<key_id>", methods=["PUT"])
def api_update_downstream(key_id):
    from core.downstream import update_downstream_key
    data = request.get_json(silent=True) or {}
    from core.gateway_budget import policy
    try:
        options = {'daily_budget': policy(data['daily_budget'])} if 'daily_budget' in data else {}
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    entry = update_downstream_key(
        key_id,
        name=data.get("name"),
        enabled=data.get("enabled") if "enabled" in data else None,
        auto_update=data.get("auto_update") if "auto_update" in data else None,
        notes=data.get("notes") if "notes" in data else None,
        endpoint_types=data.get("endpoint_types") if "endpoint_types" in data else None,
        selected_models=data.get("selected_models") if "selected_models" in data else None,
        model_prices=data.get("model_prices") if "model_prices" in data else None,
        rotate_secret=bool(data.get("rotate_secret")),
        rebuild=bool(data.get("rebuild", True)),
        **options,
    )
    if not entry:
        return jsonify({"error": "not found"}), 404
    # strip None-only updates: update_downstream_key treats missing differently
    # Re-call more carefully if only partial fields - already handled inside
    log_event("downstream.update", id=key_id)
    out = dict(entry)
    if not data.get("rotate_secret") and "api_key" in out:
        sec = out.get("api_key") or ""
        out["api_key_preview"] = (sec[:12] + "…" + sec[-4:]) if len(sec) > 18 else (sec[:8] + "…")
        out.pop("api_key", None)
    return jsonify(out)


@app.route("/api/downstream/<key_id>", methods=["DELETE"])
def api_delete_downstream(key_id):
    from core.downstream import delete_downstream_key
    if not delete_downstream_key(key_id):
        return jsonify({"error": "not found"}), 404
    log_event("downstream.delete", id=key_id)
    return jsonify({"ok": True})


@app.route("/api/downstream/<key_id>/rebuild", methods=["POST"])
def api_rebuild_downstream(key_id):
    from core.downstream import rebuild_downstream_routes
    entry = rebuild_downstream_routes(key_id)
    if not entry:
        return jsonify({"error": "not found"}), 404
    log_event("downstream.rebuild", id=key_id, routes=entry.get("route_source_count"))
    out = dict(entry)
    if "api_key" in out:
        sec = out.pop("api_key") or ""
        out["api_key_preview"] = (sec[:12] + "…" + sec[-4:]) if len(sec) > 18 else (sec[:8] + "…")
    return jsonify(out)


@app.route("/api/downstream/rebuild-all", methods=["POST"])
def api_rebuild_all_downstream():
    from core.downstream import rebuild_all_downstream_routes
    result = rebuild_all_downstream_routes()
    log_event("downstream.rebuild_all", **result)
    return jsonify(result)


# ── Public OpenAI / Anthropic compatible API ───────────────

def _extract_bearer():
    auth = request.headers.get("Authorization") or ""
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    # Anthropic uses x-api-key
    xk = request.headers.get("x-api-key") or request.headers.get("X-Api-Key") or ""
    xk = xk or request.headers.get("x-goog-api-key") or request.headers.get("X-Goog-Api-Key") or ""
    if xk:
        return xk.strip()
    query_key = request.args.get("key") or ""
    if query_key:
        return query_key.strip()
    return auth.strip()


def _downstream_auth():
    from core.downstream import find_downstream_by_secret
    secret = _extract_bearer()
    if not secret:
        return None, (jsonify({"error": {"message": "Missing API key", "type": "auth_error"}}), 401)
    d = find_downstream_by_secret(secret)
    if not d:
        return None, (jsonify({"error": {"message": "Invalid API key", "type": "auth_error"}}), 401)
    if d.get("enabled") is False:
        return None, (jsonify({"error": {"message": "API key disabled", "type": "auth_error"}}), 403)
    return d, None


def _join_url(base: str, *parts: str) -> str:
    url = (base or "").rstrip("/")
    for p in parts:
        sp = (p or "").lstrip("/")
        if not sp:
            continue
        last = url.split("/")[-1] if url else ""
        if last and sp.startswith(last + "/"):
            sp = sp[len(last) + 1:]
        elif last == sp.split("/")[0] and "/" in sp:
            # avoid /v1/v1/...
            pass
        url = url.rstrip("/") + "/" + sp
    return url


def _adapt_freeai_media(payload: bytes) -> bytes:
    """Reshape free.ai's image answer into OpenAI's ``{data: [{url}]}``.

    free.ai returns ``{job_id, url, image_url, share_url}``. Clients written
    against ``/v1/images/generations`` read ``data[0].url``, so passing the
    native body through would look like an empty result rather than an error.
    """
    try:
        body = json.loads(payload or b"{}")
    except Exception:
        return payload
    if not isinstance(body, dict):
        return payload
    url = str(body.get("image_url") or body.get("url") or "").strip()
    if not url:
        return payload
    return json.dumps({"created": int(datetime.now().timestamp()), "data": [{"url": url}]}).encode()


def _proxy_upstream(vendor: dict, key: dict, *, path: str, body: bytes, headers: dict, stream: bool):
    api_url = normalize_api_url(vendor.get("proxy_target") or vendor.get("api_url") or "")
    if not api_url:
        raise ValueError("upstream has no api_url")
    url = _join_url(api_url, wire_path(api_url, path))
    hdrs = {k: v for k, v in headers.items() if k.lower() not in ("host", "content-length", "authorization", "x-api-key")}
    # inject upstream auth
    ep = (vendor.get("endpoint_type") or "openai").lower()
    if ep in ("anthropic", "claude"):
        hdrs["x-api-key"] = key["api_key"]
        hdrs.setdefault("anthropic-version", request.headers.get("anthropic-version") or "2023-06-01")
        hdrs["content-type"] = "application/json"
    else:
        hdrs["Authorization"] = "Bearer " + key["api_key"]
        hdrs["content-type"] = "application/json"
    # Vendor-configured custom headers (User-Agent, originator, OpenAI-Beta,
    # session-id, ...). Applied last so they override forwarded client values,
    # but never allowed to break transport or the key we just injected.
    for hk, hv in vendor_headers(vendor).items():
        low = hk.lower()
        if low in ("host", "content-length", "authorization", "x-api-key"):
            continue
        for existing in [k for k in hdrs if k.lower() == low]:
            hdrs.pop(existing, None)
        hdrs[hk] = hv
    method = request.method if request.method != "GET" else "POST"
    r = py_requests.request(
        method=method, url=url, headers=hdrs, data=body, stream=stream,
        verify=False, timeout=120,
    )
    # Some OpenAI-compatible gateways expose their API only below /v1 while
    # users store the bare host. Retry that alternate path only for routing
    # failures, preserving the existing URL behavior for all other responses.
    base_low = api_url.lower().rstrip("/")
    has_version = bool(re.search(r"/v\d+(?:/|$)", base_low))
    if r.status_code in (404, 405) and not has_version and not path.startswith("v1/"):
        versioned_url = _join_url(api_url, "v1", path)
        if versioned_url != url:
            try:
                r.close()
            except Exception:
                pass
            r = py_requests.request(
                method=method, url=versioned_url, headers=hdrs, data=body,
                stream=stream, verify=False, timeout=120,
            )
            url = versioned_url
    return r, url


@app.route("/v1/models", methods=["GET"])
@app.route("/api/v1/models", methods=["GET"])
def api_public_models():
    d, err = _downstream_auth()
    if err:
        return err
    from core.downstream import list_models_for_downstream
    models = list_models_for_downstream(d)
    from core import gateway
    from core.gateway import groups, candidates
    for group in groups():
        if group["downstream_id"] == str(d["id"]) and group["enabled"] and candidates(d, gateway.exposed_model(group), group["protocol"])[1]:
            models.append({"id": gateway.exposed_model(group), "object": "model", "owned_by": "ai-switch", "routing_group": True})
    return jsonify({"object": "list", "data": models})


def _gateway_send(member, payload, endpoint, deadline, *, client_socket=None, protocol_headers=None, shared_guard=None):
    from core.gateway import PROTOCOLS
    from core.gateway_transport import RequestGuard, GuardedAdapter
    vendor, key = member["vendor"], member["key"]
    base = normalize_api_url(vendor.get("proxy_target") or vendor.get("api_url") or "")
    path = PROTOCOLS[endpoint]
    headers = {"Content-Type": "application/json", "Accept": "text/event-stream" if payload.get("stream") is True else "application/json"}
    for name in ("anthropic-version", "anthropic-beta", "OpenAI-Beta"):
        value = (protocol_headers or {}).get(name)
        if value:
            headers[name] = value
    for name, value in vendor_headers(vendor).items():
        if name.lower() not in ("host", "content-length", "authorization", "api-key", "x-api-key", "x-goog-api-key", "cookie", "connection", "transfer-encoding"):
            for old in list(headers):
                if old.lower() == name.lower():
                    headers.pop(old)
            headers[name] = value
    if endpoint == "anthropic_messages":
        headers["x-api-key"] = key["api_key"]
        if not any(name.lower() == "anthropic-version" for name in headers):
            headers["anthropic-version"] = "2023-06-01"
    elif endpoint == "gemini_generate":
        headers["x-goog-api-key"] = key["api_key"]
    elif endpoint == 'openai_chat':
        from core.providers import chat_key_header
        headers.update(chat_key_header(vendor, key['api_key']))
    else:
        headers["Authorization"] = "Bearer " + key["api_key"]
    if endpoint == "gemini_generate":
        model_id = str(payload.get("model") or member.get("model") or "").removeprefix("models/")
        if not model_id or ":" in model_id:
            raise ValueError("Invalid Gemini model")
        gemini_base = base
        if not re.search(r"/v\d+(?:beta\d*)?(?:/|$)", gemini_base.lower()):
            gemini_base = _join_url(gemini_base, "v1beta")
        action = "streamGenerateContent" if payload.get("stream") is True else "generateContent"
        url = _join_url(gemini_base, "models", quote(model_id, safe="")) + ":" + action
        if payload.get("stream") is True:
            url += "?alt=sse"
        payload = dict(payload)
        for field in ("model", "stream", "stream_options"):
            payload.pop(field, None)
    else:
        url = _join_url(base, wire_path(base, path))
    session = py_requests.Session()
    session.headers["User-Agent"] = "AI-Switch/Gateway"
    guard = shared_guard or RequestGuard(deadline, client_socket)
    response = None
    try:
        adapter = GuardedAdapter(guard)
        session.mount("http://", adapter)
        session.mount("https://", adapter)
        response = session.post(url, json=payload, headers=headers, stream=True, verify=False,
                                timeout=guard.timeout(), allow_redirects=False)
        guard.check()
        if shared_guard is None and endpoint != "gemini_generate" and response.status_code in (404, 405) and not re.search(r"/v\d+(?:/|$)", base.lower()):
            response.close()
            response = session.post(_join_url(base, "v1", path), json=payload, headers=headers, stream=True,
                                    verify=False, timeout=guard.timeout(), allow_redirects=False)
            guard.check()
        original_close = response.close
        response.gateway_guard = guard
        def close():
            try:
                original_close()
            finally:
                if shared_guard is None:
                    guard.close()
                session.close()
        response.close = close
        return response
    except Exception:
        if response is not None:
            response.close()
        if shared_guard is None:
            guard.close()
        session.close()
        guard.check()
        raise


def _gateway_usage(member, tokens, elapsed, success):
    _record_proxy_usage(member["vendor"], member["key"], json.dumps({"usage": tokens}).encode(), elapsed,
                        model=member["model"], status_code=200 if success else 502, success=success)


def _public_gateway(protocol, gemini_model=None, gemini_stream=None):
    from core.gateway import client_tool_family, dispatch
    if request.method == "OPTIONS":
        return Response(status=204)
    downstream, err = _downstream_auth()
    if err:
        return err
    if request.content_length and request.content_length > 24 * 1024 * 1024:
        return jsonify(error="Request exceeds 24 MiB"), 413
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify(error="Expected a JSON object"), 400
    if protocol == "gemini_generate":
        if not isinstance(gemini_model, str) or not gemini_model.strip():
            return jsonify(error={"message": "Gemini model path is required", "type": "invalid_request_error"}), 400
        body = dict(body)
        body["model"] = gemini_model.removeprefix("models/").strip()
        body["stream"] = bool(gemini_stream)
    session_id = request.headers.get("X-AI-Switch-Session", "")
    if 'aiswitch_fusion' in body:
        from core.gateway_fusion import dispatch_fusion
        if protocol != 'openai_chat':
            return jsonify(error={'message': 'Fusion requires Chat Completions'}), 400
        headers = {name: request.headers.get(name) for name in ('OpenAI-Beta',)}
        return dispatch_fusion(downstream, body, request.environ.get('werkzeug.socket'),
            lambda m, p, guard: _gateway_send(m, p, 'openai_chat', guard.deadline,
                                               shared_guard=guard, protocol_headers=headers), _gateway_usage)

    return dispatch(
        downstream, body, protocol, session_id,
        lambda member, payload, endpoint, deadline: _gateway_send(
            member, payload, endpoint, deadline, client_socket=request.environ.get("werkzeug.socket"),
            protocol_headers={name: request.headers.get(name) for name in ("anthropic-version", "anthropic-beta", "OpenAI-Beta")}),
        _gateway_usage, client_source='public_api', client_tool=client_tool_family(request.user_agent.string),
    )


@app.route("/v1/responses", methods=["POST", "OPTIONS"])
@app.route("/api/v1/responses", methods=["POST", "OPTIONS"])
def api_public_responses():
    return _public_gateway("openai_responses")


@app.route("/v1/chat/completions", methods=["POST", "OPTIONS"])
@app.route("/api/v1/chat/completions", methods=["POST", "OPTIONS"])
def api_public_chat_completions():
    return _public_gateway("openai_chat")


@app.route("/v1/messages", methods=["POST", "OPTIONS"])
@app.route("/api/v1/messages", methods=["POST", "OPTIONS"])
def api_public_messages():
    return _public_gateway("anthropic_messages")


@app.route("/v1/models/<path:model_action>", methods=["POST", "OPTIONS"])
@app.route("/api/v1/models/<path:model_action>", methods=["POST", "OPTIONS"])
@app.route("/v1beta/models/<path:model_action>", methods=["POST", "OPTIONS"])
@app.route("/api/v1beta/models/<path:model_action>", methods=["POST", "OPTIONS"])
def api_public_gemini(model_action):
    model_action = str(model_action or "")
    if ":" not in model_action:
        return jsonify(error={"message": "Gemini method is required", "type": "invalid_request_error"}), 404
    model, action = model_action.rsplit(":", 1)
    if action not in ("generateContent", "streamGenerateContent"):
        return jsonify(error={"message": "Unsupported Gemini method", "type": "invalid_request_error"}), 404
    return _public_gateway("gemini_generate", gemini_model=model, gemini_stream=action == "streamGenerateContent")


_MEDIA_HANDLERS = {'api_public_images_generations','api_public_videos','api_public_audio_speech','api_public_audio_transcriptions','api_public_audio_translations','api_public_video_task','api_public_extension'}


@app.post('/v1/<any(embeddings,search,listen):op>')
@app.post('/api/v1/<any(embeddings,search,listen):op>')
def api_public_extension(op):
    from core.gateway_extensions import dispatch
    owner,err = _downstream_auth()
    if err:
        return err
    return dispatch(owner,op)


def _public_media_proxy(*, bucket: str, path: str, default_model: str = ""):
    """Shared handler for image/video/audio/translation OpenAI-compatible routes."""
    if request.method == "OPTIONS":
        return Response(status=204)
    d, err = _downstream_auth()
    if err:
        return err
    if bucket not in (d.get("endpoint_types") or []):
        return jsonify({
            "error": {
                "message": f"This key does not allow {bucket} endpoint",
                "type": "invalid_request_error",
            }
        }), 400
    if request.mimetype in ('multipart/form-data','application/x-www-form-urlencoded'):
        request.get_data(cache=True)  # preserve the original multipart boundary/body for direct proxying
    body_json = request.get_json(silent=True) or {}
    if not isinstance(body_json,dict):
        return jsonify(error='Expected a JSON object'),400
    value = body_json.get('model') if request.is_json else request.form.get('model') if request.mimetype in ('multipart/form-data','application/x-www-form-urlencoded') else None
    if value is not None and not isinstance(value,str):
        return jsonify(error='Invalid model'),400
    model = (value or default_model or '').strip()
    # multipart (audio file uploads) may not have JSON body
    if not model and request.form:
        model = (request.form.get("model") or default_model or "").strip()
    if not model:
        return jsonify({"error": {"message": "model is required", "type": "invalid_request_error"}}), 400
    from core.downstream import resolve_route
    from core import gateway, gateway_media
    group = next((g for g in gateway.groups() if g['downstream_id']==str(d['id']) and gateway.exposed_model(g)==model),None)
    if group:
        if not request.is_json or not group.get('enabled') or group.get('invalid_reason'):
            return jsonify(error='Media group unavailable for this request'),400
        return gateway_media.create(d,group,'videos' if path=='videos/generations' else path,body_json,
                                    request.headers.get('Idempotency-Key'),request.environ.get('werkzeug.socket'))
    hit = resolve_route(d, model, endpoint_type=bucket)
    if not hit:
        return jsonify({
            "error": {
                "message": f"No healthy upstream for model '{model}' ({bucket})",
                "type": "model_not_found",
            }
        }), 404
    from core import gateway_budget as budget
    try:
        budget.admit(budget.scopes(d), True, None)  # media has no token-priced upper bound
    except budget.Denied as exc:
        status = 422 if exc.code == 'budget_cost_unknown' else 429
        res = jsonify(error={'message': exc.code, 'type': exc.code, 'reset_at': exc.reset})
        res.headers['X-Budget-Reset'] = str(exc.reset)
        if status == 429:
            res.headers['Retry-After'] = str(max(1, exc.reset - int(datetime.now().timestamp())))
        return res, status
    raw = request.get_data()
    t0 = datetime.now()
    try:
        r, url = _proxy_upstream(
            hit["vendor"], hit["key"],
            path=path,
            body=raw,
            headers=dict(request.headers),
            stream=False,
        )
        elapsed_ms = int((datetime.now() - t0).total_seconds() * 1000)
        ok = 200 <= r.status_code < 400
        content = r.content
        profile = wire_profile(
            hit["vendor"].get("proxy_target") or hit["vendor"].get("api_url") or ""
        )
        if bucket == "image" and profile.get("media_shape") == "freeai":
            content = _adapt_freeai_media(content)
        _record_proxy_usage(
            hit["vendor"], hit["key"], content if r.headers.get("Content-Type", "").startswith("application/json") else b"{}",
            elapsed_ms, model=model, status_code=r.status_code, success=ok,
        )
        return Response(
            content,
            status=r.status_code,
            content_type=r.headers.get("Content-Type", "application/json"),
        )
    except Exception as e:
        _record_proxy_usage(
            hit["vendor"], hit["key"], json.dumps({"error": str(e)}).encode(),
            0, model=model, status_code=502, success=False,
        )
        return jsonify({"error": {"message": str(e), "type": "api_error"}}), 502


@app.route("/v1/images/generations", methods=["POST", "OPTIONS"])
@app.route("/api/v1/images/generations", methods=["POST", "OPTIONS"])
def api_public_images_generations():
    return _public_media_proxy(bucket="image", path="images/generations")


@app.route("/v1/videos", methods=["POST", "OPTIONS"])
@app.route("/api/v1/videos", methods=["POST", "OPTIONS"])
@app.route("/v1/videos/generations", methods=["POST", "OPTIONS"])
@app.route("/api/v1/videos/generations", methods=["POST", "OPTIONS"])
def api_public_videos():
    path = "videos/generations" if "generations" in (request.path or "") else "videos"
    return _public_media_proxy(bucket="video", path=path)


@app.get('/v1/videos/<job>')
@app.get('/api/v1/videos/<job>')
@app.get('/v1/videos/<job>/content')
@app.get('/api/v1/videos/<job>/content')
@app.post('/v1/videos/<job>/cancel')
@app.post('/api/v1/videos/<job>/cancel')
def api_public_video_task(job):
    from core.gateway_media import follow
    owner,err = _downstream_auth()
    if err:
        return err
    action = request.url_rule.rule.partition('<job>')[2].strip('/')
    return follow(owner,job,action,request.environ.get('werkzeug.socket'))


@app.route("/v1/audio/speech", methods=["POST", "OPTIONS"])
@app.route("/api/v1/audio/speech", methods=["POST", "OPTIONS"])
def api_public_audio_speech():
    return _public_media_proxy(bucket="audio", path="audio/speech", default_model="tts-1")


@app.route("/v1/audio/transcriptions", methods=["POST", "OPTIONS"])
@app.route("/api/v1/audio/transcriptions", methods=["POST", "OPTIONS"])
def api_public_audio_transcriptions():
    return _public_media_proxy(bucket="audio", path="audio/transcriptions", default_model="whisper-1")


@app.route("/v1/audio/translations", methods=["POST", "OPTIONS"])
@app.route("/api/v1/audio/translations", methods=["POST", "OPTIONS"])
def api_public_audio_translations():
    return _public_media_proxy(bucket="translation", path="audio/translations", default_model="whisper-1")


# ── Proxy ──────────────────────────────────────────────────

def _match_vendor_key(auth):
    """Find (vendor, key) matching the Authorization header."""
    for v in get_vendors():
        for k in v.get("keys", []):
            if k.get("api_key") and ("Bearer " + k["api_key"] == auth or k["api_key"] == auth):
                return v, k
    return None, None


def _record_proxy_usage(vendor, key, body_bytes, elapsed_ms, model="",
                        status_code=200, success=None):
    """Parse usage from response body and record stats (incl. failures)."""
    model = model or ""
    provider = vendor.get("provider", "unknown")
    if success is None:
        success = 200 <= int(status_code or 0) < 400

    usage = {}
    data = None
    error_msg = ""
    try:
        body_text = body_bytes.decode("utf-8", errors="replace") if body_bytes else ""
        data = json.loads(body_text) if body_text else None
    except (json.JSONDecodeError, UnicodeDecodeError, ValueError):
        data = None

    if isinstance(data, dict):
        usage = data.get("usage") or {}
        if not usage:
            for c in data.get("choices", []):
                msg = c.get("message", {}) or c.get("delta", {})
                if isinstance(msg, dict) and msg.get("usage"):
                    usage = msg["usage"]
                    break
        if not success:
            err = data.get("error")
            if isinstance(err, dict):
                error_msg = err.get("message") or err.get("type") or str(err)
            elif err:
                error_msg = str(err)
            else:
                error_msg = data.get("message", "") or f"HTTP {status_code}"

    # Support OpenAI + Anthropic usage field names
    prompt_tokens = 0
    completion_tokens = 0
    total_tokens = 0
    if usage:
        prompt_tokens = usage.get("prompt_tokens") or usage.get("input_tokens") or 0
        completion_tokens = usage.get("completion_tokens") or usage.get("output_tokens") or 0
        total_tokens = usage.get("total_tokens") or 0
        if not total_tokens:
            total_tokens = (prompt_tokens or 0) + (completion_tokens or 0)

    reported_cost = None
    raw_cost = usage.get("cost") if isinstance(usage, dict) else None
    if isinstance(raw_cost, dict):
        raw_cost = raw_cost.get("total")
    try:
        parsed_cost = float(raw_cost)
        if parsed_cost > 0 and math.isfinite(parsed_cost):
            reported_cost = parsed_cost
    except (TypeError, ValueError):
        pass

    resolved_model = model or (usage.get("model", "") if usage else "") or (
        data.get("model", "") if isinstance(data, dict) else ""
    )
    if resolved_model and "/" in str(resolved_model):
        # normalize "provider/model" for stats grouping when possible
        try:
            from core.data import _normalize_model_name
            resolved_model = _normalize_model_name(str(resolved_model)) or resolved_model
        except Exception:
            pass

    record = {
        "timestamp": datetime.now().isoformat(),
        "vendor_id": vendor["id"],
        "vendor_name": vendor.get("name", ""),
        "key_id": key.get("id", ""),
        "key_name": key.get("name", ""),
        "provider": provider,
        "model": resolved_model,
        "total_tokens": total_tokens or 0,
        "prompt_tokens": prompt_tokens or 0,
        "completion_tokens": completion_tokens or 0,
        "cost": reported_cost if reported_cost is not None else 0.0,
        "elapsed_ms": elapsed_ms,
        "success": bool(success),
        "status_code": int(status_code or 0),
        "error": error_msg if not success else "",
        "source": "proxy",
    }
    if reported_cost is not None:
        record["_cost_reported"] = True
    else:
        try:
            from core.pricing import resolve_record_cost
            record["cost"] = resolve_record_cost(record)
            record["_cost_estimated"] = bool(total_tokens > 0)
        except Exception:
            pass

    try:
        from core.data import add_usage_record
        add_usage_record(record)
    except Exception:
        pass


def _parse_sse_last_chunk(body_bytes):
    """Extract usage from last SSE data chunk of a streaming response."""
    body_text = body_bytes.decode("utf-8", errors="replace")
    for line in reversed(body_text.split("\n")):
        line = line.strip()
        if line.startswith("data: "):
            payload = line[6:].strip()
            if payload == "[DONE]":
                continue
            try:
                return json.loads(payload)
            except json.JSONDecodeError:
                continue
    return None


@app.route("/api/proxy/<path:subpath>", methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS"])
def api_proxy(subpath):
    from core import model_guard
    auth = request.headers.get("Authorization", "")
    matched_vendor, matched_key = _match_vendor_key(auth)
    target_vendor = matched_vendor

    # Forward to the vendor's actual API URL, not the proxy_target
    target_url = matched_vendor.get("api_url", "").rstrip("/") if matched_vendor else ""
    if not target_url:
        # Fallback: find any vendor with proxy_target
        for v in get_vendors():
            pt = v.get("proxy_target", "")
            if pt:
                target_url = v.get("api_url", "").rstrip("/")
                target_vendor = v
                break

    if not target_url:
        return jsonify({"error": "no matching vendor or api_url"}), 502

    # Avoid duplicating version prefix: api_url may end with /v1 and subpath may start with v1/
    url = target_url.rstrip("/")
    sp = subpath.lstrip("/")
    last_seg = url.split("/")[-1] if "/" in url else ""
    if last_seg and sp.startswith(last_seg + "/"):
        sp = sp[len(last_seg) + 1:]
    url += "/" + sp
    headers = {k: v for k, v in request.headers if k.lower() not in ("host", "content-length")}
    req_body = request.get_data()
    body_json = request.get_json(silent=True) or {}
    if not isinstance(body_json, dict) or not isinstance(body_json.get('model', ''), str):
        return jsonify(error='invalid_model'), 400
    is_stream = request.headers.get('accept', '') == 'text/event-stream' or body_json.get('stream') is True
    model = body_json.get('model', '').strip()
    if '/models/' in '/' + sp and sp.lower().endswith((':generatecontent', ':streamgeneratecontent')):
        model = ('/' + sp).split('/models/', 1)[1].split(':', 1)[0]
    if request.method == 'POST' and sp.rstrip('/').endswith(('chat/completions', 'messages', 'responses')) and not model:
        return jsonify(error='invalid_model'), 400
    inspector = model_guard.Inspector(target_vendor['id'], (matched_key or {}).get('id', ''), model, 'proxy') if model else None
    if inspector and model_guard.blocked(target_vendor['id'], model):
        return jsonify(error='model_quarantined'), 403

    t0 = datetime.now()
    try:
        r = py_requests.request(
            method=request.method,
            url=url,
            headers=headers,
            data=req_body,
            stream=is_stream,
            verify=False,
            timeout=120,
        )
        elapsed_ms = int((datetime.now() - t0).total_seconds() * 1000)

        ok = 200 <= r.status_code < 400
        resp_headers = {k: v for k, v in r.headers.items() if k.lower() not in ('content-length', 'content-encoding', 'transfer-encoding')}
        response_type = r.headers.get('Content-Type', '').lower()
        if 'text/event-stream' in response_type or (ok and is_stream and 'json' not in response_type):
            chunks = []
            def _recorded_stream():
                nonlocal ok
                source = r.iter_content(chunk_size=8192)
                try:
                    for chunk in (inspector.events(source) if inspector and ok else source):
                        if matched_key:
                            chunks.append(chunk)
                        yield chunk
                except model_guard.Blocked as exc:
                    ok = False
                    yield b'event: error\ndata: ' + json.dumps({'error': {'type': exc.code}}).encode() + b'\n\n'
                finally:
                    r.close()
            resp = Response(_recorded_stream(), status=r.status_code, headers=resp_headers)

            @resp.call_on_close
            def _on_stream_done():
                if not matched_key:
                    return
                full_body = b"".join(chunks)
                last_chunk = _parse_sse_last_chunk(full_body)
                if last_chunk:
                    usage = last_chunk.get("usage") or last_chunk
                    _record_proxy_usage(
                        matched_vendor, matched_key, json.dumps(usage).encode(),
                        elapsed_ms, model=model, status_code=r.status_code, success=ok,
                    )
                else:
                    _record_proxy_usage(
                        matched_vendor, matched_key, full_body or b"{}",
                        elapsed_ms, model=model, status_code=r.status_code, success=ok,
                    )
            return resp

        if inspector and ok and (r.content.lstrip().startswith((b'{', b'[')) or 'json' in response_type):
            try:
                obj = json.loads(r.content)
                for item in obj if isinstance(obj, list) else [obj]:
                    inspector.inspect(item)
                inspector.finish()
            except model_guard.Blocked as exc:
                return jsonify(error=exc.code), 403
        resp = Response(r.content, status=r.status_code, headers=resp_headers)
        if not matched_key:
            return resp
        _record_proxy_usage(
            matched_vendor, matched_key, r.content, elapsed_ms,
            model=model, status_code=r.status_code, success=ok,
        )
        return resp
    except Exception:
        if matched_vendor and matched_key:
            _record_proxy_usage(
                matched_vendor, matched_key, b'{"error":"proxy_error"}',
                0, model=model, status_code=502, success=False,
            )
        return jsonify(error='proxy_error'), 502


# ── Settings ───────────────────────────────────────────────

@app.route("/api/settings", methods=["GET"])
def api_get_settings():
    s = dict(get_settings() or {})
    # never return raw access token; only whether set
    token = str(s.pop("access_token", "") or "")
    s["access_token_set"] = bool(token.strip())
    s["access_token"] = ""  # client must not echo secrets
    s.pop("secrets_kdf", None)  # never expose salt/verifier details beyond status
    try:
        from core.data import secrets_status
        st = secrets_status()
        s["encrypt_keys_at_rest"] = bool(st.get("encrypt_keys_at_rest"))
        s["secrets_unlocked"] = bool(st.get("unlocked"))
        s["secrets_locked"] = bool(st.get("locked"))
    except Exception:
        s.setdefault("encrypt_keys_at_rest", False)
        s["secrets_unlocked"] = True
        s["secrets_locked"] = False
    return jsonify(s)


@app.route("/api/secrets/status", methods=["GET"])
def api_secrets_status():
    from core.data import secrets_status
    return jsonify(secrets_status())


@app.route("/api/secrets/unlock", methods=["POST"])
def api_secrets_unlock():
    from core.data import unlock_secrets
    body = request.get_json(silent=True) or {}
    try:
        st = unlock_secrets(str(body.get("password") or ""))
        log_event("secrets.unlock", ok=True)
        return jsonify({"success": True, **st})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 400


@app.route("/api/secrets/lock", methods=["POST"])
def api_secrets_lock():
    from core.data import lock_secrets
    st = lock_secrets()
    log_event("secrets.lock")
    return jsonify({"success": True, **st})


@app.route("/api/secrets/enable", methods=["POST"])
def api_secrets_enable():
    from core.data import enable_secrets_encryption
    body = request.get_json(silent=True) or {}
    try:
        st = enable_secrets_encryption(str(body.get("password") or ""))
        log_event("secrets.enable")
        return jsonify({"success": True, **st})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 400


@app.route("/api/secrets/disable", methods=["POST"])
def api_secrets_disable():
    from core.data import disable_secrets_encryption
    body = request.get_json(silent=True) or {}
    try:
        st = disable_secrets_encryption(str(body.get("password") or ""))
        log_event("secrets.disable")
        return jsonify({"success": True, **st})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 400


@app.route("/api/settings", methods=["POST"])
def api_update_settings():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "settings must be an object"}), 400
    if "pricing" in data:
        from core.pricing import clear_pricing_cache, normalize_user_pricing
        try:
            data["pricing"] = normalize_user_pricing(data["pricing"])
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
    # Legacy clients send notification names as a comma-separated string.
    if isinstance(data.get('notify_events'), str):
        data['notify_events'] = [name.strip() for name in data['notify_events'].split(',') if name.strip()]
    from core.data import validate_settings
    try:
        validate_settings(data)
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    # normalize types
    if "health_check_enabled" in data:
        data["health_check_enabled"] = bool(data["health_check_enabled"])
    if "health_auto_disable" in data:
        data["health_auto_disable"] = bool(data["health_auto_disable"])
    if "check_interval_seconds" in data:
        try:
            data["check_interval_seconds"] = max(60, int(data["check_interval_seconds"]))
        except Exception:
            data["check_interval_seconds"] = 300
    if "health_network_retries" in data:
        try:
            data["health_network_retries"] = max(1, min(10, int(data["health_network_retries"])))
        except Exception:
            data["health_network_retries"] = 3
    for sk, default, lo, hi in (
        ("health_fail_streak", 3, 1, 50),
        ("health_ok_streak", 3, 1, 50),
        ("health_fail_interval_seconds", 7200, 60, 86400 * 7),
        ("health_ok_interval_seconds", 3600, 60, 86400 * 7),
        ("health_archive_streak_days", 10, 0, 365),
    ):
        if sk in data:
            try:
                data[sk] = max(lo, min(hi, int(data[sk])))
            except Exception:
                data[sk] = default
    if "access_token" in data:
        # empty string clears token
        data["access_token"] = str(data.get("access_token") or "").strip()
    if "onboarding_done" in data:
        data["onboarding_done"] = bool(data["onboarding_done"])
    if "read_only" in data:
        data["read_only"] = bool(data["read_only"])
    if "health_auto_failover" in data:
        data["health_auto_failover"] = bool(data["health_auto_failover"])
    for bk in ("budget_daily_cost", "budget_monthly_cost"):
        if bk in data:
            try: data[bk] = max(0.0, float(data[bk]))
            except Exception: data[bk] = 0.0
    for bk in ("budget_daily_tokens", "budget_monthly_tokens"):
        if bk in data:
            try: data[bk] = max(0, int(float(data[bk])))
            except Exception: data[bk] = 0
    # ── Outbound notifications ──
    if "notify_enabled" in data:
        data["notify_enabled"] = bool(data["notify_enabled"])
    for nk in ("notify_channel_feishu", "notify_channel_slack", "notify_channel_webhook"):
        if nk in data:
            data[nk] = str(data.get(nk) or "").strip()
    if "notify_quiet_hours" in data:
        from core.notify import parse_quiet_hours
        raw = str(data.get("notify_quiet_hours") or "").strip()
        # Keep only a well-formed window; anything else means "off".
        data["notify_quiet_hours"] = raw if (not raw or parse_quiet_hours(raw)) else ""
    if "notify_min_interval_minutes" in data:
        try:
            data["notify_min_interval_minutes"] = max(0, min(10080, int(float(data["notify_min_interval_minutes"]))))
        except Exception:
            data["notify_min_interval_minutes"] = 60
    if "notify_events" in data:
        from core.notify import EVENT_CATALOG
        raw = data.get("notify_events")
        data["notify_events"] = [str(e) for e in raw if str(e) in EVENT_CATALOG]
    s = update_settings(**data)
    if "pricing" in data:
        clear_pricing_cache()
    # Sync eligibility follows health_check_enabled; drop the short-lived cache
    # so the new value applies to the very next push instead of up to 5s later.
    try:
        from core.endpoints import reset_health_monitoring_cache
        reset_health_monitoring_cache()
    except Exception:
        pass
    log_event("settings.update", keys=list(data.keys()))
    out = dict(s)
    tok = str(out.pop("access_token", "") or "")
    out["access_token_set"] = bool(tok)
    out["access_token"] = ""
    return jsonify(out)


@app.route("/api/pricing", methods=["GET"])
def api_get_pricing():
    from core.pricing import get_builtin_pricing, get_user_pricing, get_pricing_sources
    builtin, user = get_builtin_pricing(), get_user_pricing()
    return jsonify({
        "builtin": builtin,
        "user": user,
        "merged": {**builtin, **user},
        "sources": get_pricing_sources(),
        "unit": "USD per 1M tokens",
        "fields": ["input", "output"],
    })


@app.route("/api/pricing", methods=["POST"])
def api_set_pricing():
    """Replace user pricing overrides.

    Body: { "pricing": { "model": {"input": 1.0, "output": 2.0}, ... } }
    Empty pricing clears overrides.
    """
    from core.pricing import clear_pricing_cache, get_pricing_table, normalize_user_pricing
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "pricing must be an object"}), 400
    try:
        cleaned = normalize_user_pricing(data.get("pricing", data))
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    update_settings(pricing=cleaned)
    clear_pricing_cache()
    log_event("pricing.update", models=len(cleaned))
    return jsonify({
        "success": True,
        "user": cleaned,
        "merged": get_pricing_table(),
    })





@app.route("/api/lang", methods=["POST"])
def api_set_lang():
    data = request.get_json() or {}
    from core.i18n import canonical_lang
    lang = canonical_lang(data.get("lang", "en"))
    if lang not in SUPPORTED_LANGS:
        lang = "en"
    # Return fresh locale pack so client can hot-update without full reload
    from core.i18n import get_translations, clear_translation_cache
    clear_translation_cache()
    pack = get_translations(lang)
    en = get_translations("en")
    data = {"lang": lang, "strings": {**en, **pack}}
    if request.args.get('view') != 'single':
        data['locales'] = {l: get_translations(l) for l in SUPPORTED_LANGS}
    resp = jsonify(data)
    resp.set_cookie("lang", lang, max_age=86400 * 365)
    return resp


# ── Usage Statistics ──────────────────────────────────────




@app.route("/api/dashboard/overview", methods=["GET"])
def api_dashboard_overview():
    """Today/month usage + budget status for dashboard."""
    from datetime import datetime, timezone, timedelta
    from core.data import get_usage_records, get_settings
    from core import budget as _budget

    now = datetime.now(timezone.utc)
    today = now.strftime("%Y-%m-%d")
    month_start = now.strftime("%Y-%m-01")
    tomorrow = (now + timedelta(days=1)).strftime("%Y-%m-%d")
    # next month rough upper bound
    if now.month == 12:
        next_month = f"{now.year + 1}-01-01"
    else:
        next_month = f"{now.year}-{now.month + 1:02d}-01"

    def _agg(from_ts: str, to_ts: str) -> dict:
        recs = get_usage_records(from_ts=from_ts, to_ts=to_ts, auto_import=False)
        cost = sum(float(r.get("cost") or 0) for r in recs)
        tokens = sum(int(r.get("total_tokens") or 0) for r in recs)
        ok = sum(1 for r in recs if r.get("success", True))
        return {
            "count": len(recs),
            "success_count": ok,
            "fail_count": len(recs) - ok,
            "total_tokens": tokens,
            "total_cost": round(cost, 6),
            "cost_estimated": any(r.get("_cost_estimated") for r in recs),
        }

    today_s = _agg(today + "T00:00:00", today + "T23:59:59")
    month_s = _agg(month_start + "T00:00:00", tomorrow + "T23:59:59")

    s = get_settings() or {}

    budgets = _budget.limits(s)
    alerts = _budget.evaluate_alerts(today_s, month_s, budgets)
    # Share the same evaluation with the notification engine; the per-day dedup
    # key keeps this from repeating while the dashboard is open.
    try:
        _budget.notify_alerts(alerts, now=now)
    except Exception:
        log.debug("budget notify skipped", exc_info=True)

    # Enforce budget action once when any critical alert is present
    enforcement = {"applied": False, "action": budgets["action"], "disabled_keys": 0, "read_only": False}
    crit = [a for a in alerts if a.get("level") == "crit"]
    action = budgets["action"]
    if crit and action in ("read_only", "disable_keys"):
        last_enforced = str(s.get("budget_enforced_at") or "")
        day_key = now.strftime("%Y-%m-%d")
        # re-apply at most once per UTC day unless action changed
        already = last_enforced.startswith(day_key) and str(s.get("budget_action") or "") == action
        if not already:
            from core.data import update_settings, get_vendors, update_key
            if action == "read_only":
                update_settings(read_only=True, budget_enforced_at=now.isoformat())
                enforcement = {"applied": True, "action": "read_only", "disabled_keys": 0, "read_only": True}
                log_event("budget.enforce", action="read_only", alerts=len(crit))
            elif action == "disable_keys":
                n = 0
                for v in get_vendors():
                    for k in v.get("keys") or []:
                        if k.get("enabled") is False:
                            continue
                        if update_key(str(v["id"]), str(k["id"]), enabled=False):
                            n += 1
                # Rebuild after all keys are disabled so single-slot adapters
                # choose from the final state, not an intermediate one.
                reconcile_all()
                update_settings(budget_enforced_at=now.isoformat())
                enforcement = {"applied": True, "action": "disable_keys", "disabled_keys": n, "read_only": False}
                log_event("budget.enforce", action="disable_keys", disabled_keys=n, alerts=len(crit))

    # last health-check summary from cache
    from core.health_checker import get_all_health_status
    from core.data import get_vendors
    health = get_all_health_status() or {}
    last_at = ""
    h_ok = h_fail = h_unknown = 0
    for v in get_vendors():
        for k in v.get("keys") or []:
            if k.get("enabled") is False:
                continue
            h = health.get(f"{v.get('id')}:{k.get('id')}") or {}
            if h.get("healthy") is True:
                h_ok += 1
            elif h.get("healthy") is False:
                h_fail += 1
            else:
                h_unknown += 1
            ca = str(h.get("checked_at") or "")
            if ca and ca > last_at:
                last_at = ca

    return jsonify({
        "today": today_s,
        "month": month_s,
        "budgets": budgets,
        "alerts": alerts,
        "enforcement": enforcement,
        "as_of": now.isoformat(),
        "last_health": {
            "checked_at": last_at,
            "ok": h_ok,
            "fail": h_fail,
            "unknown": h_unknown,
        },
    })


@app.route("/api/stats/import", methods=["POST"])
def api_import_stats():
    """Force re-import usage from known local engines (OpenClaw, OpenCode, Codex CLI)."""
    from core.usage_import import import_all_usage
    result = import_all_usage()
    log_event(
        "stats.import",
        added=result.get("added"),
        openclaw=int((result.get("openclaw") or {}).get("added") or 0),
        opencode=int((result.get("opencode") or {}).get("added") or 0),
        codex_cli=int((result.get("codex_cli") or {}).get("added") or 0),
    )
    return jsonify(result)


def _stats_chart_payload(records: list) -> dict:
    """Build lightweight chart series from usage records."""
    from collections import defaultdict
    from core.data import _normalize_model_name

    daily = defaultdict(lambda: {"count": 0, "success": 0, "fail": 0, "tokens": 0})
    by_model = defaultdict(lambda: {"count": 0, "tokens": 0})
    by_vendor = defaultdict(lambda: {"count": 0, "tokens": 0, "name": ""})
    by_source = defaultdict(lambda: {"count": 0, "tokens": 0})

    for r in records:
        ts = str(r.get("timestamp") or "")
        day = ts[:10] if len(ts) >= 10 else "unknown"
        ok = r.get("success", True)
        tokens = r.get("total_tokens", 0) or 0
        daily[day]["count"] += 1
        daily[day]["tokens"] += tokens
        if ok:
            daily[day]["success"] += 1
        else:
            daily[day]["fail"] += 1

        mid = _normalize_model_name(str(r.get("model") or "")) or (r.get("model") or "unknown")
        by_model[mid]["count"] += 1
        by_model[mid]["tokens"] += tokens

        vid = str(r.get("vendor_id") or r.get("vendor_name") or "unknown")
        by_vendor[vid]["count"] += 1
        by_vendor[vid]["tokens"] += tokens
        by_vendor[vid]["name"] = r.get("vendor_name") or vid

        src = str(r.get("source") or "unknown")
        by_source[src]["count"] += 1
        by_source[src]["tokens"] += tokens

    days = sorted(daily.keys())
    models = sorted(by_model.items(), key=lambda x: x[1]["count"], reverse=True)[:12]
    vendors = sorted(by_vendor.items(), key=lambda x: x[1]["count"], reverse=True)[:12]
    sources = sorted(by_source.items(), key=lambda x: x[1]["count"], reverse=True)

    src_labels = {"openclaw": "OpenClaw", "opencode": "OpenCode", "proxy": "Proxy (Manager)", "claude_code": "Claude Code", "codex_cli": "Codex CLI", "unknown": "Unknown"}
    return {
        "daily": {
            "labels": days,
            "count": [daily[d]["count"] for d in days],
            "success": [daily[d]["success"] for d in days],
            "fail": [daily[d]["fail"] for d in days],
            "tokens": [daily[d]["tokens"] for d in days],
        },
        "models": {
            "labels": [m for m, _ in models],
            "count": [v["count"] for _, v in models],
            "tokens": [v["tokens"] for _, v in models],
        },
        "vendors": {
            "labels": [v["name"] or k for k, v in vendors],
            "ids": [k for k, _ in vendors],
            "count": [v["count"] for _, v in vendors],
            "tokens": [v["tokens"] for _, v in vendors],
        },
        "sources": {
            "labels": [src_labels.get(k, k) for k, _ in sources],
            "ids": [k for k, _ in sources],
            "count": [v["count"] for _, v in sources],
            "tokens": [v["tokens"] for _, v in sources],
        },
    }


def _stats_filter_meta(from_ts: str = "", to_ts: str = "") -> dict:
    """Distinct filter options from all usage in range (unfiltered by vendor/model/source)."""
    from core.data import get_usage_records, _normalize_model_name
    records = get_usage_records(from_ts=from_ts, to_ts=to_ts, auto_import=False)
    vendors = {}
    models = set()
    sources = set()
    providers = set()
    for r in records:
        vid = str(r.get("vendor_id") or "")
        vname = r.get("vendor_name") or vid
        if vid or vname:
            vendors[vid or vname] = vname or vid
        mid = _normalize_model_name(str(r.get("model") or "")) or (r.get("model") or "")
        if mid:
            models.add(mid)
        if r.get("source"):
            sources.add(str(r.get("source")))
        if r.get("provider"):
            providers.add(str(r.get("provider")))
    src_labels = {
        "openclaw": "OpenClaw",
        "opencode": "OpenCode",
        "proxy": "Proxy (Manager)",
        "claude_code": "Claude Code",
        "codex_cli": "Codex CLI",
        "unknown": "Unknown",
    }
    # Always expose known engines so filters are complete even with sparse data
    known_sources = ["openclaw", "opencode", "proxy"]
    for s in known_sources:
        sources.add(s)
    ordered = []
    seen = set()
    for s in known_sources + sorted(sources):
        if s in seen:
            continue
        seen.add(s)
        ordered.append(s)
    return {
        "vendors": [{"id": k, "name": v} for k, v in sorted(vendors.items(), key=lambda x: (x[1] or "").lower())],
        "models": sorted(models, key=str.lower),
        "providers": sorted(providers, key=str.lower),
        "sources": [{"id": s, "name": src_labels.get(s, s)} for s in ordered],
    }


def _stats_filter_meta_from_records(records: list, from_ts: str = "", to_ts: str = "") -> dict:
    """Build filter options. Prefer in-range filtered records; fill missing dimensions from range if needed."""
    from core.data import get_usage_records, _normalize_model_name
    vendors = {}
    models = set()
    sources = set()
    providers = set()
    for r in records or []:
        vid = str(r.get("vendor_id") or "")
        vname = r.get("vendor_name") or vid
        if vid or vname:
            vendors[vid or vname] = vname or vid
        mid = _normalize_model_name(str(r.get("model") or "")) or (r.get("model") or "")
        if mid:
            models.add(mid)
        if r.get("source"):
            sources.add(str(r.get("source")))
        if r.get("provider"):
            providers.add(str(r.get("provider")))
    # When filters narrow the view, still expose engines present in the date range
    if from_ts or to_ts:
        try:
            all_in_range = get_usage_records(
                from_ts=from_ts, to_ts=to_ts, auto_import=False, estimate_cost=False,
            )
            for r in all_in_range:
                if r.get("source"):
                    sources.add(str(r.get("source")))
                vid = str(r.get("vendor_id") or "")
                vname = r.get("vendor_name") or vid
                if vid or vname:
                    vendors.setdefault(vid or vname, vname or vid)
                mid = _normalize_model_name(str(r.get("model") or "")) or (r.get("model") or "")
                if mid:
                    models.add(mid)
                if r.get("provider"):
                    providers.add(str(r.get("provider")))
        except Exception:
            pass
    src_labels = {
        "openclaw": "OpenClaw",
        "opencode": "OpenCode",
        "proxy": "Proxy (Manager)",
        "claude_code": "Claude Code",
        "codex_cli": "Codex CLI",
        "unknown": "Unknown",
    }
    known_sources = ["openclaw", "opencode", "proxy"]
    for s in known_sources:
        sources.add(s)
    ordered = []
    seen = set()
    for s in known_sources + sorted(sources):
        if s in seen:
            continue
        seen.add(s)
        ordered.append(s)
    return {
        "vendors": [{"id": k, "name": v} for k, v in sorted(vendors.items(), key=lambda x: (x[1] or "").lower())],
        "models": sorted(models, key=str.lower),
        "providers": sorted(providers, key=str.lower),
        "sources": [{"id": s, "name": src_labels.get(s, s)} for s in ordered],
    }


@app.route("/api/stats", methods=["GET"])
def api_get_stats():
    from core.data import get_usage_records, get_usage_summary
    from_ts = request.args.get("from", "")
    to_ts = request.args.get("to", "")
    vendor_id = request.args.get("vendor_id", "")
    key_id = request.args.get("key_id", "")
    provider = request.args.get("provider", "")
    model = request.args.get("model", "")
    source = request.args.get("source", "")  # openclaw|proxy|...
    group_by = request.args.get("group_by", "vendor")  # vendor|key|provider|model|source|request
    include_records = request.args.get("include_records", "0") == "1"
    include_charts = request.args.get("include_charts", "1") != "0"
    include_meta = request.args.get("include_meta", "1") != "0"
    limit = min(int(request.args.get("limit", "100") or 100), 1000)
    # offset applied when returning records

    # Single pass: load + estimate once (summary/meta reuse this list)
    records = get_usage_records(
        from_ts=from_ts, to_ts=to_ts,
        vendor_id=vendor_id, key_id=key_id, provider=provider, model=model,
        source=source, auto_import=True,
    )
    summary = []
    if group_by != "request":
        summary = get_usage_summary(
            from_ts=from_ts, to_ts=to_ts, group_by=group_by,
            vendor_id=vendor_id, key_id=key_id, provider=provider, model=model,
            source=source, records=records,
        )

    success_count = sum(1 for r in records if r.get("success", True))
    fail_count = len(records) - success_count
    total_tokens = sum(r.get("total_tokens", 0) or 0 for r in records)
    total_cost = sum(r.get("cost", 0) or 0 for r in records)
    estimated_n = sum(1 for r in records if r.get("_cost_estimated"))
    reported_n = sum(1 for r in records if r.get("_cost_reported"))
    codex_records = [r for r in records if r.get("source") == "codex_cli"]
    unpriced_cache_tokens = sum(
        (r.get("cached_input_tokens") or 0) + (r.get("cache_write_input_tokens") or 0)
        for r in codex_records
    )
    estimated_cost_subtotal = round(sum(float(r.get("cost") or 0) for r in codex_records), 6)
    unknown_source_n = sum(
        1 for r in records
        if not r.get("_cost_reported") and not r.get("_cost_estimated") and (r.get("cost") or 0) > 0
    )

    out = {
        "summary": summary,
        "total": {
            "count": len(records),
            "success_count": success_count,
            "fail_count": fail_count,
            "success_rate": round(success_count / len(records) * 100, 1) if records else 0,
            "total_tokens": total_tokens,
            "total_cost": round(total_cost, 6),
            "cost_estimated": estimated_n > 0,
            "cost_estimated_count": estimated_n,
            "cost_reported_count": reported_n,
            "cost_source_unknown_count": unknown_source_n,
            "cost_has_unpriced_cache": unpriced_cache_tokens > 0,
            "unpriced_cache_tokens": unpriced_cache_tokens,
            "estimated_cost_subtotal": round(sum(float(r.get("cost") or 0) for r in codex_records), 6),
            "cost_estimated_count": estimated_n,
            "cost_reported_count": reported_n,
        },
        "filters": {
            "from": from_ts,
            "to": to_ts,
            "vendor_id": vendor_id,
            "key_id": key_id,
            "provider": provider,
            "model": model,
            "source": source,
            "group_by": group_by,
        },
    }
    if include_charts:
        out["charts"] = _stats_chart_payload(records)
    if include_meta:
        # Prefer fast path from already-loaded records; only rescan range without cost
        if not vendor_id and not key_id and not provider and not model and not source:
            out["meta"] = _stats_filter_meta_from_records(records, from_ts="", to_ts="")
        else:
            out["meta"] = _stats_filter_meta_from_records(records, from_ts, to_ts)
    if include_records or group_by == "request":
        q = (request.args.get("q") or request.args.get("search") or "").strip().lower()
        filtered = records
        if q:
            def _match(r: dict) -> bool:
                hay = " ".join([
                    str(r.get("vendor_name") or ""),
                    str(r.get("key_name") or ""),
                    str(r.get("model") or ""),
                    str(r.get("provider") or ""),
                    str(r.get("source") or ""),
                    str(r.get("error") or ""),
                ]).lower()
                return q in hay
            filtered = [r for r in records if _match(r)]
        offset = max(int(request.args.get("offset", "0") or 0), 0)
        page = filtered[offset:offset + limit]
        out["records"] = page
        out["pagination"] = {
            "offset": offset,
            "limit": limit,
            "total": len(filtered),
            "total_unfiltered": len(records),
            "has_more": offset + limit < len(filtered),
            "q": q,
        }
    return jsonify(out)


@app.route("/api/stats/export", methods=["GET"])
def api_export_stats():
    """Export filtered usage as CSV or JSON."""
    import csv
    import io
    from core.data import get_usage_records

    from_ts = request.args.get("from", "")
    to_ts = request.args.get("to", "")
    vendor_id = request.args.get("vendor_id", "")
    key_id = request.args.get("key_id", "")
    provider = request.args.get("provider", "")
    model = request.args.get("model", "")
    source = request.args.get("source", "")
    fmt = (request.args.get("format") or "csv").lower()

    records = get_usage_records(
        from_ts=from_ts, to_ts=to_ts,
        vendor_id=vendor_id, key_id=key_id, provider=provider, model=model,
        source=source, auto_import=True,
    )
    fields = [
        "timestamp", "vendor_id", "vendor_name", "key_id", "key_name",
        "provider", "model", "source", "success", "status_code",
        "total_tokens", "prompt_tokens", "completion_tokens", "cost",
        "elapsed_ms", "error",
    ]
    if fmt == "json":
        body = json.dumps({"count": len(records), "records": records}, ensure_ascii=False, indent=2)
        resp = make_response(body)
        resp.headers["Content-Type"] = "application/json; charset=utf-8"
        resp.headers["Content-Disposition"] = "attachment; filename=usage-export.json"
        return resp

    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=fields, extrasaction="ignore")
    writer.writeheader()
    for r in records:
        row = {f: r.get(f, "") for f in fields}
        row["success"] = "1" if r.get("success", True) else "0"
        writer.writerow(row)
    resp = make_response(buf.getvalue())
    resp.headers["Content-Type"] = "text/csv; charset=utf-8"
    resp.headers["Content-Disposition"] = "attachment; filename=usage-export.csv"
    return resp


@app.route("/api/stats/record", methods=["POST"])
def api_add_stat_record():
    from core.data import add_usage_record
    body = request.get_json() or {}
    required = ("timestamp", "vendor_id", "key_id", "provider", "total_tokens")
    for f in required:
        if f not in body:
            return jsonify({"error": f"missing field: {f}"}), 400
    record = add_usage_record(body)
    return jsonify({"success": True, "record": record})


@app.route("/api/vendors/simple", methods=["GET"])
def api_list_vendors_simple():
    vendors = get_vendors()
    return jsonify([{"id": v["id"], "name": v["name"], "provider": v["provider"],
                     "vtype": v.get("vtype") or ""}
                    for v in vendors])


# ── Startup ────────────────────────────────────────────────

if __name__ == "__main__":
    import webbrowser

    default_port = int(os.environ.get("AI_SWITCH_PORT", "8787"))
    # Honour AI_SWITCH_HOST so container/non-loopback binds can work; the
    # default stays loopback-only.
    host = os.environ.get("AI_SWITCH_HOST", "127.0.0.1")
    port = default_port
    last_err = None

    from core.access import format_access_notice, resolve_access_token

    _access = resolve_access_token(host)

    from core.data import start_wal_maintenance
    start_wal_maintenance()
    for _ in range(20):
        try:
            url = f"http://127.0.0.1:{port}"
            print(f" AI Switch running at {url}")
            _notice = format_access_notice(host, port, _access)
            if _notice:
                print(_notice)
            threading.Timer(1.5, lambda: webbrowser.open(url)).start()
            # Run the initial backend reconcile in the background so the HTTP
            # listener is available immediately. Before this change the server
            # blocked ~1-2 minutes here (syncing 100+ backend providers), which
            # made every page look "stuck loading".
            def _startup_reconcile():
                try:
                    reconcile_all()
                    log.info("Startup reconcile finished")
                except Exception:
                    log.exception("Startup reconcile failed")
            threading.Thread(target=_startup_reconcile, name="startup-reconcile", daemon=True).start()
            app.run(host=host, port=port, debug=False, threaded=True, use_reloader=False)
            break
        except OSError as e:
            last_err = e
            log.warning("Port %d in use, trying %d...", port, port + 1)
            port += 1
        except Exception as e:
            last_err = e
            break

    if last_err:
        log.error("Failed to start: %s", last_err)
        print(f"\n Failed to start server: {last_err}")
        print(f" Try: AI_SWITCH_PORT=<port> python3 app.py")
        sys.exit(1)
