import json
import random
import re
import threading
from contextlib import contextmanager
from typing import Optional
from urllib.parse import quote, urlparse

import requests

# Short, low-cost probe texts — pick randomly so checks are not identical every run
_PROBE_PROMPTS = (
    "hi",
    "hello",
    "ping",
    "ok?",
    "1+1",
    "test",
    "hey",
    "status",
    "yo",
    "check",
)

# Per-thread probe knobs (bulk/quick health can lower timeout without global races)
_tls = threading.local()
_session_local = threading.local()
_extra_headers = threading.local()


_PRODUCT_HEADERS = {'User-Agent': 'AI-Switch/2.1 (API compatibility probe)', 'Accept': 'application/json'}
_WIRE_OWNED = {'authorization', 'api-key', 'x-api-key', 'x-goog-api-key', 'host', 'content-length', 'transfer-encoding', 'connection'}


def set_extra_headers(headers, *, provider=None) -> None:
    """Set the vendor's custom request headers for the current thread.

    Every probe issued after this call merges these on top of the session's
    default headers, without clobbering the per-request auth/Content-Type the
    probe sets explicitly. Callers set this once per vendor/key operation.
    """
    _extra_headers.value = {
        str(k): str(v) for k, v in (headers or {}).items() if str(k).strip()
    } or {}
    _extra_headers.provider = provider


def set_probe_vendor(vendor, headers):
    # Text probes own transport/auth fields; leave unrelated balance and
    # inventory operations' template contracts alone.
    set_extra_headers({k:v for k,v in headers.items() if k.lower() not in _WIRE_OWNED},
                      provider=vendor.get('provider'))


def get_extra_headers() -> dict:
    return dict(getattr(_extra_headers, "value", {}) or {})


def probe_prompt() -> str:
    return random.choice(_PROBE_PROMPTS)


def _new_session() -> requests.Session:
    """Reuse one Session per thread to avoid TLS handshake on every probe."""
    s = getattr(_session_local, "session", None)
    if s is None:
        s = requests.Session()
        # Requests also honors REQUESTS_CA_BUNDLE for private PKI.
        s.verify = True
        # Several NewAPI deployments block Requests' default
        # ``python-requests/*`` user agent at their WAF before authentication.
        # Use a stable product UA so probes match normal SDK traffic.
        s.headers.update(_PRODUCT_HEADERS)
        _session_local.session = s
    _apply_extra_headers(s)
    return s


def _apply_extra_headers(s: requests.Session) -> None:
    """Merge the current thread's vendor headers onto a cached session.

    The session is reused across operations, so headers set for a previous
    vendor are removed before the current set is applied.
    """
    extra = getattr(_extra_headers, "value", None) or {}
    applied = getattr(_session_local, "applied_extra", None) or {}
    for k in list(applied):
        if k not in extra:
            s.headers.pop(k, None)
    s.headers.update(_PRODUCT_HEADERS)
    for k, v in extra.items():
        s.headers[k] = str(v)
    _session_local.applied_extra = dict(extra)


def _set_scan_status(success: bool, error: str = "") -> None:
    _tls.scan_ok = bool(success)
    _tls.scan_error = str(error or "")[:2000]


def _get_scan_status() -> tuple[bool, str]:
    return bool(getattr(_tls, "scan_ok", False)), str(getattr(_tls, "scan_error", "") or "")


def _is_html_response(response) -> bool:
    content_type = str((response.headers or {}).get("Content-Type") or "").lower()
    body = str(response.text or "").lstrip().lower()
    return "text/html" in content_type or body.startswith(("<!doctype html", "<html"))


def _html_gateway_error(response, path: str) -> str:
    """Describe an upstream WAF/proxy page without misclassifying the model."""
    server = str((response.headers or {}).get("Server") or "").strip()
    detail = f"HTTP {response.status_code} HTML response on {path}"
    if server:
        detail += f" ({server})"
    return detail + ": request blocked by site WAF/proxy before the API handled it"


# Some gateways/CDNs answer with HTTP 200 while serving a 4xx/5xx error page
# body (nginx ``error_page``, WAF interception). Detect those so a broken site
# is not mistaken for a healthy one.
_HTML_ERROR_STATUS_RE = re.compile(
    r"<(?:title|h1|h2|center)[^>]*>\s*(?:error\s*)?(4\d{2}|5\d{2})\b[^<]{0,40}</(?:title|h1|h2|center)>",
    re.IGNORECASE,
)
_HTML_ERROR_PHRASES = (
    "502 bad gateway",
    "503 service temporarily unavailable",
    "503 service unavailable",
    "504 gateway time-out",
    "504 gateway timeout",
    "500 internal server error",
)


def _html_error_page(response) -> str:
    """Reason string when an HTML body is a proxy/nginx error page, else ''.

    Handles the common case where the HTTP status is 200 but the body is a
    4xx/5xx error page (misconfigured ``error_page`` or a WAF).
    """
    try:
        ctype = str((response.headers or {}).get("Content-Type") or "").lower()
        body = response.text or ""
    except Exception:
        return ""
    sample = body[:4000]
    low = sample.lower()
    if not ("html" in ctype or "<html" in low or "<center" in low or "<title" in low):
        return ""
    m = _HTML_ERROR_STATUS_RE.search(sample)
    if m:
        return f"HTTP error page ({m.group(1)})"
    for phrase in _HTML_ERROR_PHRASES:
        if phrase in low:
            return f"HTTP error page ({phrase})"
    return ""


def get_probe_timeout(default: float = None) -> float:
    override = getattr(_tls, "probe_timeout", None)
    if override is not None:
        try:
            return max(2.0, float(override))
        except Exception:
            pass
    return float(default if default is not None else PROBE_TIMEOUT)


@contextmanager
def probe_profile(timeout: float = None, retries: int = None):
    """Temporarily override probe timeout (and optionally expose retries via TLS)."""
    prev_t = getattr(_tls, "probe_timeout", None)
    prev_r = getattr(_tls, "probe_retries", None)
    try:
        if timeout is not None:
            _tls.probe_timeout = timeout
        if retries is not None:
            _tls.probe_retries = retries
        yield
    finally:
        if prev_t is None:
            if hasattr(_tls, "probe_timeout"):
                delattr(_tls, "probe_timeout")
        else:
            _tls.probe_timeout = prev_t
        if prev_r is None:
            if hasattr(_tls, "probe_retries"):
                delattr(_tls, "probe_retries")
        else:
            _tls.probe_retries = prev_r

# ── Provider Registry ─────────────────────────────────────

PROVIDERS = [
    {
        "id": "openai",
        "name": "OpenAI",
        "base_url": "https://api.openai.com/v1",
        "check_type": "openai_chat",
    },
    {
        "id": "anthropic",
        "name": "Anthropic",
        "base_url": "https://api.anthropic.com",
        "check_type": "anthropic",
    },
    {
        "id": "google",
        "name": "Google Gemini",
        "base_url": "https://generativelanguage.googleapis.com/v1beta",
        "check_type": "gemini",
    },
    {
        "id": "deepseek",
        "name": "DeepSeek",
        "base_url": "https://api.deepseek.com/v1",
        "check_type": "openai_chat",
    },
    {
        "id": "openrouter",
        "name": "OpenRouter",
        "base_url": "https://openrouter.ai/api/v1",
        "check_type": "openai_chat",
    },
    {
        "id": "groq",
        "name": "Groq",
        "base_url": "https://api.groq.com/openai/v1",
        "check_type": "openai_chat",
    },
    {
        "id": "together",
        "name": "Together AI",
        "base_url": "https://api.together.xyz/v1",
        "check_type": "openai_chat",
    },
    {
        "id": "xai",
        "name": "xAI (Grok)",
        "base_url": "https://api.x.ai/v1",
        "check_type": "openai_chat",
    },
    {
        "id": "perplexity",
        "name": "Perplexity",
        "base_url": "https://api.perplexity.ai",
        "check_type": "openai_chat",
    },
    {
        "id": "mistral",
        "name": "Mistral AI",
        "base_url": "https://api.mistral.ai/v1",
        "check_type": "openai_chat",
    },
    {
        "id": "cohere",
        "name": "Cohere",
        "base_url": "https://api.cohere.ai/v1",
        "check_type": "openai_chat",
    },
    {
        "id": "moonshot",
        "name": "Moonshot AI (Kimi)",
        "base_url": "https://api.moonshot.cn/v1",
        "check_type": "openai_chat",
    },
    {
        "id": "kimi-code",
        "name": "Kimi Code",
        "base_url": "https://api.kimi.com/coding/v1",
        "check_type": "openai_chat",
    },
    {
        "id": "zai",
        "name": "Z.AI (GLM / Zhipu)",
        "base_url": "https://open.bigmodel.cn/api/paas/v4",
        "check_type": "openai_chat",
    },
    {
        "id": "minimax",
        "name": "MiniMax",
        "base_url": "https://api.minimax.chat/v1",
        "check_type": "openai_chat",
    },
    {
        "id": "alibaba",
        "name": "Alibaba (Qwen)",
        "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "check_type": "openai_chat",
    },
    # Volcengine Ark is two products behind one host with *different* base
    # URLs, and picking the wrong one is expensive rather than merely broken:
    # ``/api/v3`` bills pay-as-you-go, ``/api/coding`` draws down a Coding Plan
    # subscription. They also use different model names, so each variant is its
    # own preset.
    {
        "id": "volcengine",
        "name": "Volcengine Ark · Coding Plan",
        "base_url": "https://ark.cn-beijing.volces.com/api/coding/v3",
        "check_type": "openai_chat",
    },
    {
        "id": "volcengine-ark",
        "name": "Volcengine Ark · Pay-as-you-go",
        "base_url": "https://ark.cn-beijing.volces.com/api/v3",
        "check_type": "openai_chat",
    },
    {
        "id": "volcengine-coding-anthropic",
        "name": "Volcengine Ark · Coding Plan (Claude Code)",
        "base_url": "https://ark.cn-beijing.volces.com/api/coding",
        "check_type": "anthropic",
    },
    {
        "id": "volcengine-ark-anthropic",
        "name": "Volcengine Ark · Pay-as-you-go (Claude Code)",
        "base_url": "https://ark.cn-beijing.volces.com/api/compatible",
        "check_type": "anthropic",
    },
    {
        "id": "freeai",
        "name": "Free.ai",
        "base_url": "https://api.free.ai/v1",
        "check_type": "openai_chat",
    },
    {
        "id": "fireworks",
        "name": "Fireworks AI",
        "base_url": "https://api.fireworks.ai/inference/v1",
        "check_type": "openai_chat",
    },
    {
        "id": "stepfun",
        "name": "StepFun (Step)",
        "base_url": "https://api.stepfun.com/v1",
        "check_type": "openai_chat",
    },
    {
        "id": "deepinfra",
        "name": "DeepInfra",
        "base_url": "https://api.deepinfra.com/v1/openai",
        "check_type": "openai_chat",
    },
    {
        "id": "cerebras",
        "name": "Cerebras",
        "base_url": "https://api.cerebras.ai/v1",
        "check_type": "openai_chat",
    },
    {
        "id": "novita",
        "name": "Novita AI",
        "base_url": "https://api.novita.ai/v3/openai",
        "check_type": "openai_chat",
    },
    {
        "id": "venice",
        "name": "Venice AI",
        "base_url": "https://api.venice.ai/api/v1",
        "check_type": "openai_chat",
    },
    {
        "id": "zeroone",
        "name": "01.AI (Yi)",
        "base_url": "https://api.lingyiwanwu.com/v1",
        "check_type": "openai_chat",
    },
    {
        "id": "ollama",
        "name": "Ollama",
        "base_url": "http://localhost:11434/v1",
        "check_type": "openai_chat",
    },
    {
        "id": "qianfan",
        "name": "Baidu Qianfan",
        "base_url": "https://qianfan.baidubce.com/v2",
        "check_type": "openai_chat",
    },
    {
        "id": "xiaomi-token-plan",
        "name": "Xiaomi Token Plan",
        "base_url": "https://token-plan-cn.xiaomimimo.com/v1",
        "check_type": "openai_chat_apikey",
    },
]

PROVIDER_MAP = {p["id"]: p for p in PROVIDERS}


# ── Wire profiles ──────────────────────────────────────────
#
# A few upstreams return OpenAI-shaped payloads but do not live at OpenAI's
# paths. free.ai is the worked example: ``/v1/chat/`` instead of
# ``/v1/chat/completions``, ``{"models": [...]}`` instead of ``{"data": [...]}``,
# and ``/v1/image/generate/`` instead of ``/v1/images/generations``.
#
# Rather than special-casing each call site, this table is matched by hostname
# and consulted by the probe and the proxy. Entries are additive: anything not
# listed keeps OpenAI's canonical paths.
_WIRE_PROFILES = (
    {
        "id": "freeai",
        "hosts": ("api.free.ai",),
        # Keys are the canonical OpenAI path a caller asks for; values are what
        # this upstream actually serves. Image responses are also reshaped (see
        # ``_adapt_freeai_media``): free.ai answers ``{job_id, url}`` where
        # OpenAI clients expect ``{data: [{url}]}``.
        "paths": {
            "chat/completions": "chat/",
            "images/generations": "image/generate/",
        },
        # Video / TTS / translate are deliberately absent: they answer with job
        # URLs or non-OpenAI fields (``text``/``target``), so passing them
        # through the OpenAI-compatible routes would return shapes clients
        # cannot read. Call them natively instead.
        # Model list shape: {"models": [{"id", "type", "self_hosted"}]}
        "models_shape": "freeai",
        # Native media answers need reshaping into OpenAI's contract (see
        # ``_adapt_freeai_media``).
        "media_shape": "freeai",
        # Keep chat + image: both are reachable through the hub (the image
        # answer is reshaped into OpenAI's ``{data: [{url}]}``). Video/TTS/
        # translate stay out — their native contracts do not map cleanly.
        "models_types": ("chat", "image"),
        # Health checks must not spend premium tokens, so probe the self-hosted
        # models the daily allowance covers.
        "probe_models": ["qwen7b", "qwen3-8b", "mistral", "deepseek-r1"],
        # Only chat completions exist: /v1/responses and /v1/messages answer 404,
        # so advertising them would probe dead endpoints.
        "chat_only": True,
    },
)


def wire_profile(url: str) -> dict:
    """Return the wire profile for a URL's host, or {} for canonical OpenAI."""
    try:
        host = (urlparse(str(url or "")).hostname or "").lower()
    except Exception:
        host = ""
    if not host:
        return {}
    for profile in _WIRE_PROFILES:
        for candidate in profile.get("hosts") or ():
            if host == candidate or host.endswith("." + candidate):
                return profile
    return {}


def wire_path(url: str, canonical: str) -> str:
    """Map a canonical OpenAI path to the one this upstream serves."""
    paths = wire_profile(url).get("paths") or {}
    return str(paths.get(canonical) or canonical)


# Users often paste the endpoint they were handed rather than the API root.
# `…/v1/chat`, `…/v1/chat/completions` and `…/v1/messages` all have to reduce to
# the version root, otherwise the probe appends its own path and asks for
# `/v1/chat/v1/models`. Only a version-qualified suffix is stripped, so a
# provider whose root really is `https://host/chat` is left alone.
_PASTED_ENDPOINT_RE = re.compile(
    r"(/v\d+)/(?:chat/completions|chat|completions|messages|responses)$",
    re.IGNORECASE,
)


def normalize_api_url(url: str) -> str:
    """Reduce a pasted endpoint URL to the API root the probes expect."""
    base = str(url or "").strip().rstrip("/")
    if not base:
        return base
    return _PASTED_ENDPOINT_RE.sub(r"\1", base)



def get_providers() -> list[dict]:
    return list(PROVIDERS)


def get_provider(provider_id: str) -> Optional[dict]:
    return PROVIDER_MAP.get(provider_id)


def chat_key_header(vendor, secret):
    provider = get_provider(vendor.get('provider') or '') or {}
    if provider.get('check_type') == 'openai_chat_apikey':
        return {'api-key': secret}
    return {'Authorization': 'Bearer ' + secret}


def text_wire_headers(endpoint, secret, provider=None, extra=None):
    """Use the same effective headers for a model probe and interactive text request."""
    headers = requests.structures.CaseInsensitiveDict(_PRODUCT_HEADERS)
    headers.update({k:v for k,v in (extra or {}).items() if k.lower() not in _WIRE_OWNED})
    headers['Content-Type'] = 'application/json'
    if endpoint == 'openai_chat':
        headers.update(chat_key_header({'provider':provider}, secret))
    elif endpoint == 'openai_responses':
        headers['Authorization'] = 'Bearer ' + secret
    elif endpoint == 'anthropic_messages':
        headers.update({'x-api-key':secret, 'anthropic-version':'2023-06-01'})
    elif endpoint == 'gemini_generate':
        headers['x-goog-api-key'] = secret
    else:
        raise ValueError('Unsupported text endpoint')
    return dict(headers)


def text_wire_url(endpoint, url, model='', *, stream=False):
    base = normalize_api_url(url)
    if endpoint == 'openai_responses':
        return _responses_url(base)
    if endpoint == 'anthropic_messages':
        return _anthropic_messages_url(base)
    if endpoint == 'gemini_generate':
        if not base.endswith(('/v1','/v1beta')):
            base += '/v1beta'
        action = 'streamGenerateContent?alt=sse' if stream else 'generateContent'
        return base + '/models/' + quote(model.removeprefix('models/'), safe='') + ':' + action
    if endpoint == 'openai_chat':
        suffix = '/' if base.endswith(('/v1','/v2','/v3','/v4')) else '/v1/'
        return base + suffix + wire_path(base, 'chat/completions')
    raise ValueError('Unsupported text endpoint')


def responses_payload(model, input_value):
    payload = {'input':input_value, 'stream':True, 'store':False}
    if model:
        payload['model'] = model
    return payload


def official_vendor_info(vendor: dict) -> dict:
    """Identify direct built-in provider endpoints, not relays using their name."""
    provider = get_provider(str((vendor or {}).get("provider") or "").strip())
    if not provider or str((vendor or {}).get("proxy_target") or "").strip():
        return {"official": False, "official_name": ""}
    try:
        actual = urlparse(str((vendor or {}).get("api_url") or "")).hostname or ""
        expected = urlparse(str(provider.get("base_url") or "")).hostname or ""
    except Exception:
        return {"official": False, "official_name": ""}
    official = bool(actual and expected and actual.lower() == expected.lower())
    return {
        "official": official,
        "official_name": provider.get("name") if official else "",
    }


def _normalize_host(host: str) -> str:
    return re.sub(r"^www\.", "", host.strip().lower())


def recognize_provider(text: str) -> Optional[dict]:
    text = text.strip().lower()

    direct = PROVIDER_MAP.get(text)
    if direct:
        return direct

    # Several products share one host (Volcengine Ark serves both the Coding
    # Plan and pay-as-you-go APIs from ark.cn-beijing.volces.com), so match the
    # full base URL before falling back to host-only matching. Longest base URL
    # wins, otherwise ``/api/v3`` would claim ``/api/coding/v3``.
    if "://" in text:
        best = None
        for p in PROVIDERS:
            base = str(p.get("base_url") or "").rstrip("/").lower()
            if not base:
                continue
            if text == base or text.startswith(base + "/") or text.startswith(base + "?"):
                if best is None or len(base) > len(str(best.get("base_url") or "")):
                    best = p
        if best:
            return best

    host_match = re.search(r"https?://([^\s/\"'<>]+)", text)
    if host_match:
        host = _normalize_host(host_match.group(1))
        for p in PROVIDERS:
            bu_host = _normalize_host(re.search(r"//([^/]+)", p["base_url"]).group(1)) if p["base_url"] else ""
            if host == bu_host or host.endswith("." + bu_host):
                return p
            if bu_host and (bu_host.endswith("." + host) or host in bu_host):
                return p

    for p in PROVIDERS:
        pid = p["id"].lower()
        pname = p["name"].lower()
        if text == pid or text == pname:
            return p
        if text in pid or pid in text or text in pname:
            return p

    return None


# ── Health-check probes ───────────────────────────────────

PROBE_TIMEOUT = 15
# Bulk/progressive health uses a shorter timeout (still overridable)
PROBE_TIMEOUT_QUICK = 8

_MODEL_CANDIDATES = ["gpt-3.5-turbo", "gpt-4o-mini", "deepseek-chat", "glm-4", "qwen-turbo", "mimo-v2.5-pro", ""]

# Volcengine Ark uses two unrelated model naming schemes:
#   * Coding Plan     — short aliases; ``ark-code-latest`` is routed to whatever
#                       model is selected in the console.
#   * Pay-as-you-go   — dated model IDs (``doubao-seed-2-1-pro-260915``) or an
#                       inference endpoint ID (``ep-...``) created in the console.
# Probing the wrong family answers "model not found", so the candidate list is
# picked from the base URL instead of being shared.
_VOLCENGINE_CODING_MODELS = [
    "ark-code-latest",
    "doubao-seed-code",
    "doubao-seed-2.1-pro",
    "doubao-seed-2.0-pro",
    "glm-5.3",
    "glm-4.7",
    "deepseek-v4.1-flash",
    "deepseek-v3.2",
    "kimi-k3",
    "kimi-k2.5",
]
_VOLCENGINE_ARK_MODELS = [
    "doubao-seed-2-1-pro-260915",
    "doubao-seed-2-0-pro-260215",
]


def _is_volcengine_url(url: str) -> bool:
    low = (url or "").lower()
    return "volces.com" in low or "volcengine" in low


def _volcengine_models(url: str) -> list[str]:
    """Model candidates for a Volcengine Ark URL, matching its product."""
    if "/coding" in (url or "").lower():
        return list(_VOLCENGINE_CODING_MODELS)
    return list(_VOLCENGINE_ARK_MODELS)


def _is_model_error(body: str) -> bool:
    lower = body.lower()
    if any(kw in lower for kw in [
        "model not found", "model not specified", "model name", "model does not exist",
        "not a supported model", "not supported model", "invalid model", "model cannot be empty",
        "no available channel for model", "model not available", "model access denied",
        "model not supported", "unknown model", "unrecognized model", "unsupportedmodel",
        "unsupported model", "does not support the coding plan",
        "无权访问", "无权限", "no access to model", "cannot access model",
        "令牌无权", "not allowed to access",
    ]):
        return True
    return False


def _is_quota_exhausted_body(body: str) -> bool:
    """True when 429/403 body means usage/billing cap, not a short rate-limit window.

    OpenCode Zen returns GoUsageLimitError / monthly caps as 429 — those must
    mark the key unhealthy so backends strip them.
    """
    bl = (body or "").lower()
    return any(
        x in bl
        for x in (
            "quota", "exhausted", "insufficient", "billing",
            "usagelimit", "usage limit", "usage_limit",
            "gousagelimit", "monthly limit", "credit", "balance",
            "no credits", "out of credits", "payment required",
            "额度",
        )
    )


def _requires_agentic_request(body: str) -> bool:
    lower = str(body or "").lower()
    return any(marker in lower for marker in (
        "non_agentic_blocked",
        "only serves agentic",
        "agentic (tool-calling) clients",
        "connect with an agentic client",
    ))


def _inspect_probe(response=None, *, preview=None):
    """Inspect only observed data; never extend a streaming health probe."""
    from core.model_guard import probe_inspector
    inspector = probe_inspector.get()
    if inspector is None:
        return
    try:
        if preview is None:
            inspector.inspect(response.json())
        else:
            for line in preview.splitlines():
                if line.startswith('data:') and line[5:].strip() != '[DONE]':
                    inspector.inspect(json.loads(line[5:]))
        inspector.finish()
    except (ValueError, AttributeError, TypeError):
        # A bounded preview often ends inside a JSON event.
        return


def _probe_chat_completions(url: str, headers: dict, models_to_try: Optional[list[str]] = None) -> tuple:
    # Use the URL as-is if it already contains a version path
    chat_url = text_wire_url('openai_chat', url)

    base_payload = {
        "messages": [{"role": "user", "content": probe_prompt()}],
    }
    candidates = models_to_try if models_to_try is not None else _MODEL_CANDIDATES
    # Filter out empty strings if we have other candidates
    if len(candidates) > 1:
        candidates = [m for m in candidates if m]
    try:
        all_model_errors = True
        any_403 = False
        last_403_body = None
        last_model_name = None
        last_model_err = ""
        for model in candidates:
            payload = dict(base_payload)
            if model:
                payload["model"] = model
            r = _new_session().post(chat_url, json=payload, headers=headers, timeout=get_probe_timeout())
            last_model_name = model or "(none)"
            if r.status_code == 200:
                _inspect_probe(r)
                try:
                    data = r.json()
                    msg = data.get("choices", [{}])[0].get("message", {}).get("content", "")
                    if not msg:
                        msg = json.dumps(data)[:200]
                except Exception:
                    msg = r.text[:200]
                return True, f"[{model}] {msg[:200]}"
            if r.status_code == 429:
                body = r.text[:300]
                if _is_quota_exhausted_body(body):
                    return False, f"Quota exhausted: {body}"
                return True, f"Rate limited: {body}"
            body = r.text[:500]
            if _is_html_response(r):
                return False, _html_gateway_error(r, "/chat/completions")
            if _requires_agentic_request(body):
                agentic_payload = dict(payload)
                agentic_payload["tools"] = [{
                    "type": "function",
                    "function": {
                        "name": "get_status",
                        "description": "Get current status",
                        "parameters": {"type": "object", "properties": {}},
                    },
                }]
                agentic_payload["tool_choice"] = "auto"
                r = _new_session().post(
                    chat_url,
                    json=agentic_payload,
                    headers=headers,
                    timeout=get_probe_timeout(),
                )
                if r.status_code == 200:
                    _inspect_probe(r)
                    return True, f"[{model}] agentic tool-call request ok"
                body = r.text[:500]
            if _is_model_error(body):
                last_model_err = f"[{model or '(none)'}] {body[:220]}"
                continue
            if r.status_code == 401:
                return False, f"Auth failed (HTTP 401)"
            if r.status_code == 403:
                body_lower = body.lower()
                if "blocked" in body_lower:
                    return False, f"Access blocked: {body}"
                any_403 = True
                last_403_body = body
                all_model_errors = False
                continue
            all_model_errors = False
            return False, f"HTTP {r.status_code}: {body}"
        if any_403:
            msg = last_403_body or "Access denied"
            return False, f"Model '{last_model_name}': {msg}"
        if all_model_errors:
            # Prefer last concrete channel/model error over generic phrase
            if last_model_err:
                return False, last_model_err
            return False, "No compatible model found (key group may have no channel)"
        return False, last_model_err or "No compatible model found"
    except requests.exceptions.Timeout:
        return False, "Timeout"
    except Exception as e:
        return False, str(e)[:200]


def probe_openai_chat(url: str, api_key: str, models_to_try: Optional[list[str]] = None) -> tuple:
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    if models_to_try is None:
        discovered = _scan_models_openai(url, headers)
        profile = wire_profile(url)
        if _is_volcengine_url(url):
            models_to_try = discovered + _volcengine_models(url) + [""]
        elif profile.get("probe_models"):
            # Probe the profile's free models first, then whatever the vendor
            # advertises. Health checks must not spend premium tokens purely
            # because inventory listed a paid model first.
            models_to_try = list(profile["probe_models"]) + discovered + [""]
        else:
            models_to_try = discovered + [""] if discovered else _MODEL_CANDIDATES
    
    return _probe_chat_completions(url, headers, models_to_try)


def _responses_url(url: str) -> str:
    base = (url or "").rstrip("/")
    if base.endswith(("/v1", "/v2", "/v3", "/v4")):
        return base + "/responses"
    if re.search(r"/v\d+/", base + "/"):
        # already has a version path mid-url; append responses under same host path
        return base + "/responses"
    return base + "/v1/responses"


def _probe_responses(url: str, headers: dict, models_to_try: Optional[list[str]] = None) -> tuple:
    """Probe OpenAI Responses API (Codex wire_api=responses).

    Prefer streaming SSE so we verify the path Codex actually uses.
    """
    resp_url = text_wire_url('openai_responses', url)
    candidates = models_to_try if models_to_try is not None else [
        "gpt-4o-mini", "gpt-4o", "gpt-4.1-mini", "gpt-4.1", "o4-mini", "o3-mini", "gpt-5-mini",
    ]
    if isinstance(candidates, str):
        candidates = [candidates]
    candidates = [m for m in (candidates or []) if m] or [""]
    try:
        last_err = ""
        for model in candidates:
            payload = responses_payload(model, probe_prompt())
            r = _new_session().post(
                resp_url, json=payload, headers=headers, timeout=get_probe_timeout(), stream=True,
            )
            if r.status_code == 200:
                # Read a small chunk of SSE to ensure stream works
                try:
                    chunk = next(r.iter_content(chunk_size=256), b"")
                    text = chunk.decode("utf-8", errors="replace") if isinstance(chunk, (bytes, bytearray)) else str(chunk)
                except Exception:
                    text = ""
                finally:
                    try:
                        r.close()
                    except Exception:
                        pass
                _inspect_probe(preview=text)
                preview = 'stream ok' if 'function_call' in text or 'tool_call' in text else (text or 'stream ok')[:160].replace('\n', ' ')
                return True, f"[responses:{model or 'default'}] {preview}"
            body = ""
            try:
                body = (r.text or "")[:400]
            except Exception:
                body = ""
            if _is_html_response(r):
                return False, _html_gateway_error(r, "/responses")
            last_err = f"HTTP {r.status_code}: {body}"
            if r.status_code == 401:
                return False, "Auth failed (HTTP 401) on /responses"
            if r.status_code == 403:
                bl = body.lower()
                if "quota" in bl or "balance" in bl or "insufficient" in bl or "额度" in body:
                    return False, f"Quota/billing on /responses: {body}"
                # may be model/group issue — try next model
                if _is_model_error(body):
                    continue
                return False, f"Access denied on /responses: {body}"
            if r.status_code == 429:
                if _is_quota_exhausted_body(body):
                    return False, f"Quota exhausted on /responses: {body}"
                return True, f"Rate limited on /responses: {body}"
            if r.status_code == 404:
                return False, "Responses API not found (HTTP 404) — endpoint may only support chat"
            if _is_model_error(body):
                continue
            # non-model hard error
            if r.status_code >= 500:
                return False, last_err
            continue
        return False, last_err or "No compatible model for /responses"
    except requests.exceptions.Timeout:
        return False, "Timeout on /responses"
    except Exception as e:
        return False, str(e)[:200]


def probe_openai_responses(url: str, api_key: str, models_to_try: Optional[list[str]] = None) -> tuple:
    """OpenAI-compatible Responses API probe (Bearer auth)."""
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    return _probe_responses(url, headers, models_to_try)


def probe_openai_chat_apikey(url: str, api_key: str, models_to_try: Optional[list[str]] = None) -> tuple:
    headers = {
        "api-key": api_key,
        "Content-Type": "application/json",
    }
    if models_to_try is None:
        discovered = _scan_models_openai(url, headers)
        models_to_try = discovered + [""]
    return _probe_chat_completions(url, headers, models_to_try)


def _strip_version_path(url: str) -> str:
    root = url.rstrip("/")
    for v in ("/v4", "/v3", "/v2", "/v1"):
        if root.endswith(v):
            return root[:-len(v)]
    return root


_ANTHROPIC_MODELS = [
    "claude-sonnet-4-20250514",
    "claude-3-5-sonnet-20241022",
    "claude-3-5-haiku-20241022",
    "claude-3-opus-20240229",
    "claude-3-sonnet-20240229",
    "claude-3-haiku-20240307",
    "claude-opus-4-20250514",
    "claude-3-5-sonnet-latest",
    "claude-3-5-haiku-latest",
]


def _anthropic_messages_url(url: str) -> str:
    root = url.rstrip("/")
    if root.endswith("/messages"):
        return root
    if root.endswith(("/v1", "/v2", "/v3", "/v4")):
        return root + "/messages"
    # Paths like .../anthropic or .../claude already imply the product root
    return root + "/v1/messages"


def probe_anthropic(url: str, api_key: str, models_to_try: Optional[list[str]] = None) -> tuple:
    chat_url = text_wire_url('anthropic_messages', url)
    headers = text_wire_headers('anthropic_messages', api_key, extra=get_extra_headers())
    # When a concrete model was supplied, do not silently fall back to another
    # model: model-level endpoint detection must answer for that exact model.
    # Legacy key-level probes (models_to_try=None) retain discovery/fallbacks.
    candidates = []
    seen = set()
    for m in (models_to_try or []):
        if m and m not in seen:
            seen.add(m)
            candidates.append(m)
    if models_to_try is not None:
        candidates = candidates or [""]
    else:
        # Prefer inventory → discovered (gateway-specific) → Claude defaults → common chat models
        for m in _scan_models_anthropic(url, api_key):
            if m and m not in seen:
                seen.add(m)
                candidates.append(m)
        # Volcengine Ark serves the Anthropic protocol too, but under different
        # model names than the Claude defaults below would guess.
        if _is_volcengine_url(url):
            for m in _volcengine_models(url):
                if m and m not in seen:
                    seen.add(m)
                    candidates.append(m)
        for m in list(_ANTHROPIC_MODELS) + ["mimo-v2.5-pro", "mimo-v2.5"] + [x for x in _MODEL_CANDIDATES if x]:
            if m and m not in seen:
                seen.add(m)
                candidates.append(m)
    try:
        last_body = ""
        last_code = 0
        all_model_errors = True
        for model in candidates:
            payload = {
                "model": model,
                "max_tokens": 10,
                "messages": [{"role": "user", "content": probe_prompt()}],
            }
            r = _new_session().post(chat_url, json=payload, headers=headers, timeout=get_probe_timeout())
            last_code = r.status_code
            last_body = r.text[:300]
            if r.status_code == 200:
                _inspect_probe(r)
                try:
                    content = r.json().get("content", [])
                    msg = ""
                    if isinstance(content, list):
                        for block in content:
                            if not isinstance(block, dict):
                                continue
                            if block.get("type") == "text" and block.get("text"):
                                msg = block.get("text")
                                break
                            if block.get("text"):
                                msg = block.get("text")
                                break
                            if block.get("thinking"):
                                msg = block.get("thinking")
                                break
                    if not msg:
                        msg = r.text[:200]
                except Exception:
                    msg = r.text[:200]
                return True, f"[{model}] {msg[:200]}"
            if _is_html_response(r):
                return False, _html_gateway_error(r, "/messages")
            if _requires_agentic_request(last_body):
                agentic_payload = dict(payload)
                agentic_payload["tools"] = [{
                    "name": "get_status",
                    "description": "Get current status",
                    "input_schema": {"type": "object", "properties": {}},
                }]
                r = _new_session().post(
                    chat_url,
                    json=agentic_payload,
                    headers=headers,
                    timeout=get_probe_timeout(),
                )
                last_code = r.status_code
                last_body = r.text[:300]
                if r.status_code == 200:
                    _inspect_probe(r)
                    return True, f"[{model}] agentic tool-call request ok"
            if r.status_code in (401, 403):
                body_lower = last_body.lower()
                if r.status_code == 403 and _is_model_error(last_body):
                    continue
                if "blocked" in body_lower:
                    return False, f"Access blocked: {last_body}"
                return False, f"Auth failed (HTTP {r.status_code})"
            if r.status_code == 429:
                if _is_quota_exhausted_body(last_body):
                    return False, f"Quota exhausted: {last_body}"
                return True, f"Rate limited: {last_body}"
            if _is_model_error(last_body):
                continue
            all_model_errors = False
            return False, f"HTTP {r.status_code}: {last_body}"
        if all_model_errors:
            return False, "No compatible model found"
        return False, f"HTTP {last_code}: {last_body}" if last_body else "No compatible model found"
    except requests.exceptions.Timeout:
        return False, "Timeout"
    except Exception as e:
        return False, str(e)[:200]


_GEMINI_MODELS = ["gemini-2.0-flash", "gemini-1.5-flash", "gemini-1.5-pro", "gemini-pro"]


def probe_gemini(url: str, api_key: str, models_to_try: Optional[list[str]] = None) -> tuple:
    base = url.rstrip("/")
    candidates = [m for m in (models_to_try or []) if m] or list(_GEMINI_MODELS)
    try:
        last_body = ""
        last_code = 0
        for model in candidates:
            chat_url = text_wire_url('gemini_generate', base, model)
            r = _new_session().post(chat_url, json={
                "contents": [{"parts": [{"text": probe_prompt()}]}],
            }, headers=text_wire_headers('gemini_generate', api_key, extra=get_extra_headers()), timeout=get_probe_timeout())
            last_code = r.status_code
            last_body = r.text[:300]
            if r.status_code == 200:
                _inspect_probe(r)
                try:
                    msg = r.json().get("candidates", [{}])[0].get("content", {}).get("parts", [{}])[0].get("text", "")
                    if not msg:
                        msg = r.text[:200]
                except Exception:
                    msg = r.text[:200]
                return True, f"[{model}] {msg[:200]}"
            if r.status_code in (401, 403):
                if _is_model_error(last_body):
                    continue
                return False, f"Auth failed (HTTP {r.status_code})"
            if r.status_code == 429:
                if _is_quota_exhausted_body(last_body):
                    return False, f"Quota exhausted: {last_body}"
                return True, f"Rate limited: {last_body}"
            if _is_model_error(last_body):
                continue
            return False, f"HTTP {r.status_code}: {last_body}"
        return False, "No compatible model found" if not last_body else f"HTTP {last_code}: {last_body}"
    except requests.exceptions.Timeout:
        return False, "Timeout"
    except Exception as e:
        return False, str(e)[:200]


_PROBE_FUNCS = {
    "openai_chat": probe_openai_chat,
    "openai_chat_apikey": probe_openai_chat_apikey,
    "openai_responses": probe_openai_responses,
    "anthropic": probe_anthropic,
    "gemini": probe_gemini,
}


def probe_provider(check_type: str, url: str, api_key: str, models_to_try: Optional[list[str]] = None) -> tuple:
    func = _PROBE_FUNCS.get(check_type, probe_openai_chat)
    return func(url, api_key, models_to_try)


def probe_single_model(check_type: str, url: str, api_key: str, model: str) -> tuple:
    """Probe one specific model. Returns (healthy, message)."""
    if not model:
        return False, "Model id required"
    if check_type == "anthropic":
        return probe_anthropic(url, api_key, [model])
    if check_type == "gemini":
        return probe_gemini(url, api_key, [model])
    headers = {"Content-Type": "application/json"}
    if check_type == "openai_chat_apikey":
        headers["api-key"] = api_key
    else:
        headers["Authorization"] = f"Bearer {api_key}"
    if check_type == "openai_responses":
        return _probe_responses(url, headers, [model])
    return _probe_chat_completions(url, headers, [model])


def _openai_versioned_path(url: str, *parts: str) -> str:
    """Join OpenAI-style path under a base that may already end with /vN."""
    base = normalize_api_url(url)
    suffix = "/".join(p.strip("/") for p in parts if p and str(p).strip("/"))
    if not suffix:
        return base
    if base.endswith(("/v1", "/v2", "/v3", "/v4")):
        return base + "/" + suffix
    if re.search(r"/v\d+/", base + "/"):
        return base + "/" + suffix
    return base + "/v1/" + suffix


def _probe_json_post(url: str, headers: dict, payload: dict, *, label: str) -> tuple:
    """Shared POST probe for non-chat JSON endpoints."""
    try:
        r = _new_session().post(url, json=payload, headers=headers, timeout=get_probe_timeout())
        body = ""
        try:
            body = (r.text or "")[:400]
        except Exception:
            body = ""
        if r.status_code == 200:
            return True, f"[{label}] ok"
        if _is_html_response(r):
            return False, _html_gateway_error(r, url.rsplit("/", 1)[-1])
        if r.status_code == 401:
            return False, f"Auth failed (HTTP 401) on {label}"
        if r.status_code == 429:
            if _is_quota_exhausted_body(body):
                return False, f"Quota exhausted on {label}: {body}"
            return True, f"Rate limited on {label}: {body}"
        if r.status_code == 404:
            return False, f"{label} not found (HTTP 404)"
        if r.status_code == 403:
            if _is_model_error(body):
                return False, f"[{label}] model error: {body}"
            bl = body.lower()
            if "quota" in bl or "balance" in bl or "insufficient" in bl or "额度" in body:
                return False, f"Quota/billing on {label}: {body}"
            return False, f"Access denied on {label}: {body}"
        if _is_model_error(body):
            return False, f"[{label}] model error: {body}"
        # Some gateways reject missing/invalid image params but still prove the route exists
        if r.status_code in (400, 422) and any(
            k in body.lower()
            for k in ("prompt", "size", "quality", "n ", '"n"', "image", "input", "file", "audio", "model")
        ):
            return True, f"[{label}] endpoint reachable (HTTP {r.status_code})"
        return False, f"HTTP {r.status_code} on {label}: {body}"
    except requests.exceptions.Timeout:
        return False, f"Timeout on {label}"
    except requests.exceptions.ConnectionError:
        return False, f"Connection refused on {label}"
    except Exception as e:
        return False, str(e)[:200]


def probe_openai_images(url: str, api_key: str, model: str = "") -> tuple:
    """Probe OpenAI Images generations API."""
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    mapped = wire_path(url, "images/generations")
    endpoint_url = _openai_versioned_path(url, mapped)
    if mapped.endswith("/") and not endpoint_url.endswith("/"):
        endpoint_url += "/"
    payload = {
        "prompt": "a red circle on white background",
        "n": 1,
        "size": "256x256",
    }
    if model:
        payload["model"] = model
    return _probe_json_post(endpoint_url, headers, payload, label=f"images:{model or 'default'}")


def probe_openai_videos(url: str, api_key: str, model: str = "") -> tuple:
    """Probe video generation-style endpoints (OpenAI / gateway variants)."""
    from core.video_adapters import adapter_for, moark_url
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    if adapter_for(url) == 'moark':
        return _probe_json_post(moark_url(url, '/v1/async/videos/generations'), headers,
                                {"prompt": "a cat waving", "model": model},
                                label=f"videos:async/videos/generations:{model or 'default'}")
    # Try a few common paths used by OpenAI-compatible gateways
    paths = ("videos", "videos/generations", "video/generations")
    last = (False, "No video endpoint")
    for path in paths:
        endpoint_url = _openai_versioned_path(url, path)
        payload = {"prompt": "a cat waving", "model": model} if model else {"prompt": "a cat waving"}
        if model:
            payload["model"] = model
        ok, msg = _probe_json_post(endpoint_url, headers, payload, label=f"videos:{path}:{model or 'default'}")
        if ok:
            return ok, msg
        last = (ok, msg)
        # 404 → try next path; auth errors stop early
        if "Auth failed" in (msg or "") or "Quota" in (msg or ""):
            return ok, msg
        if "not found" not in (msg or "").lower() and "404" not in (msg or ""):
            # non-404 hard-ish error still useful as result
            last = (ok, msg)
    return last


def probe_openai_audio(url: str, api_key: str, model: str = "") -> tuple:
    """Probe TTS (speech) and optionally transcriptions route presence."""
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    speech_url = _openai_versioned_path(url, "audio/speech")
    payload = {
        "model": model or "tts-1",
        "input": "hi",
        "voice": "alloy",
    }
    ok, msg = _probe_json_post(speech_url, headers, payload, label=f"audio/speech:{model or 'tts-1'}")
    if ok:
        return ok, msg
    # Fallback: transcriptions without file often 400 — still proves route
    tr_url = _openai_versioned_path(url, "audio/transcriptions")
    # multipart would be ideal; JSON 400/422 is enough for reachability
    ok2, msg2 = _probe_json_post(
        tr_url,
        headers,
        {"model": model or "whisper-1"},
        label=f"audio/transcriptions:{model or 'whisper-1'}",
    )
    if ok2:
        return ok2, msg2
    return ok, msg


def probe_openai_translations(url: str, api_key: str, model: str = "") -> tuple:
    """Probe audio translations endpoint (Whisper-style)."""
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    endpoint_url = _openai_versioned_path(url, "audio/translations")
    return _probe_json_post(
        endpoint_url,
        headers,
        {"model": model or "whisper-1"},
        label=f"audio/translations:{model or 'whisper-1'}",
    )


def probe_single_model_endpoint(endpoint: str, url: str, api_key: str, model: str) -> tuple:
    """Probe one concrete endpoint for one concrete model.

    Unlike the legacy ``check_type`` API this function never falls back to a
    different endpoint.  That distinction is important when a gateway
    exposes both OpenAI APIs and we need to persist a model×endpoint matrix.
    """
    endpoint = str(endpoint or "").strip().lower()
    if endpoint in ('openai_chat', 'openai_responses'):
        headers = text_wire_headers(endpoint, api_key, getattr(_extra_headers, 'provider', None), get_extra_headers())
        probe = _probe_chat_completions if endpoint == 'openai_chat' else _probe_responses
        return probe(url, headers, [model])
    if endpoint == "anthropic_messages":
        return probe_anthropic(url, api_key, [model])
    if endpoint == "gemini_generate":
        return probe_gemini(url, api_key, [model])
    if endpoint == "openai_images":
        return probe_openai_images(url, api_key, model)
    if endpoint == "openai_videos":
        return probe_openai_videos(url, api_key, model)
    if endpoint == "openai_audio":
        return probe_openai_audio(url, api_key, model)
    if endpoint == "openai_translations":
        return probe_openai_translations(url, api_key, model)
    return False, f"Unknown endpoint: {endpoint}"


# ── Model scanning ────────────────────────────────────────

# Drop only inventory noise that is never useful as a routed model.
_MODEL_SKIP_PREFIXES = (
    "text-embedding", "embed-", "davinci", "babbage", "curie", "ada",
    "code-", "moderations", "realtime",
)


def _is_inventory_model(model_id: str) -> bool:
    """Keep chat + media models; drop embeddings/moderation/legacy completions."""
    lower = str(model_id or "").lower()
    if not lower:
        return False
    if any(lower.startswith(p) for p in _MODEL_SKIP_PREFIXES):
        return False
    if lower.endswith("-embedding") or lower.endswith("-embed") or lower.endswith("-moderation"):
        return False
    return True


def _is_chat_model(model_id: str) -> bool:
    """Backward-compatible alias: inventory models (chat + media)."""
    return _is_inventory_model(model_id)


def _models_from_freeai_inventory(data, profile: dict):
    """Parse free.ai's ``{"models": [{id, type, self_hosted}]}`` inventory.

    The shape is not OpenAI's, so it would otherwise be reported as an invalid
    response and leave the vendor without any models. ``type`` is authoritative
    here — the same list carries image/video/tts/ocr entries, and only the types
    the wire profile routes are kept. Self-hosted models sort first so health
    checks stay inside the free daily allowance, and chat sorts before media so
    the primary path is what a caller sees first.
    """
    if not isinstance(data, dict):
        return None
    items = data.get("models")
    if not isinstance(items, list):
        return None
    wanted = tuple(profile.get("models_types") or ("chat",))
    buckets = []
    for item in items:
        if not isinstance(item, dict):
            continue
        model_id = str(item.get("id") or "").strip()
        if not model_id:
            continue
        kind = str(item.get("type") or "").strip().lower()
        if kind not in wanted:
            continue
        if not _is_inventory_model(model_id):
            continue
        buckets.append((wanted.index(kind), 0 if item.get("self_hosted") else 1, model_id))
    buckets.sort(key=lambda row: (row[0], row[1]))
    return [row[2] for row in buckets]


class _ScannedModels(list):
    """Keep the list-of-IDs contract and carry only this response's controls."""

    def __init__(self, rows, *, google=False):
        from core.model_efforts import declared_reasoning
        super().__init__()
        self.reasoning = {}
        for row in rows:
            if not isinstance(row, dict):
                continue
            mid = row.get('name' if google else 'id')
            if not isinstance(mid, str) or not mid:
                continue
            if google:
                mid = mid.removeprefix('models/')
            elif not _is_inventory_model(mid):
                continue
            self.append(mid)
            if controls := declared_reasoning(row):
                self.reasoning[mid] = controls


def _scan_models_openai(url: str, headers: dict) -> list[str]:
    _set_scan_status(False)
    root = normalize_api_url(url)
    # If URL already ends with a version path (e.g., /v3), use it directly
    if root.endswith(("/v1", "/v2", "/v3", "/v4")):
        models_url = root + "/models"
    else:
        models_url = root + "/v1/models"
    try:
        r = _new_session().get(models_url, headers=headers, timeout=get_probe_timeout())
        if r.status_code == 200:
            data = r.json()
            profile = wire_profile(url)
            if profile.get("models_shape") == "freeai":
                ids = _models_from_freeai_inventory(data, profile)
                if ids is not None:
                    _set_scan_status(True)
                    return ids
            raw = data.get("data", []) if isinstance(data, dict) else data
            if isinstance(raw, list):
                _set_scan_status(True)
                return _ScannedModels(raw)
            _set_scan_status(False, "HTTP 200 model inventory has invalid response shape")
        else:
            _set_scan_status(False, f"HTTP {r.status_code} on {models_url}: {(r.text or '')[:1000]}")
    except Exception as exc:
        _set_scan_status(False, f"{type(exc).__name__}: {exc}")
    return []


def _scan_models_anthropic(url: str, api_key: str) -> list[str]:
    """List models for Anthropic-compatible gateways.

    Some providers (e.g. Xiaomi Token Plan) expose Anthropic at ``.../anthropic``
    but only serve ``/v1/models`` on the host root with OpenAI-style listing.
    """
    headers_variants = [
        {
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
            "Content-Type": "application/json",
        },
        {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
    ]
    root = url.rstrip("/")
    candidates = []
    if root.endswith(("/v1", "/v2", "/v3", "/v4")):
        candidates.append(root + "/models")
    else:
        candidates.append(root + "/v1/models")
        candidates.append(root + "/models")
    # Strip trailing version once
    stripped = _strip_version_path(root)
    if stripped != root:
        candidates.append(stripped + "/v1/models")
        candidates.append(stripped + "/models")
    # Strip product path (.../anthropic, .../claude) → host root /v1/models
    product_root = stripped
    for suffix in ("/anthropic", "/claude"):
        if product_root.endswith(suffix):
            product_root = product_root[: -len(suffix)]
            break
    if product_root and product_root != stripped:
        candidates.append(product_root + "/v1/models")
        candidates.append(product_root + "/models")

    _set_scan_status(False)
    last_error = ""
    seen_urls = set()
    for models_url in candidates:
        if models_url in seen_urls:
            continue
        seen_urls.add(models_url)
        for headers in headers_variants:
            try:
                r = _new_session().get(models_url, headers=headers, timeout=get_probe_timeout())
                if r.status_code != 200:
                    last_error = f"HTTP {r.status_code} on {models_url}: {(r.text or '')[:1000]}"
                    continue
                data = r.json()
                raw = data.get("data", []) if isinstance(data, dict) else data
                if not isinstance(raw, list):
                    last_error = f"HTTP 200 model inventory has invalid response shape on {models_url}"
                    continue
                _set_scan_status(True)
                return _ScannedModels(raw)
            except Exception as exc:
                last_error = f"{type(exc).__name__}: {exc}"
                continue
    _set_scan_status(False, last_error or "Model inventory request returned no models")
    return []


def scan_models(check_type: str, url: str, api_key: str) -> list[str]:
    if check_type in ("openai_chat", "openai_chat_apikey"):
        headers = {"Content-Type": "application/json"}
        if check_type == "openai_chat_apikey":
            headers["api-key"] = api_key
        else:
            headers["Authorization"] = f"Bearer {api_key}"
        return _scan_models_openai(url, headers)
    if check_type == "anthropic":
        return _scan_models_anthropic(url, api_key)
    if check_type == "gemini":
        _set_scan_status(False)
        models_url = url.rstrip("/") + f"/models?key={api_key}"
        try:
            r = _new_session().get(models_url, timeout=get_probe_timeout())
            if r.status_code == 200:
                data = r.json()
                raw = data.get("models", []) if isinstance(data, dict) else data
                if isinstance(raw, list):
                    _set_scan_status(True)
                    return _ScannedModels(raw, google=True)
                _set_scan_status(False, "HTTP 200 model inventory has invalid response shape")
            else:
                _set_scan_status(False, f"HTTP {r.status_code} on {models_url}: {(r.text or '')[:1000]}")
        except Exception as exc:
            _set_scan_status(False, f"{type(exc).__name__}: {exc}")
        return []
    _set_scan_status(False, f"Unsupported model scan type: {check_type}")
    return []


def scan_models_with_status(check_type: str, url: str, api_key: str) -> tuple[list[str], str, bool]:
    """Return ``(models, raw_error, scan_ok)`` so callers can distinguish empty inventory
    from a failed model-list request and preserve the original network detail.
    """
    models = scan_models(check_type, url, api_key)
    ok, error = _get_scan_status()
    return models, error, ok


def pick_default_model(models: list[str]) -> str:
    for prefix in ("gpt-4o", "gpt-4", "claude-sonnet-4", "claude-3.5", "deepseek-chat",
                   "gemini-2.0", "qwen-turbo", "glm-4", "mimo-v2.5", "agnes-2.0"):
        for m in models:
            if m.startswith(prefix):
                return m
    return models[0] if models else ""

def check_vendor_availability(vendor: dict) -> dict:
    """Check whether a vendor's user-facing site is actually reachable.

    Prefers the check-in / login page (``checkin_url``) — the page the user
    actually opens — and falls back to the API base (``proxy_target`` /
    ``api_url``). Independent of API keys, check-in tokens or check-in links.

      - 2xx / 3xx with a normal body          -> reachable
      - 4xx / 5xx, or a 2xx response whose body is a proxy error page -> unreachable
      - timeout / DNS / conn                  -> unreachable (after retries)

    Transient TLS/connection failures (common when many hosts are probed at
    once through a local proxy/VPN) are retried so they do not become false
    "unreachable" verdicts. A definitive HTTP answer is never retried.
    """
    from datetime import datetime, timezone
    import time as _time
    import random as _random
    v = vendor or {}
    set_extra_headers(v.get("headers") or {})
    checkin_url = str(v.get("checkin_url") or "").strip()
    api_url = normalize_api_url(v.get("proxy_target") or v.get("api_url") or "")
    url = checkin_url or api_url
    res = {
        "reachable": None,
        "status_code": None,
        "latency_ms": None,
        "error": "",
        "checked_at": datetime.now(timezone.utc).isoformat(),
    }
    if not url:
        res["reachable"] = False
        res["error"] = "No API URL configured"
        return res

    base = url.rstrip("/")
    # When a check-in page is configured it is the authoritative target. For
    # API-only vendors, also try the model-list paths as a fallback.
    candidates = [base]
    if not checkin_url and api_url:
        candidates += [base + "/v1/models", base + "/models"]
    session = _new_session()
    last_err = ""
    attempts = 2

    for attempt in range(attempts):
        saw_transient = False
        for target in candidates:
            started = _time.time()
            try:
                r = session.get(target, timeout=get_probe_timeout(8), allow_redirects=True)
            except requests.exceptions.Timeout:
                last_err = "Timeout"
                saw_transient = True
                continue
            except requests.exceptions.SSLError:
                last_err = "SSL error"
                saw_transient = True
                continue
            except requests.exceptions.ConnectionError:
                last_err = "Connection failed / DNS"
                saw_transient = True
                continue
            except Exception as exc:  # noqa: BLE001
                last_err = str(exc)[:150]
                continue
            code = r.status_code
            res["status_code"] = code
            res["latency_ms"] = int((_time.time() - started) * 1000)
            if code >= 400:
                # Definitive HTTP answer (4xx/5xx): no point retrying.
                last_err = f"HTTP {code}"
                res["reachable"] = False
                res["error"] = last_err
                return res
            # 2xx/3xx: guard against error pages served with a success status
            err_page = _html_error_page(r)
            if err_page:
                last_err = err_page
                res["reachable"] = False
                res["error"] = last_err
                return res
            res["reachable"] = True
            res["error"] = ""
            return res
        # Every candidate failed with a transient network/TLS error: retry with
        # a fresh session and a little jittered backoff to ride out bursts.
        if not saw_transient or attempt + 1 >= attempts:
            break
        _time.sleep(0.4 * (attempt + 1) + _random.uniform(0, 0.3))
        try:
            # Drop the (possibly poisoned) pooled connection before retrying.
            if getattr(_session_local, "session", None) is not None:
                _session_local.session = None
        except Exception:
            pass
        session = _new_session()

    res["reachable"] = False
    res["error"] = last_err or "Unreachable"
    return res
