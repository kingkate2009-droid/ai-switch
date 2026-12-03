import json
import re
import base64
from typing import Optional
from urllib.parse import urlparse

from core.providers import get_provider, recognize_provider

URL_RE = re.compile(r"https?://[^\s\"'<>]+", re.IGNORECASE)
# API keys: sk-/tp- prefixes, UUIDs, or long tokens that may include _ and -
KEY_RE = re.compile(
    r"(?:sk-[a-zA-Z0-9_-]{16,}|tp-[a-zA-Z0-9_-]{16,}|"
    r"[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}|"
    r"(?<![A-Za-z0-9_+/=-])[A-Za-z0-9_-]{24,}(?![A-Za-z0-9_+/=-]))"
)
# Standard + URL-safe base64 alphabet
_BASE64_RE = re.compile(r"^[A-Za-z0-9+/_-]{16,}={0,2}$")
_BASE64_CHUNK_RE = re.compile(r"[A-Za-z0-9+/_-]{16,}={0,2}")
_NAME_ONLY_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9_ .-]{1,30}$")
# Labels: KEY: / API_KEY= / key(base64): / token（Base64）： / base64：
_KEY_LABEL_RE = re.compile(
    r"^(?:key|api[_-]?key|apikey|token|secret|bearer|base64|b64)"
    r"(?:\s*[\(\[][^)\]]*[\)\]])?"  # optional (base64) / [Base64]
    r"\s*[:=]\s*",
    re.IGNORECASE,
)
# URL field labels: baseurl: / base_url= / api_url：
_URL_LABEL_RE = re.compile(
    r"^(?:base[_-]?url|api[_-]?url|url|endpoint|host|server)"
    r"(?:\s*[\(\[][^)\]]*[\)\]])?"
    r"\s*[:=]\s*",
    re.IGNORECASE,
)


def _normalize_text(text: str) -> str:
    return text.replace("：", ":").replace("，", ",").replace("（", "(").replace("）", ")")


def _strip_field_label(value: str) -> str:
    """Remove leading field labels like key(base64): or baseurl: / base64：."""
    value = _normalize_text(value or "").strip()
    if not value:
        return value
    value = _KEY_LABEL_RE.sub("", value, count=1).strip()
    value = _URL_LABEL_RE.sub("", value, count=1).strip()
    return value


def _looks_like_api_key(value: str) -> bool:
    value = (value or "").strip()
    if not value or len(value) < 16:
        return False
    if URL_RE.search(value):
        return False
    # Reject labeled leftovers like key(base64):sk-... (label must be stripped first)
    if re.search(r"^[A-Za-z][A-Za-z0-9_-]{0,20}\s*[\(\[].*[:=]", value):
        return False
    if ":" in value and not value.startswith("sk-") and not value.startswith("tp-"):
        # allow only pure keys; labeled forms should already be stripped
        left = value.split(":", 1)[0]
        if re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,24}", left):
            return False
    if KEY_RE.fullmatch(value):
        return True
    if KEY_RE.search(value) and re.fullmatch(r"[A-Za-z0-9_+/=.-]{16,}", value):
        return True
    # g2a_xxx / xai-xxx style tokens
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{15,}", value):
        return True
    return False


def _has_known_key_prefix(text: str) -> bool:
    t = (text or "").strip()
    return bool(
        t.startswith("sk-")
        or t.startswith("tp-")
        or t.startswith("xai-")
        or t.startswith("g2a_")
        or t.startswith("Bearer ")
    )


def _is_already_key_or_url(text: str) -> bool:
    """True if text is already a usable API key or URL (do not base64-decode further)."""
    t = (text or "").strip()
    if not t:
        return False
    if URL_RE.search(t):
        return True
    # Only treat known-prefix secrets as final keys. Generic long alnum tokens
    # often ARE base64(sk-...) and must still be decoded.
    if _has_known_key_prefix(t):
        return True
    return False


def _try_base64_decode(text: str) -> str:
    """Try to decode Base64 / Base64URL string. Returns decoded string or original."""
    text = (text or "").strip()
    if not text or len(text) < 8:
        return text
    # Never re-decode plain keys / URLs (sk-... often matches base64 alphabet)
    if _is_already_key_or_url(text):
        return text
    # labeled forms: decode payload only (key: / base64: / api_key= ...)
    stripped = _strip_field_label(text)
    if stripped != text:
        decoded_payload = _try_base64_decode(stripped)
        if decoded_payload != stripped:
            return decoded_payload
        # labeled base64: still try raw payload as base64 even if "key-like"
        text = stripped

    # Allow whitespace-wrapped blobs
    compact = re.sub(r"\s+", "", text)
    if len(compact) < 16:
        return text
    if not _BASE64_RE.match(compact):
        return text

    candidates = [compact]
    # URL-safe -> standard
    if "-" in compact or "_" in compact:
        candidates.append(compact.replace("-", "+").replace("_", "/"))

    for raw in candidates:
        try:
            pad = (-len(raw)) % 4
            if pad:
                raw = raw + ("=" * pad)
            decoded_bytes = base64.b64decode(raw, validate=False)
            # utf-8 text only (strict) — garbage binary must not replace source
            try:
                decoded = decoded_bytes.decode("utf-8", errors="strict")
            except UnicodeDecodeError:
                continue

            decoded = decoded.strip()
            if not decoded or len(decoded) < 4:
                continue
            # Prefer decoded when it contains URL / key / JSON structure
            if (
                URL_RE.search(decoded)
                or _looks_like_api_key(decoded)
                or _has_known_key_prefix(decoded)
                or decoded.startswith("{")
                or decoded.startswith("[")
                or ("http://" in decoded or "https://" in decoded)
                or ("api_key" in decoded.lower() or "base_url" in decoded.lower())
            ):
                return decoded
            # printable fallback only if mostly alnum and length makes sense
            if decoded.isprintable() and 8 <= len(decoded) < 4000 and not decoded.isspace():
                alnum = sum(ch.isalnum() for ch in decoded)
                if alnum >= max(6, int(len(decoded) * 0.7)):
                    return decoded
        except Exception:
            continue
    return text


def _expand_base64_in_text(text: str) -> str:
    """Decode whole-text base64 and/or embedded base64 tokens before parsing."""
    text = (text or "").strip()
    if not text:
        return text

    # 1) Entire payload is base64 (single line or whitespace-wrapped)
    #    Skip multi-line labeled configs (baseurl: / key: ...)
    if "\n" not in text and not re.search(r"(?i)\b(?:base[_-]?url|api[_-]?url|key|token)\s*[:=]", text):
        whole = _try_base64_decode(text)
        if whole != text:
            return whole

    # 2) Replace base64-looking tokens in place (not whole keys/urls)
    def _repl(m: re.Match) -> str:
        token = m.group(0)
        if _is_already_key_or_url(token):
            return token
        decoded = _try_base64_decode(token)
        return decoded if decoded != token else token

    return _BASE64_CHUNK_RE.sub(_repl, text)


def _extract_key_candidates(text: str) -> list[str]:
    """Extract API key candidates from a line/snippet, decoding Base64 when needed."""
    clean_text = (text or "").strip()
    if not clean_text:
        return []

    # Strip labels: KEY: / API_KEY= / key(base64): / token：
    clean_text = _strip_field_label(clean_text)
    # Strip trailing annotations: (Base64) / [base64]
    clean_text = re.sub(r"\s*[\(\[][^)\]]*[Bb]ase64[^)\]]*[\)\]]\s*$", "", clean_text).strip()
    clean_text = re.sub(r"\s*\([^)]*\)\s*$", "", clean_text).strip()

    candidates: list[str] = []
    seen = set()

    def _add(val: str) -> None:
        val = (val or "").strip().strip("\"'`")
        if not val or val in seen:
            return
        # peel residual labels once more (e.g. after inline base64 expand)
        stripped = _strip_field_label(val)
        if stripped != val:
            _add(stripped)
            return
        # If value is a whole line with URL+key, pull keys out of it
        if URL_RE.search(val) and (" " in val or "\t" in val or "\n" in val or ":" in val):
            for m in KEY_RE.findall(val):
                _add(m)
            for part in re.split(r"[\s,;]+", val):
                if part and not URL_RE.search(part):
                    _add(part)
            return
        if not _looks_like_api_key(val):
            # still try KEY_RE extraction from messy strings
            for m in KEY_RE.findall(val):
                if m != val:
                    _add(m)
            return
        # Prefer decoded form over raw base64 blob
        if _BASE64_RE.match(val):
            decoded = _try_base64_decode(val)
            if decoded != val:
                if _looks_like_api_key(decoded):
                    if decoded not in seen:
                        seen.add(decoded)
                        candidates.append(decoded)
                    return
                # decoded multi-field line
                if URL_RE.search(decoded) or " " in decoded:
                    _add(decoded)
                    return
        seen.add(val)
        candidates.append(val)

    # Whole line as one token (common: KEY:xxxx or pure base64)
    if clean_text and " " not in clean_text and "\t" not in clean_text and "\n" not in clean_text:
        decoded_whole = _try_base64_decode(clean_text)
        _add(decoded_whole)
        if decoded_whole != clean_text:
            _add(clean_text)

    for word in re.split(r"[\s,;]+", clean_text):
        word = word.strip().strip("\"'`")
        if not word:
            continue
        word = _strip_field_label(word)
        decoded = _try_base64_decode(word)
        _add(decoded)
        if decoded != word:
            _add(word)

    # Fallback regex scan on decoded text
    words = []
    for word in re.split(r"[\s,;]+", clean_text):
        words.append(_try_base64_decode(_strip_field_label(word)))
    decoded_text = " ".join(words)
    for m in KEY_RE.findall(decoded_text):
        _add(m)

    return candidates


def _find_api_keys(text: str) -> list[str]:
    """Find API keys in text, with Base64 auto-decode."""
    return _extract_key_candidates(text)


def _find_urls(text: str) -> list[str]:
    """Find URLs in text, with Base64 auto-decode."""
    # peel baseurl: / api_url= labels so URL_RE can match cleanly
    raw = _strip_field_label(text or "")
    expanded = _expand_base64_in_text(raw)
    words = re.split(r"[\s,;]+", expanded)
    decoded_parts = []
    for word in words:
        w = _strip_field_label(word)
        decoded_parts.append(_try_base64_decode(w))
    decoded_text = " ".join(decoded_parts)
    # also scan expanded full text
    urls = URL_RE.findall(decoded_text) + URL_RE.findall(expanded) + URL_RE.findall(raw)
    # unique preserve order
    seen = set()
    out = []
    for u in urls:
        u = u.rstrip("/").rstrip("\",'")
        if u not in seen:
            seen.add(u)
            out.append(u)
    return out


def _make_key_name(key: str) -> str:
    suffix = key[-4:] if len(key) >= 4 else key
    return f"key-{suffix}"


def _guess_provider_from_url(url: str) -> str:
    matched = recognize_provider(url)
    if matched:
        return matched["id"]
    host = re.sub(r"^https?://", "", url).split("/")[0].split(":", 1)[0]
    name = re.sub(r"[^a-zA-Z0-9]+", "-", host).strip("-")
    return name or "provider"


def _vendor_name_from_url(url: str, *, match_existing: bool = True) -> tuple[str, bool]:
    """Generate vendor name from URL. Returns (name, matched_existing)."""
    matched_existing = False
    if url and match_existing:
        try:
            from core.data import find_vendor_by_url
            existing = find_vendor_by_url(url)
            if existing:
                matched_existing = True
        except Exception:
            pass
    try:
        p = urlparse(url)
        host = (p.hostname or "").rstrip(".").lower()
    except Exception:
        p = None
        host = re.sub(r"^https?://", "", url).split("/")[0].split(":", 1)[0].lower()
    if not host:
        return "provider", matched_existing
    port = p.port if p is not None else None
    if re.match(r"^\d+\.\d+\.\d+\.\d+$", host):
        return (f"{host}:{port}" if port else host), matched_existing
    # Use the complete hostname so similarly named gateways remain distinct:
    # https://aaa.xxx.com/v1 -> aaa-xxx-com.
    name = re.sub(r"[^a-zA-Z0-9]+", "-", host).strip("-") or "provider"
    if port:
        name = f"{name}-{port}"
    return name, matched_existing


def smart_vendor_name_from_url(url: str) -> str:
    """Return the canonical URL-derived name used by smart import."""
    return _vendor_name_from_url(url, match_existing=False)[0]


def _is_provider_name(line: str) -> bool:
    stripped = line.strip()
    if not stripped or len(stripped) > 40:
        return False
    if _find_urls(stripped) or _find_api_keys(stripped):
        return False
    return bool(_NAME_ONLY_RE.match(stripped))


def _try_parse_json(text: str) -> Optional[list[dict]]:
    """Try to parse input as JSON. Returns list of entry dicts or None."""
    text = text.strip()
    # If base64 JSON, decode first
    decoded = _try_base64_decode(text)
    if decoded != text and (decoded.startswith("{") or decoded.startswith("[")):
        text = decoded
    if not (text.startswith("{") or text.startswith("[")):
        return None
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return None

    items = data if isinstance(data, list) else [data]

    # Try to derive provider from a common prefix across items
    common_type = None
    for item in items:
        if isinstance(item, dict) and item.get("_type"):
            t = str(item["_type"])
            if "_channel_conn" in t:
                common_type = t.split("_channel_conn")[0]

    entries = []
    for item in items:
        if not isinstance(item, dict):
            continue
        url = item.get("url") or item.get("api_url") or item.get("base_url") or item.get("baseURL") or ""
        key = (
            item.get("key")
            or item.get("api_key")
            or item.get("apiKey")
            or item.get("apikey")
            or item.get("token")
            or item.get("secret")
            or ""
        )
        if not url and not key:
            # Try nested objects
            for v in item.values():
                if isinstance(v, dict):
                    url = url or v.get("url") or v.get("api_url") or v.get("base_url") or v.get("baseURL") or ""
                    key = key or v.get("key") or v.get("api_key") or v.get("apiKey") or v.get("token") or ""
        # decode base64 fields if needed
        if key:
            key = _try_base64_decode(str(key))
            if not _looks_like_api_key(key):
                # maybe still nested text
                keys = _find_api_keys(str(key))
                if keys:
                    key = keys[0]
        if url:
            url = _try_base64_decode(str(url))
            urls = _find_urls(str(url))
            if urls:
                url = urls[0]
        if url or key:
            provider = item.get("provider") or item.get("model") or common_type or (
                _guess_provider_from_url(url) if url else "unknown"
            )
            ep = (item.get("endpoint_type") or item.get("endpoint") or "openai").lower()
            if ep not in ("openai", "openai_chat", "openai_responses", "anthropic"):
                low = (url or "").lower()
                ep = "anthropic" if ("/anthropic" in low or "api.anthropic.com" in low) else "openai"
            vendor_name = item.get("vendor") or item.get("vendor_name") or item.get("name") or ""
            # if "name" looks like key name and vendor empty, don't use as vendor
            if vendor_name and key and vendor_name == key:
                vendor_name = ""
            vname_from_url, matched = _vendor_name_from_url(url) if url else ("", False)
            entries.append({
                "provider": str(provider),
                "vendor_name": vendor_name or vname_from_url,
                "name": _make_key_name(key) if key else "(need key)",
                "api_url": url.rstrip("/") if url else "",
                "api_key": key,
                "endpoint_type": ep,
                "_matched_existing": matched,
            })
    return entries if entries else None


def _parse_labeled_records(text: str) -> Optional[list[dict]]:
    """Parse repeated protocol/url/api_key records without cross-product pairing."""
    lines = _normalize_text(text or "").splitlines()
    records = []
    current = {}

    def flush() -> None:
        if current.get("url") or current.get("key"):
            records.append(dict(current))
        current.clear()

    for line in lines:
        raw = line.strip()
        if not raw:
            continue
        low = raw.lower()
        if low.startswith("protocol") and current:
            flush()
        if low.startswith("protocol"):
            current["protocol"] = raw.split("=", 1)[1].strip() if "=" in raw else raw.split(":", 1)[-1].strip()
            continue
        if low.startswith(("url=", "url:", "base_url=", "baseurl=" , "api_url=")):
            current["url"] = raw.split("=", 1)[1].strip() if "=" in raw else raw.split(":", 1)[1].strip()
            continue
        if low.startswith(("api_key=", "api-key=", "key=", "token=")):
            current["key"] = raw.split("=", 1)[1].strip() if "=" in raw else raw.split(":", 1)[1].strip()
            continue
    flush()
    if not records or not any(r.get("url") and r.get("key") for r in records):
        return None

    entries = []
    for record in records:
        url = _find_urls(record.get("url") or "")
        key = _find_api_keys(record.get("key") or "")
        if not url:
            candidate = str(record.get("url") or "").strip()
            if candidate:
                url = [candidate]
        if not key:
            candidate = str(record.get("key") or "").strip()
            if _looks_like_api_key(candidate):
                key = [candidate]
        for api_url in url[:1]:
            for api_key in key[:1]:
                vendor_name, matched = _vendor_name_from_url(api_url)
                # Respect protocol field (OpenAI/Anthropic/Gemini...) — some providers
                # serve chat models at a non-default endpoint type even when the URL
                # itself doesn't contain the protocol hint.
                raw_proto = (record.get("protocol") or "").strip()
                if raw_proto.lower().startswith("anthropic"):
                    ep = "anthropic"
                elif raw_proto.lower().replace(' ', '_') in ('openai_chat', 'openai_responses'):
                    ep = raw_proto.lower().replace(' ', '_')
                elif raw_proto.lower().startswith("openai"):
                    ep = "openai"
                else:
                    ep = "anthropic" if "/anthropic" in api_url.lower() or "api.anthropic.com" in api_url.lower() else "openai"
                vendor_name, matched = _vendor_name_from_url(api_url)
                entries.append({
                    "provider": _guess_provider_from_url(api_url),
                    "vendor_name": vendor_name,
                    "name": _make_key_name(api_key),
                    "api_url": api_url.rstrip("/"),
                    "api_key": api_key,
                    "endpoint_type": ep,
                    "_matched_existing": matched,
                })
    return entries or None


def parse_batch_text(text: str) -> list[dict]:
    text = _normalize_text(text or "")
    # Expand whole-input / embedded base64 before any parsing
    expanded = _expand_base64_in_text(text)
    if expanded != text:
        text = expanded

    labeled_entries = _parse_labeled_records(text)
    if labeled_entries is not None:
        return _dedupe_entries(labeled_entries)

    # Try JSON parsing first
    json_entries = _try_parse_json(text)
    if json_entries is not None:
        return _dedupe_entries(json_entries)

    lines = text.strip().split("\n")
    # Preserve the ORDER of keys and URLs so each key pairs with its neighbouring
    # URL. A pasted list is a sequence of records where each record is either
    # "URL then key" or "key then URL". The old code cross-joined every key with
    # every URL, which fabricated unrelated vendor/key combinations (a Cartesian
    # product) whenever several providers were pasted together.
    tokens: list[tuple] = []  # ("url", url, provider, endpoint_type) | ("key", key)
    pending_name = ""
    pending_endpoint_type = "openai"

    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or stripped.startswith("//"):
            continue

        # Check for endpoint type directive
        lower_stripped = stripped.lower()
        if lower_stripped.startswith("endpoint:"):
            ep_type = lower_stripped.split(":", 1)[1].strip()
            if ep_type in ("openai", "openai_chat", "openai_responses", "anthropic"):
                pending_endpoint_type = ep_type
            continue

        # peel baseurl:/key(base64): labels, then decode base64 payloads
        labeled = _strip_field_label(stripped)
        decoded_line = _try_base64_decode(labeled)
        work = decoded_line if decoded_line != labeled else labeled

        found_urls = _find_urls(work) or _find_urls(stripped)
        found_keys = _find_api_keys(stripped) or _find_api_keys(work)

        if not found_urls and not found_keys:
            if _is_provider_name(work):
                pending_name = work
            continue

        # provider token before the URL on the same line, e.g. "openai https://… sk-…"
        prov_override = ""
        head = work.split()
        if head and not head[0].startswith("http") and _NAME_ONLY_RE.match(head[0]) \
                and not URL_RE.search(head[0]) and not _looks_like_api_key(head[0]):
            prov_override = re.sub(r"[^a-zA-Z0-9_-]", "", head[0].lower())

        for u in found_urls:
            prov = prov_override or _guess_provider_from_url(u)
            if pending_name:
                prov = re.sub(r"[^a-zA-Z0-9_-]", "", pending_name.split()[0].lower())
                pending_name = ""
            tokens.append(("url", u, prov, pending_endpoint_type))
        # a single line may contain both URL and key: both tokens are appended in
        # order, so adjacency pairing below pairs them together.
        for k in found_keys:
            tokens.append(("key", k))
        if found_urls:
            pending_endpoint_type = "openai"
        pending_name = ""

    if not tokens:
        return []

    def _make_entry(url: str, prov: str, ep_type: str, key: str) -> dict:
        ep = ep_type
        if ep == "openai" and ("/anthropic" in url.lower() or "api.anthropic.com" in url.lower()):
            ep = "anthropic"
        if url:
            vname, matched = _vendor_name_from_url(url)
        else:
            vname, matched = "Unknown", False
        return {
            "provider": prov or "unknown",
            "vendor_name": vname,
            "name": _make_key_name(key) if key else "(need key)",
            "api_url": url.rstrip("/") if url else "",
            "api_key": key,
            "endpoint_type": ep,
            "_matched_existing": matched,
        }

    entries: list[dict] = []
    used_url_idx: set[int] = set()
    active_url = None          # most recent URL token (tuple)
    active_url_idx = -1
    i = 0
    n = len(tokens)
    while i < n:
        tok = tokens[i]
        if tok[0] == "url":
            active_url = tok
            active_url_idx = i
            i += 1
            continue

        # A key whose NEXT token is a URL belongs to that following URL
        # ("sk-… \\n URL: https://…"). This is what makes multi-provider
        # pastes pair correctly instead of cross-joining.
        if i + 1 < n and tokens[i + 1][0] == "url":
            url_tok = tokens[i + 1]
            entries.append(_make_entry(url_tok[1], url_tok[2], url_tok[3], tok[1]))
            used_url_idx.add(i + 1)
            active_url = url_tok
            active_url_idx = i + 1
            i += 2
            continue

        # Otherwise the key falls under the most recent URL still in effect
        # (e.g. one "URL:" line followed by several keys for that endpoint).
        if active_url is not None:
            entries.append(_make_entry(active_url[1], active_url[2], active_url[3], tok[1]))
            used_url_idx.add(active_url_idx)
        else:
            entries.append(_make_entry("", "unknown", "openai", tok[1]))
        i += 1

    # URLs that never received a key still surface as "(need key)" rows.
    for idx, tok in enumerate(tokens):
        if tok[0] == "url" and idx not in used_url_idx:
            entries.append(_make_entry(tok[1], tok[2], tok[3], ""))

    return _dedupe_entries(entries)


def _dedupe_entries(entries: list[dict]) -> list[dict]:
    seen = set()
    deduped = []
    for e in entries:
        dedup_key = (e.get("api_url") or "", e.get("api_key") or "")
        if dedup_key not in seen:
            seen.add(dedup_key)
            deduped.append(e)
    return deduped
