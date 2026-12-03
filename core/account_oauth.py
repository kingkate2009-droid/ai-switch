"""Browser OAuth (PKCE + loopback) login for OAuth accounts.

Providers: ``codex`` (ChatGPT), ``claude`` (Anthropic), ``gemini`` (Google).
``grok`` has no public OAuth client and is import-only.

Flow:
  1. ``start_login(provider)`` -> {state, authorization_url, redirect_uri}
     and starts a tiny loopback HTTP server on the provider's callback port.
  2. The browser redirects to ``redirect_uri`` with ``?code=&state=``.
  3. The loopback server exchanges the code, stores the account and marks the
     session success. The frontend polls ``get_login_status(state)``.
"""
from __future__ import annotations

import base64
import hashlib
import html
import json
import logging
import os
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Optional
from urllib.parse import urlencode, urlparse, parse_qs

import requests

log = logging.getLogger(__name__)

PROVIDERS = {
    "codex": {
        "label": "Codex / ChatGPT",
        "auth_url": "https://auth.openai.com/oauth/authorize",
        "token_url": "https://auth.openai.com/oauth/token",
        "client_id": "app_EMoamEEZ73f0CkXaXp7hrann",
        "client_secret": "",
        "scopes": "openid email profile offline_access",
        "port": 1455,
        "path": "/auth/callback",
        "extra_auth_params": {
            "prompt": "login",
            "id_token_add_organizations": "true",
            "codex_cli_simplified_flow": "true",
        },
        "token_style": "form",
    },
    "claude": {
        "label": "Claude",
        "auth_url": "https://claude.ai/oauth/authorize",
        "token_url": "https://api.anthropic.com/v1/oauth/token",
        "client_id": "9d1c250a-e61b-44d9-88ed-5944d1962f5e",
        "client_secret": "",
        "scopes": "org:create_api_key user:profile user:inference",
        "port": 54545,
        "path": "/callback",
        "extra_auth_params": {"code": "true"},
        "token_style": "json",
    },
    "gemini": {
        "label": "Gemini",
        "auth_url": "https://accounts.google.com/o/oauth2/v2/auth",
        "token_url": "https://oauth2.googleapis.com/token",
        "client_id": "681255809395-oo8ft2oprdrnp9e3aqf6av3hmdib135j.apps.googleusercontent.com",
        # Google's own Gemini CLI ships this client, but a client secret does
        # not belong in a public repository. Supplied via the environment;
        # without it Gemini stays import-only (see supports_login).
        "client_secret_env": "AI_SWITCH_GEMINI_CLIENT_SECRET",
        "client_secret": "",
        "scopes": (
            "https://www.googleapis.com/auth/cloud-platform "
            "https://www.googleapis.com/auth/userinfo.email "
            "https://www.googleapis.com/auth/userinfo.profile"
        ),
        "port": 8085,
        "path": "/oauth2callback",
        "extra_auth_params": {"access_type": "offline", "prompt": "consent"},
        "token_style": "form",
    },
}

_TIMEOUT = 20
_SESSION_TTL = 10 * 60
_sessions: dict = {}
_sessions_lock = threading.RLock()
_servers: dict = {}
_token_refresh_flights_lock = threading.RLock()
_token_refresh_flights: dict[tuple[str, str], dict] = {}
_REFRESH_LEASE_TTL = 45.0
_REFRESH_LEASE_WAIT = _TIMEOUT + 5.0
_REFRESH_LEASE_POLL = 0.05
_REFRESH_LEASE_HEARTBEAT = _REFRESH_LEASE_TTL / 3


def _redirect_uri(provider: str) -> str:
    cfg = PROVIDERS[provider]
    return f"http://localhost:{cfg['port']}{cfg['path']}"


def supports_login(provider: str) -> bool:
    """Whether a browser OAuth login is possible for ``provider``.

    A provider that needs a client secret is only available when the secret is
    actually configured, so the UI never offers a login that cannot work.
    """
    cfg = PROVIDERS.get(provider)
    if not cfg:
        return False
    if cfg.get("client_secret_env") and not _client_secret(cfg):
        return False
    return True


def _client_secret(cfg: dict) -> str:
    """Client secret from the environment, falling back to a literal if any."""
    env_key = str(cfg.get("client_secret_env") or "").strip()
    if env_key:
        value = str(os.environ.get(env_key) or "").strip()
        if value:
            return value
    return str(cfg.get("client_secret") or "").strip()


# ── PKCE ───────────────────────────────────────────────────────────

def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _make_verifier() -> str:
    return _b64url(secrets.token_bytes(48))


def _challenge(verifier: str) -> str:
    return _b64url(hashlib.sha256(verifier.encode("utf-8")).digest())


def _decode_jwt(token: str) -> dict:
    parts = str(token or "").split(".")
    if len(parts) < 2:
        return {}
    try:
        pad = "=" * (-len(parts[1]) % 4)
        body = json.loads(base64.urlsafe_b64decode(parts[1] + pad).decode("utf-8"))
        return body if isinstance(body, dict) else {}
    except Exception:
        return {}


def _jwt_exp_ms(token: str) -> Optional[int]:
    exp = _decode_jwt(token).get("exp")
    try:
        exp = int(exp)
    except (TypeError, ValueError, OverflowError):
        return None
    return exp * 1000 if exp > 0 else None


def _session() -> requests.Session:
    s = requests.Session()
    s.trust_env = True
    return s


# ── authorization / token endpoints ────────────────────────────────

def build_authorization_url(provider: str, state: str, code_verifier: str, redirect_uri: str) -> str:
    cfg = PROVIDERS[provider]
    params = {
        "client_id": cfg["client_id"],
        "response_type": "code",
        "redirect_uri": redirect_uri,
        "scope": cfg["scopes"],
        "state": state,
        "code_challenge": _challenge(code_verifier),
        "code_challenge_method": "S256",
    }
    params.update(cfg.get("extra_auth_params") or {})
    return f"{cfg['auth_url']}?{urlencode(params)}"


def _parse_token_payload(provider: str, body: dict, redirect_uri: str = "") -> dict:
    access_token = body.get("access_token")
    access = access_token.strip() if isinstance(access_token, str) else ""
    refresh = str(body.get("refresh_token") or "").strip()
    id_token = str(body.get("id_token") or "").strip()
    if not access:
        raise ValueError("token 响应缺少 access_token")
    expires_at = None
    expires_in = body.get("expires_in")
    try:
        seconds = int(float(expires_in))
        if not isinstance(expires_in, bool) and seconds > 0:
            expires_at = int(time.time() * 1000) + seconds * 1000
    except (TypeError, ValueError, OverflowError):
        expires_at = None
    if not expires_at:
        expires_at = _jwt_exp_ms(access)

    fields = {
        "provider": provider,
        "access_token": access,
        "refresh_token": refresh,
        "id_token": id_token,
        "expires_at": expires_at,
        "source": "oauth",
        "status": "active",
    }
    if provider == "codex":
        claims = _decode_jwt(id_token)
        auth = claims.get("https://api.openai.com/auth") if isinstance(claims.get("https://api.openai.com/auth"), dict) else {}
        fields["account_id"] = str(auth.get("chatgpt_account_id") or "")
        fields["plan_type"] = str(auth.get("chatgpt_plan_type") or "")
        fields["email"] = str(claims.get("email") or "")
    elif provider == "claude":
        acct = body.get("account") if isinstance(body.get("account"), dict) else {}
        org = body.get("organization") if isinstance(body.get("organization"), dict) else {}
        fields["email"] = str(acct.get("email_address") or "")
        fields["account_id"] = str(acct.get("uuid") or "")
        fields["raw_meta"] = {"organizationId": str(org.get("uuid") or ""), "organizationName": str(org.get("name") or "")}
    elif provider == "gemini":
        claims = _decode_jwt(id_token)
        fields["email"] = str(claims.get("email") or "")
        fields["project_id"] = str(body.get("project_id") or "")
    return fields


def exchange_code(provider: str, code: str, code_verifier: str, redirect_uri: str, state: str) -> dict:
    cfg = PROVIDERS[provider]
    data = {
        "grant_type": "authorization_code",
        "client_id": cfg["client_id"],
        "code": code,
        "redirect_uri": redirect_uri,
        "code_verifier": code_verifier,
    }
    secret = _client_secret(cfg)
    if secret:
        data["client_secret"] = secret
    if provider == "claude":
        data["state"] = state
    return _request_tokens(provider, data, "换取令牌失败")


def refresh_tokens(provider: str, refresh_token: str) -> dict:
    cfg = PROVIDERS.get(provider)
    if not cfg:
        raise RuntimeError(f"{provider} 不支持刷新")
    data = {
        "grant_type": "refresh_token",
        "client_id": cfg["client_id"],
        "refresh_token": refresh_token,
    }
    secret = _client_secret(cfg)
    if secret:
        data["client_secret"] = secret
    payload = _request_tokens(provider, data, "刷新令牌失败")
    # refresh responses may omit refresh_token -> keep the old one
    if not payload.get("refresh_token"):
        payload["refresh_token"] = refresh_token
    return payload


class _TokenRequestError(RuntimeError):
    """A known-safe message assembled without provider-supplied text."""


class _RefreshCoordinationError(RuntimeError):
    """A local, non-provider diagnostic safe to expose to the account owner."""


def _request_tokens(provider: str, data: dict, failure: str) -> dict:
    cfg = PROVIDERS[provider]
    encoding = "json" if cfg["token_style"] == "json" else "data"
    with _session() as session:
        try:
            response = session.post(
                cfg["token_url"], headers={"Accept": "application/json"},
                timeout=_TIMEOUT, allow_redirects=False, **{encoding: data},
            )
        except requests.Timeout:
            raise _TokenRequestError(f"{failure}：请求超时") from None
        except requests.RequestException:
            raise _TokenRequestError(f"{failure}：网络请求异常") from None
        except Exception:
            raise _TokenRequestError(f"{failure}：请求失败") from None
        if response.status_code != 200:
            code = _oauth_error_code(response)
            detail = f" ({code})" if code else ""
            raise _TokenRequestError(f"{failure} HTTP {response.status_code}{detail}")
        try:
            body = response.json()
            if isinstance(body, dict):
                return _parse_token_payload(provider, body)
        except (TypeError, ValueError):
            pass
        raise _TokenRequestError(f"{failure}：端点返回无效响应")


def _oauth_error_code(response) -> str:
    """Return only recognized OAuth error codes, not arbitrary provider text."""
    try:
        body = response.json()
    except Exception:
        return ""
    value = body.get("error") if isinstance(body, dict) else ""
    if isinstance(value, dict):
        value = value.get("code") or value.get("type")
    return value if isinstance(value, str) and value in (
        "invalid_grant", "invalid_client", "invalid_request", "unauthorized_client",
        "unsupported_grant_type", "invalid_scope", "server_error", "temporarily_unavailable",
    ) else ""


def _token_expiry_ms(account: dict) -> int:
    try:
        return int(account.get("expires_at") or 0)
    except (TypeError, ValueError, OverflowError):
        return 0


def _token_is_fresh(account: dict, skew_ms: int) -> bool:
    return bool(account.get("access_token")) and (
        _token_expiry_ms(account) - skew_ms > int(time.time() * 1000)
    )


def _refresh_lease_key(provider: str, account_id: str) -> str:
    # Do not put an email, account id, or token into the shared lease table.
    digest = hashlib.sha256(f"{provider}:{account_id}".encode("utf-8")).hexdigest()
    return f"oauth-refresh:{digest}"


def _claim_refresh_lease(account: dict, provider: str, account_id: str, skew_ms: int):
    """Wait for another process' refresh or atomically become the refresher.

    Returns ``(account, owns_lease, owner_token)``. A refreshed account is
    returned with ``owns_lease=False``; callers must not submit a second token
    request. The owner token is needed only for a compare-owner release.
    Storage failures are fail-closed rather than falling back to an
    uncoordinated provider request.
    """
    from core import accounts as acc_store
    from core import data as storage

    lease_key = _refresh_lease_key(provider, account_id)
    owner = secrets.token_urlsafe(18)
    deadline = time.monotonic() + _REFRESH_LEASE_WAIT
    while True:
        current = acc_store.get_account(account_id)
        if not current or current.get("provider") != provider:
            raise _RefreshCoordinationError("账号不存在或类型已改变")
        if _token_is_fresh(current, skew_ms):
            return current, False, ""
        try:
            claimed = storage.acquire_account_refresh_lease(
                lease_key, owner, _REFRESH_LEASE_TTL,
            )
        except Exception:
            raise _RefreshCoordinationError("刷新租约不可用") from None
        if claimed:
            # A previous process may have committed just before our claim.
            current = acc_store.get_account(account_id)
            if not current or current.get("provider") != provider:
                storage.release_account_refresh_lease(lease_key, owner)
                raise _RefreshCoordinationError("账号不存在或类型已改变")
            if _token_is_fresh(current, skew_ms):
                storage.release_account_refresh_lease(lease_key, owner)
                return current, False, ""
            return current, True, owner
        if time.monotonic() >= deadline:
            raise _RefreshCoordinationError("账号刷新等待其他进程超时")
        time.sleep(_REFRESH_LEASE_POLL)


def _start_refresh_lease_heartbeat(lease_key: str, owner: str):
    """Renew an active lease while a bounded provider request is in flight."""
    from core import data as storage

    stopped = threading.Event()
    lost = threading.Event()

    def maintain():
        while not stopped.wait(_REFRESH_LEASE_HEARTBEAT):
            try:
                if not storage.renew_account_refresh_lease(
                    lease_key, owner, _REFRESH_LEASE_TTL,
                ):
                    lost.set()
                    return
            except Exception:
                # If renewal cannot be confirmed, final persistence remains
                # fenced by the same lease row and therefore fails closed.
                lost.set()
                return

    thread = threading.Thread(target=maintain, name="oauth-refresh-lease", daemon=True)
    thread.start()
    return stopped, lost, thread


def ensure_fresh_token(account: dict, skew_ms: int = 60_000) -> Optional[dict]:
    """Refresh an expiring token with per-account single-flight coordination.

    Concurrent callers wait for the first refresh, then reuse its persisted
    account result instead of submitting the same refresh token again. A later,
    sequential call still checks expiry and is never served from a stale cache.
    """
    from core import accounts as acc_store

    account_id = str(account.get("id") or "").strip()
    provider = str(account.get("provider") or "").lower()
    if not account_id or provider not in PROVIDERS:
        return None
    flight_key = (provider, account_id)
    with _token_refresh_flights_lock:
        flight = _token_refresh_flights.get(flight_key)
        owner = flight is None
        if owner:
            current = acc_store.get_account(account_id)
            if not current or current.get("provider") != provider:
                return None
            if (_token_expiry_ms(current) - skew_ms > int(time.time() * 1000)
                    and current.get("access_token")):
                return current if current.get("access_token") != account.get("access_token") else None
            if not current.get("refresh_token"):
                return None
            flight = {"event": threading.Event(), "result": None, "error": ""}
            _token_refresh_flights[flight_key] = flight
    if not owner:
        flight["event"].wait()
        if flight["error"]:
            raise RuntimeError(flight["error"])
        return dict(flight["result"]) if isinstance(flight["result"], dict) else None

    result = None
    current = None
    lease_key = ""
    lease_owner = ""
    lease_owned = False
    lease_heartbeat = None
    error = ""
    try:
        current, lease_owned, lease_owner = _claim_refresh_lease(account, provider, account_id, skew_ms)
        if not lease_owned:
            result = current
            return result
        lease_key = _refresh_lease_key(provider, account_id)
        lease_heartbeat = _start_refresh_lease_heartbeat(lease_key, lease_owner)
        payload = refresh_tokens(provider, current["refresh_token"])
        lease_heartbeat[0].set()
        lease_heartbeat[2].join(timeout=1)
        if lease_heartbeat[1].is_set():
            raise _RefreshCoordinationError("刷新租约已失效，未保存刷新结果")
        fields = {
            field: payload.get(field)
            for field in ("access_token", "refresh_token", "id_token", "account_id", "plan_type", "email")
            if payload.get(field) not in (None, "")
        }
        fields.update(expires_at=payload.get("expires_at"), last_refresh_at=_now_iso(), last_error="")
        result = acc_store.update_account_after_refresh(
            current, refresh_lease=(lease_key, lease_owner), **fields,
        )
        if not result:
            from core import data as storage
            if not storage.account_refresh_lease_is_current(lease_key, lease_owner):
                raise _RefreshCoordinationError("刷新租约已失效，未保存刷新结果")
            raise _RefreshCoordinationError("账号凭证在刷新期间已变更或删除")
        return result
    except Exception as exc:
        error = str(exc) if isinstance(exc, (_TokenRequestError, _RefreshCoordinationError)) else "令牌刷新失败"
        if lease_heartbeat is not None:
            lease_heartbeat[0].set()
            lease_heartbeat[2].join(timeout=1)
        if current is not None and lease_owned:
            try:
                acc_store.update_account_after_refresh(
                    current, refresh_lease=(lease_key, lease_owner), last_error=error,
                )
            except Exception:
                log.warning("could not persist token refresh failure for account %s", account_id)
        raise RuntimeError(error) from None
    finally:
        if lease_heartbeat is not None:
            lease_heartbeat[0].set()
            lease_heartbeat[2].join(timeout=1)
        if lease_owned:
            try:
                from core import data as storage
                storage.release_account_refresh_lease(lease_key, lease_owner)
            except Exception:
                log.warning("could not release token refresh lease for account %s", account_id)
        with _token_refresh_flights_lock:
            flight["result"] = dict(result) if isinstance(result, dict) else None
            flight["error"] = error
            _token_refresh_flights.pop(flight_key, None)
            flight["event"].set()


def _now_iso() -> str:
    import datetime as _dt
    return _dt.datetime.now(_dt.timezone.utc).isoformat()


# ── loopback callback server ───────────────────────────────────────

class _CallbackHandler(BaseHTTPRequestHandler):
    server_version = "AISwitchOAuth/1.0"

    def log_message(self, *args):  # silence
        return

    def do_GET(self):
        try:
            parsed = urlparse(self.path)
            params = parse_qs(parsed.query, max_num_fields=16)
        except (TypeError, ValueError):
            self._respond(400, "授权回调参数无效")
            return
        code = (params.get("code") or [""])[0]
        state = (params.get("state") or [""])[0]
        error = (params.get("error") or [""])[0]
        if len(code) > 8192 or len(state) > 256 or len(error) > 128:
            self._respond(400, "授权回调参数超出限制")
            return
        result = self._session_for_callback(state)
        if result is None:
            self._respond(400, "授权回调状态无效、已过期或已处理")
            return
        provider = result.get("provider")
        redirect_uri = result.get("redirect_uri")

        if parsed.path != urlparse(redirect_uri or "").path:
            self._respond(404, "回调路径不存在")
            return
        if any(len(params.get(key, [])) > 1 for key in ("code", "state", "error")) or (code and error):
            self._respond(400, "授权回调参数无效")
            return
        if not code and not error:
            self._respond(400, "缺少授权结果")
            return
        if not self._claim_callback(result, state):
            self._respond(400, "授权回调状态无效、已过期或已处理")
            return
        if error:
            safe_error = error if error in ("access_denied", "temporarily_unavailable", "server_error") else "authorization_failed"
            self._finish(result, False, f"授权被拒绝: {safe_error}")
            return
        try:
            fields = exchange_code(provider, code, result["code_verifier"], redirect_uri, state)
            from core import accounts as acc_store
            saved = acc_store.add_account(fields)
            self._finish(
                result, True, "登录成功",
                account_id=str(saved["account"].get("id")), created=saved.get("created"),
            )
        except Exception as e:
            log.warning("oauth callback failed (%s)", type(e).__name__)
            self._finish(result, False, str(e) if isinstance(e, _TokenRequestError) else "授权回调处理失败，请重新登录")

    def _session_for_callback(self, state: str) -> Optional[dict]:
        with _sessions_lock:
            _prune_sessions()
            result = _sessions.get(state)
            if not isinstance(result, dict):
                return None
            if result.get("provider") != getattr(self.server, "oauth_provider", result.get("provider")):
                return None
            return result

    def _claim_callback(self, result: dict, state: str) -> bool:
        with _sessions_lock:
            _prune_sessions()
            session_state = str(result.get("state") or "")
            if not state or not secrets.compare_digest(session_state.encode("utf-8"), state.encode("utf-8")):
                return False
            if _sessions.get(session_state) is not result:
                return False
            if result.get("status") != "pending" or result.get("callback_claimed"):
                return False
            result["callback_claimed"] = True
            return True

    def _finish(self, result, ok, message="", **extra):
        with _sessions_lock:
            result["status"] = "success" if ok else "error"
            result["error"] = "" if ok else message
            result.update(extra)
            result["updated_at"] = _now_iso()
        html = _result_page(ok, message)
        self._respond(200 if ok else 400, html, html=True)

    def _respond(self, status, body, html=False):
        data = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8" if html else "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def _result_page(ok: bool, message: str) -> str:
    title = "登录成功" if ok else "登录失败"
    color = "#16846b" if ok else "#c2414b"
    return f"""<!doctype html><html lang="zh"><head><meta charset="utf-8">
<title>{title}</title></head><body style="font-family:system-ui;text-align:center;padding:64px">
<h1 style="color:{color}">{title}</h1><p>{html.escape(str(message), quote=True)}</p>
<p style="color:#7b8494">可以关闭此页面并返回 AI Switch。</p></body></html>"""


def _ensure_server(provider: str, result: dict) -> None:
    port = PROVIDERS[provider]["port"]
    srv = _servers.get(port)
    if srv is not None:
        return
    server = ThreadingHTTPServer(("127.0.0.1", port), _CallbackHandler)
    server.oauth_provider = provider  # type: ignore[attr-defined]
    server.daemon_threads = True
    t = threading.Thread(target=server.serve_forever, daemon=True, name=f"oauth-{provider}")
    t.start()
    _servers[port] = server


# ── login session API ──────────────────────────────────────────────

def start_login(provider: str) -> dict:
    provider = str(provider or "").lower()
    if provider not in PROVIDERS:
        raise ValueError(f"{provider} 不支持浏览器登录，请改用导入")
    if not supports_login(provider):
        raise ValueError(f"{provider} 登录配置未就绪，请改用导入")
    state = secrets.token_urlsafe(24)
    verifier = _make_verifier()
    redirect_uri = _redirect_uri(provider)
    result = {
        "provider": provider,
        "state": state,
        "code_verifier": verifier,
        "redirect_uri": redirect_uri,
        "status": "pending",
        "error": "",
        "created_at": _now_iso(),
        "updated_at": _now_iso(),
    }
    with _sessions_lock:
        _prune_sessions()
        _sessions[state] = result
        try:
            _ensure_server(provider, result)
        except OSError as e:
            result["status"] = "error"
            result["error"] = f"无法监听本地回调端口 {PROVIDERS[provider]['port']}: {e}"
            raise RuntimeError(result["error"])
    return {
        "provider": provider,
        "state": state,
        "authorization_url": build_authorization_url(provider, state, verifier, redirect_uri),
        "redirect_uri": redirect_uri,
        "instructions": f"在浏览器打开授权链接，完成后会自动回调 {redirect_uri}。",
    }


def get_login_status(state: str) -> dict:
    with _sessions_lock:
        _prune_sessions()
        s = _sessions.get(state)
    if not s:
        return {"status": "unknown", "error": "会话不存在或已过期"}
    out = {
        "status": s.get("status"),
        "provider": s.get("provider"),
        "error": s.get("error") or "",
        "account_id": s.get("account_id"),
        "created": s.get("created"),
    }
    return out


def _prune_sessions() -> None:
    now = time.time()
    for key in list(_sessions.keys()):
        try:
            created = _sessions[key].get("created_at")
            import datetime as _dt
            ts = _dt.datetime.fromisoformat(created).timestamp()
            if now - ts >= _SESSION_TTL or ts > now:
                _sessions.pop(key, None)
        except Exception:
            _sessions.pop(key, None)
