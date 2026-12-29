"""Model-level API endpoint capabilities.

Historically ai-switch stored one ``endpoint_type`` on a vendor.  That is a
useful backwards-compatible hint, but it is not an accurate description of a
key: a gateway can expose Chat Completions and Responses at the same time and
different models behind the same key can expose different APIs.

This module deliberately contains no persistence code.  The capability map is
stored on each key by :mod:`core.data`, while the rules for interpreting it
live here so health checks and backend adapters cannot drift apart.
"""
from __future__ import annotations

import time
import re
from datetime import datetime, timezone, timedelta
from typing import Iterable

from core.providers import wire_profile


OPENAI_CHAT = "openai_chat"
OPENAI_RESPONSES = "openai_responses"
ANTHROPIC_MESSAGES = "anthropic_messages"
GEMINI_GENERATE = "gemini_generate"
OPENAI_IMAGES = "openai_images"
OPENAI_VIDEOS = "openai_videos"
OPENAI_AUDIO = "openai_audio"
OPENAI_TRANSLATIONS = "openai_translations"

# Text / chat family (coding-tool backends only consume these)
CHAT_ENDPOINTS = (
    OPENAI_CHAT,
    OPENAI_RESPONSES,
    ANTHROPIC_MESSAGES,
    GEMINI_GENERATE,
)

# Non-text generation / media family (downstream proxy + catalog)
MEDIA_ENDPOINTS = (
    OPENAI_IMAGES,
    OPENAI_VIDEOS,
    OPENAI_AUDIO,
    OPENAI_TRANSLATIONS,
)

EXTENSION_BUCKETS = {'openai_embeddings':'embedding', 'tavily_search':'search', 'deepgram_listen':'transcription'}
ALL_ENDPOINTS = CHAT_ENDPOINTS + MEDIA_ENDPOINTS + tuple(EXTENSION_BUCKETS)

# Coarse downstream protocol buckets (virtual key allow-list)
DOWNSTREAM_ENDPOINT_TYPES = (
    "openai",
    "anthropic",
    "image",
    "video",
    "audio",
    "translation",
    *EXTENSION_BUCKETS.values(),
)

# Map fine-grained capability ids → downstream allow-list values
ENDPOINT_TO_DOWNSTREAM = {
    **EXTENSION_BUCKETS,
    OPENAI_CHAT: "openai",
    OPENAI_RESPONSES: "openai",
    ANTHROPIC_MESSAGES: "anthropic",
    GEMINI_GENERATE: "openai",
    OPENAI_IMAGES: "image",
    OPENAI_VIDEOS: "video",
    OPENAI_AUDIO: "audio",
    OPENAI_TRANSLATIONS: "translation",
}

# A successful probe is evidence, not a permanent capability declaration.
# Backends fail closed once that evidence is old, until the next health run.
MODEL_HEALTH_TTL_SECONDS = 24 * 60 * 60

# Short-lived cache for settings.health_check_enabled (see
# health_monitoring_enabled). Sync consults it once per key.
_MONITOR_STATE = {"at": 0.0, "value": False}

ENDPOINT_LABELS = {
    'openai_embeddings':'OpenAI Embeddings (/v1/embeddings)', 'tavily_search':'Tavily Search (/search)',
    'deepgram_listen':'Deepgram prerecorded audio (/v1/listen)',
    OPENAI_CHAT: "OpenAI Chat Completions (/v1/chat/completions)",
    OPENAI_RESPONSES: "OpenAI Responses (/v1/responses)",
    ANTHROPIC_MESSAGES: "Anthropic Messages (/v1/messages)",
    GEMINI_GENERATE: "Gemini generateContent",
    OPENAI_IMAGES: "OpenAI Images (/v1/images/generations)",
    OPENAI_VIDEOS: "OpenAI Videos (/v1/videos)",
    OPENAI_AUDIO: "OpenAI Audio (/v1/audio/*)",
    OPENAI_TRANSLATIONS: "OpenAI Translations (/v1/audio/translations)",
}

ENDPOINT_SHORT_LABELS = {
    'openai_embeddings':'Embeddings', 'tavily_search':'Search', 'deepgram_listen':'Transcription',
    OPENAI_CHAT: "Chat",
    OPENAI_RESPONSES: "Responses",
    ANTHROPIC_MESSAGES: "Messages",
    GEMINI_GENERATE: "Gemini",
    OPENAI_IMAGES: "Image",
    OPENAI_VIDEOS: "Video",
    OPENAI_AUDIO: "Audio",
    OPENAI_TRANSLATIONS: "Translation",
}

_ALIASES = {
    "openai": (OPENAI_CHAT, OPENAI_RESPONSES),
    "openai_chat": (OPENAI_CHAT,),
    "chat": (OPENAI_CHAT,),
    "chat_completions": (OPENAI_CHAT,),
    "openai_responses": (OPENAI_RESPONSES,),
    "responses": (OPENAI_RESPONSES,),
    "codex": (OPENAI_RESPONSES,),
    "anthropic": (ANTHROPIC_MESSAGES,),
    "anthropic_messages": (ANTHROPIC_MESSAGES,),
    "claude": (ANTHROPIC_MESSAGES,),
    "messages": (ANTHROPIC_MESSAGES,),
    "google": (GEMINI_GENERATE,),
    "gemini": (GEMINI_GENERATE,),
    "gemini_generate": (GEMINI_GENERATE,),
    "image": (OPENAI_IMAGES,),
    "images": (OPENAI_IMAGES,),
    "openai_images": (OPENAI_IMAGES,),
    "dalle": (OPENAI_IMAGES,),
    "video": (OPENAI_VIDEOS,),
    "videos": (OPENAI_VIDEOS,),
    "openai_videos": (OPENAI_VIDEOS,),
    "audio": (OPENAI_AUDIO,),
    "tts": (OPENAI_AUDIO,),
    "stt": (OPENAI_AUDIO,),
    "speech": (OPENAI_AUDIO,),
    "openai_audio": (OPENAI_AUDIO,),
    "translation": (OPENAI_TRANSLATIONS,),
    "translations": (OPENAI_TRANSLATIONS,),
    "openai_translations": (OPENAI_TRANSLATIONS,),
    "whisper": (OPENAI_AUDIO, OPENAI_TRANSLATIONS),
}

# ``None`` means the backend can represent either OpenAI API style (the
# adapter still chooses one per model).  A tuple is an explicit capability.
# Coding backends stay chat-only so media models never sync into them.
BACKEND_ENDPOINTS = {
    # User-confirmed import capabilities, not automatic config writers.
    "cherry-studio": (OPENAI_CHAT, OPENAI_RESPONSES, ANTHROPIC_MESSAGES),
    "cindy": (OPENAI_CHAT, OPENAI_RESPONSES, ANTHROPIC_MESSAGES),
    "codex-cli": (OPENAI_RESPONSES,),
    "claude-code": (ANTHROPIC_MESSAGES,),
    "cline": (OPENAI_CHAT, ANTHROPIC_MESSAGES),
    "continue": (OPENAI_CHAT, ANTHROPIC_MESSAGES),
    "continue-dev": (OPENAI_CHAT, ANTHROPIC_MESSAGES),
    "opencode": CHAT_ENDPOINTS,
    "openclaw": CHAT_ENDPOINTS,
    "kimi-code": (OPENAI_CHAT, OPENAI_RESPONSES),
    "trae-work": (OPENAI_CHAT, ANTHROPIC_MESSAGES),
    "aider": (OPENAI_CHAT,),
    "goose": (OPENAI_CHAT,),
    "hermes": (OPENAI_CHAT,),
    "qwencode": (OPENAI_CHAT, OPENAI_RESPONSES),
    "workbuddy": (OPENAI_CHAT, OPENAI_RESPONSES),
    "pi-cli": (OPENAI_CHAT, OPENAI_RESPONSES, ANTHROPIC_MESSAGES),
    "factory-droid": (OPENAI_CHAT, OPENAI_RESPONSES, ANTHROPIC_MESSAGES),
    "kilo": (OPENAI_CHAT, OPENAI_RESPONSES, ANTHROPIC_MESSAGES),
    "crush": (OPENAI_CHAT, OPENAI_RESPONSES, ANTHROPIC_MESSAGES),
    "oh-my-pi": (OPENAI_CHAT, OPENAI_RESPONSES, ANTHROPIC_MESSAGES),
    "deepseek-harness": (OPENAI_CHAT, OPENAI_RESPONSES, ANTHROPIC_MESSAGES),
    "deepseek-tui": (OPENAI_CHAT,),
    "copilot-cli": (OPENAI_CHAT, ANTHROPIC_MESSAGES, GEMINI_GENERATE),
    "grok-cli": (OPENAI_CHAT,),
    "antigravity": (GEMINI_GENERATE,),
    "zcode": (OPENAI_CHAT,),
    # Native login/token stores, not configurable OpenAI wire clients.
    "cursor-cli": (),
    "devin": (),
}

# Preference is intentionally conservative.  Responses is preferred by Codex,
# Chat Completions by most OpenAI-compatible clients, and Messages by Claude.
BACKEND_PREFERENCES = {
    "codex-cli": (OPENAI_RESPONSES, OPENAI_CHAT),
    "claude-code": (ANTHROPIC_MESSAGES,),
    "openclaw": (OPENAI_CHAT, ANTHROPIC_MESSAGES, GEMINI_GENERATE),
    "opencode": (OPENAI_CHAT, ANTHROPIC_MESSAGES),
    "kimi-code": (OPENAI_CHAT,),
    "trae-work": (OPENAI_CHAT, ANTHROPIC_MESSAGES),
}

# Model-id keywords → preferred non-chat endpoints (ordered).
_IMAGE_HINTS = (
    "dall-e", "dalle", "gpt-image", "imagen", "stable-diffusion", "sdxl",
    "flux", "midjourney", "image-gen", "image_gen", "text-to-image", "t2i",
    "imagine", "cogview", "kolors", "playground-v", "ideogram", "seedream",
    "qwen-image", "z-image", "recraft", "hidream", "jimeng-image",
)
_VIDEO_HINTS = (
    "sora", "runway", "kling", "luma", "pika", "veo", "minimax-video",
    "text-to-video", "t2v", "video-gen", "video_gen", "hailuo", "vidu",
    "wanx-video", "cogvideo", "seedance", "hunyuan-video", "jimeng-video",
    "wan2", "wan-2",
)
_AUDIO_HINTS = (
    "tts", "speech", "whisper", "asr", "transcri", "audio", "voice",
    "sonic", "melody", "realtime", "fish-speech", "cosyvoice",
)
_TRANSLATION_HINTS = (
    "translat", "whisper",
)


def normalize_endpoint(value: str) -> str:
    """Return a canonical endpoint id, or an empty string for unknown input."""
    value = str(value or "").strip().lower()
    if value in ALL_ENDPOINTS:
        return value
    vals = _ALIASES.get(value) or ()
    return vals[0] if len(vals) == 1 else ""


def pinned_openai_endpoint(vendor: dict) -> str:
    """Generic 'openai' is auto; a specific OpenAI wire format is binding."""
    endpoint = normalize_endpoint(vendor.get('endpoint_type'))
    return endpoint if endpoint in (OPENAI_CHAT, OPENAI_RESPONSES) else ''


def expand_endpoint_values(values: Iterable[str] | str | None) -> list[str]:
    """Expand legacy values (``openai`` becomes chat + responses)."""
    if isinstance(values, str):
        values = [values]
    out: list[str] = []
    seen = set()
    for value in values or ():
        raw = str(value or "").strip().lower()
        expanded = _ALIASES.get(raw) or ((raw,) if raw in ALL_ENDPOINTS else ())
        for endpoint in expanded:
            if endpoint not in seen:
                seen.add(endpoint)
                out.append(endpoint)
    return out


def audio_model_task(model_id: str) -> str:
    """Infer a speech task, not an API contract or successful generation.

    Generic audio, music, voice effects and realtime sessions are not file TTS
    or transcription. Keep this directional so Whisper never becomes a voice.
    """
    name = str(model_id or '').strip().lower().split('/')[-1]
    audio_context = any(hint in name for hint in (
        'audio', 'speech', 'voice', 'asr', 'stt', 'transcri', 'tts', 'whisper', 'voxtral',
    )) or re.match(r'gpt-(?:(?:4o(?:-mini)?|mini)-)?(?:realtime|live)(?:$|[-_.:])', name)
    if audio_context and re.search(r'(?:^|[-_.:])(?:realtime|live|stream)(?:$|[-_.:\d])', name):
        return 'realtime'
    if 'whisper' in name and 'translat' in name:
        return ''  # Preserve the separate audio/translations operation.
    if (re.search(r'(?:^|[-_.:])(?:asr|stt|transcri\w*)(?:$|[-_.:\d])', name)
            or re.match(r'whisper(?:$|[-_.:\d])', name)
            or name.startswith('sensevoice') or 'speech-to-text' in name):
        return 'transcribe'
    if (re.search(r'(?:^|[-_.:])tts(?:$|[-_.:\d])', name)
            or name.startswith(('melotts', 'indextts', 'chattts', 'cosyvoice',
                                'fish-speech', 'voxcpm', 'orpheus'))
            or 'text-to-speech' in name):
        return 'speak'
    if (re.match(r'gpt-(?:4o(?:-mini)?-audio|audio)(?:$|[-_.:])', name)
            or (name.startswith(('stepaudio-', 'step-audio-')) and name.endswith('-chat'))):
        return 'listen'
    return ''


def model_modality(model_id: str) -> str:
    """Heuristic modality for a model id: chat|image|video|audio|translation|other."""
    lower = str(model_id or "").strip().lower()
    if not lower:
        return "other"
    if audio_model_task(lower) in ('speak', 'transcribe', 'realtime'):
        return "audio"
    # Chat-first overrides: audio-named chat models (stepaudio-*-chat) stay chat
    if lower.endswith(("-chat", "-instruct", "-turbo")) and not any(
        k in lower for k in ("tts", "whisper", "dall-e", "dalle", "sora", "image-gen", "t2i", "t2v")
    ):
        # still allow pure media prefixes below; only soft-names hit this
        if "realtime" not in lower and "-asr" not in lower and "transcri" not in lower:
            if any(h in lower for h in ("audio", "voice", "speech")):
                return "chat"
    # Explicit path-style prefixes first
    if any(lower.startswith(p) for p in ("dall-e", "dalle", "gpt-image", "imagen")):
        return "image"
    if any(lower.startswith(p) for p in ("sora", "veo")):
        return "video"
    if any(lower.startswith(p) for p in ("tts-", "whisper")):
        if "translat" in lower:
            return "translation"
        return "audio"
    # Keyword anywhere (prefer more specific)
    if (any(h in lower for h in _VIDEO_HINTS if h != "kling")
            or re.search(r"(?:^|[/\s_:.-])kling(?:$|[\d\s_:.-])", lower)
            or "-video" in lower or lower.startswith("video-") or "-t2v" in lower):
        return "video"
    if any(h in lower for h in _IMAGE_HINTS) or "-image" in lower or lower.startswith("image-") or "-t2i" in lower:
        return "image"
    if any(h in lower for h in _TRANSLATION_HINTS) and "whisper" in lower and "translat" in lower:
        return "translation"
    if any(h in lower for h in _AUDIO_HINTS) or "-audio" in lower or "-tts" in lower or "-asr" in lower:
        return "audio"
    if "translat" in lower:
        return "translation"
    # Skip pure embedding/moderation from "chat" label
    if any(lower.startswith(p) for p in ("text-embedding", "embed-", "moderations")):
        return "other"
    if lower.endswith(("-embedding", "-embed", "-moderation")):
        return "other"
    return "chat"


def _model_inventory_entry(key: dict | None, model_id: str) -> dict:
    """Return the raw inventory metadata for one model, if it exists."""
    if not isinstance(key, dict):
        return {}
    wanted = str(model_id or "").strip()
    metadata = key.get("model_metadata")
    if isinstance(metadata, dict) and isinstance(metadata.get(wanted), dict):
        return dict(metadata[wanted])
    for item in key.get("models") or ():
        if not isinstance(item, dict):
            continue
        item_id = str(item.get("id") or item.get("name") or item.get("model") or "").strip()
        if item_id == wanted:
            return item
    return {}


def _normalise_modalities(value) -> list[str]:
    if isinstance(value, dict):
        value = value.get("input") or value.get("output") or value.get("modalities")
    if isinstance(value, str):
        value = value.replace(";", ",").split(",")
    if not isinstance(value, (list, tuple, set)):
        return []
    aliases = {
        "txt": "text", "image_url": "image", "images": "image",
        "picture": "image", "video_url": "video", "videos": "video",
        "sound": "audio", "speech": "audio", "file": "document",
        "pdf": "document", "document": "document", "documents": "document",
    }
    out = []
    for item in value:
        name = str(item or "").strip().lower()
        name = aliases.get(name, name)
        if name in ("text", "image", "video", "audio", "document") and name not in out:
            out.append(name)
    return out


def _declared_bool(entry: dict, names: tuple[str, ...]):
    """Read a boolean declaration while preserving an unknown value."""
    for name in names:
        if name in entry and isinstance(entry[name], bool):
            return entry[name], "metadata"
    capabilities = entry.get("capabilities")
    if isinstance(capabilities, dict):
        for name in names:
            if name in capabilities and isinstance(capabilities[name], bool):
                return capabilities[name], "metadata"
    return None, "unknown"


def _declared_number(entry: dict, names: tuple[str, ...]):
    for name in names:
        value = entry.get(name)
        if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
            return value, "metadata"
    for container_name in ("limits", "capabilities"):
        container = entry.get(container_name)
        if not isinstance(container, dict):
            continue
        for name in names:
            value = container.get(name)
            if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
                return value, "metadata"
    return None, "unknown"


def _capability_value(supported, source: str) -> dict:
    return {"supported": supported, "source": source}


def model_capability_record(vendor: dict | None, key: dict | None, model_id: str) -> dict:
    """Build the canonical, source-aware capability record for one model.

    This is deliberately a read-only compatibility layer.  Provider inventory
    metadata is authoritative when present; model-name classification is only
    an inference; endpoint checks are evidence for the protocol endpoint and
    do not silently promote unrelated features such as tools or JSON output.
    Old string model inventories and old endpoint capability maps therefore
    continue to work without migration.
    """
    mid = str(model_id or "").strip()
    entry = _model_inventory_entry(key, mid)
    modality = model_modality(mid)
    audio_task = audio_model_task(mid)
    declared_input = _normalise_modalities(entry.get("input_modalities"))
    if not declared_input and isinstance(entry.get("modalities"), dict):
        declared_input = _normalise_modalities(entry["modalities"].get("input"))
    declared_output = _normalise_modalities(entry.get("output_modalities"))
    if not declared_output and isinstance(entry.get("modalities"), dict):
        declared_output = _normalise_modalities(entry["modalities"].get("output"))

    sources = set()
    if declared_input or declared_output:
        sources.add("metadata")
    if isinstance(entry.get("vision"), bool):
        image_input = bool(entry["vision"])
        image_source = "metadata"
    elif declared_input:
        image_input = "image" in declared_input
        image_source = "metadata"
    elif modality == "chat" and (
        any(token in mid.lower().split("/")[-1] for token in ("vision", "-vl", "vl-", "internvl", "llava", "pixtral"))
        or mid.lower().split("/")[-1].startswith((
            "gpt-4o", "gpt-4.1", "gpt-5", "o1", "o3", "o4",
            "claude-3", "claude-sonnet", "claude-opus", "claude-haiku",
            "gemini-1.5", "gemini-2", "gemini-3",
        ))
    ):
        image_input, image_source = True, "family"
    else:
        image_input, image_source = False, "inference"
    if image_source in ("metadata", "family"):
        sources.add(image_source)

    state = model_state(key or {}, mid)
    checks = state.get("checks") if isinstance(state.get("checks"), dict) else {}
    checked_at = state.get("checked_at") or ""
    verified_endpoints = [
        str(endpoint) for endpoint, check in checks.items()
        if isinstance(check, dict)
        and check.get("healthy") is True
        and _fresh_checked_at(check.get("checked_at") or checked_at)
    ]
    if verified_endpoints:
        sources.add("endpoint_probe")

    tools, tools_source = _declared_bool(entry, ("tools", "tool_calling", "supports_tools", "function_calling"))
    structured, structured_source = _declared_bool(
        entry, ("structured_output", "structured_outputs", "json_mode", "supports_json_mode")
    )
    streaming, streaming_source = _declared_bool(entry, ("streaming", "supports_streaming"))
    if streaming is None and any(endpoint in CHAT_ENDPOINTS for endpoint in verified_endpoints):
        streaming, streaming_source = True, "endpoint_probe"
    for source in (tools_source, structured_source, streaming_source):
        if source != "unknown":
            sources.add(source)

    context_window, context_source = _declared_number(
        entry, ("context_window", "context_length", "max_context_tokens", "context_tokens")
    )
    max_output, output_source = _declared_number(
        entry, ("max_output_tokens", "max_completion_tokens", "output_token_limit", "max_tokens")
    )
    if context_source != "unknown":
        sources.add(context_source)
    if output_source != "unknown":
        sources.add(output_source)

    input_modalities = list(declared_input)
    if not input_modalities:
        input_modalities = {
            'speak': ['text'], 'transcribe': ['audio'], 'listen': ['text', 'audio'],
        }.get(audio_task, ["text"] if modality in ("chat", "image", "video", "audio", "translation") else [])
        if image_input and "image" not in input_modalities:
            input_modalities.append("image")
    output_modalities = list(declared_output)
    if not output_modalities:
        output_modalities = {'transcribe': ['text'], 'listen': ['text']}.get(audio_task) or {
            "image": ["image"], "video": ["video"], "audio": ["audio"],
        }.get(modality, ["text"] if modality == "chat" else [])

    inferred_media = {
        "image_generation": modality == "image",
        "video_generation": modality == "video",
        "audio_generation": modality == "audio" and audio_task not in ('transcribe', 'listen'),
        "translation": modality == "translation",
    }
    record = {
        "schema_version": 1,
        "model": mid,
        "modality": modality,
        "inputs": {
            "text": _capability_value("text" in input_modalities, "metadata" if declared_input else "inference"),
            "image": _capability_value(image_input, image_source),
            "video": _capability_value("video" in input_modalities, "metadata" if declared_input else "inference"),
            "audio": _capability_value("audio" in input_modalities, "metadata" if declared_input else "inference"),
            "document": _capability_value("document" in input_modalities, "metadata" if declared_input else "inference"),
        },
        "outputs": {
            name: _capability_value(name in output_modalities, "metadata" if declared_output else "inference")
            for name in ("text", "image", "video", "audio")
        },
        "features": {
            "tool_calling": _capability_value(tools, tools_source),
            "structured_output": _capability_value(structured, structured_source),
            "streaming": _capability_value(streaming, streaming_source),
            **{name: _capability_value(value, "inference") for name, value in inferred_media.items()},
        },
        "limits": {
            "context_window": {"value": context_window, "source": context_source},
            "max_output_tokens": {"value": max_output, "source": output_source},
        },
        "endpoints": {
            "classified": list(expand_endpoint_values(state.get("classified") or classify_model_endpoints(vendor, mid))),
            "detected": list(expand_endpoint_values(state.get("detected") or [])),
            "verified": verified_endpoints,
            "checked_at": checked_at,
        },
        "evidence": {
            "sources": sorted(sources),
            "status": "verified" if verified_endpoints else ("declared" if "metadata" in sources else "inferred"),
        },
    }
    ext = (vendor or {}).get('endpoint_type')
    if ext in EXTENSION_BUCKETS:
        operation = EXTENSION_BUCKETS[ext]
        input_type, output_type = {'embedding': ('text', 'vector'), 'search': ('text', 'search_results'),
                                   'transcription': ('audio', 'text')}[operation]
        record.update(modality=operation, evidence={'status': 'declared', 'sources': ['vendor_contract']})
        record['inputs'] = {name: _capability_value(name == input_type, 'vendor_contract') for name in record['inputs']}
        record['outputs'] = {name: _capability_value(name == output_type, 'vendor_contract') for name in (*record['outputs'], output_type)}
        record['features'] = {name: _capability_value(name == operation, 'vendor_contract') for name in (*record['features'], operation)}
        record['endpoints'] = dict(classified=[ext], detected=[], verified=[], checked_at='')
    return record


def request_capability_match(
    capability: dict,
    *,
    inputs: Iterable[str] | None = None,
    outputs: Iterable[str] | None = None,
    features: Iterable[str] | None = None,
) -> dict:
    """Explain whether a request's requirements match a model.

    Unknown declarations remain unknown.  Callers can choose whether to ask
    for confirmation or reject such a route; this helper never treats an
    unverified capability as a successful match.
    """
    missing = []
    unknown = []
    for group, required in (("inputs", inputs), ("outputs", outputs), ("features", features)):
        values = capability.get(group) if isinstance(capability, dict) else {}
        for name in required or ():
            item = values.get(str(name)) if isinstance(values, dict) else None
            if not isinstance(item, dict) or item.get("supported") is None:
                unknown.append(f"{group}.{name}")
            elif item.get("supported") is not True:
                missing.append(f"{group}.{name}")
            elif item.get("source") in ("family", "inference"):
                # Name and modality heuristics are useful for display, but an
                # explicit request must not silently consume a route without
                # provider metadata or a dedicated capability probe.
                unknown.append(f"{group}.{name}")
    return {"matches": not missing and not unknown, "missing": missing, "unknown": unknown}


def request_requirements(body: dict | None) -> dict:
    """Infer only explicit request requirements for capability routing.

    An ordinary text request has no optional requirements.  This keeps legacy
    routes unchanged while preventing a tool, structured-output, or media
    request from silently landing on a model whose support is unknown.
    """
    body = body if isinstance(body, dict) else {}
    # Text is the legacy/default request baseline. Only optional media inputs
    # become a routing constraint; otherwise old string inventories remain
    # eligible for ordinary chat and tool requests with explicit metadata.
    inputs = set()
    features = set()
    outputs = set()

    if body.get("tools") or body.get("functions"):
        features.add("tool_calling")
    response_format = body.get("response_format")
    if isinstance(response_format, dict) and response_format.get("type") in ("json_object", "json_schema"):
        features.add("structured_output")
    config = body.get("generationConfig") or {}
    output_text = body.get("text") or {}
    if isinstance(config, dict) and (config.get("responseMimeType") == "application/json" or config.get("responseSchema") or config.get("responseJsonSchema")):
        features.add("structured_output")
    if isinstance(output_text, dict) and isinstance(output_text.get("format"), dict) and output_text["format"].get("type") in ("json_object", "json_schema"):
        features.add("structured_output")

    def walk(value):
        if isinstance(value, dict):
            kind = str(value.get("type") or "").lower()
            if kind in ("tool_use", "tool_result", "function_call", "function_call_output") or value.get("tool_calls") or "functionCall" in value or "functionResponse" in value:
                features.add("tool_calling")
            for field in ("inlineData", "fileData"):
                data = value.get(field)
                if isinstance(data, dict):
                    mime = str(data.get("mimeType") or "").lower()
                    inputs.add("image" if mime.startswith("image/") else "audio" if mime.startswith("audio/") else "video" if mime.startswith("video/") else "document")
            if kind in ("image_url", "input_image", "image") or "image_url" in value:
                inputs.add("image")
            if kind in ("video", "input_video", "video_url") or "video_url" in value:
                inputs.add("video")
            if kind in ("audio", "input_audio", "audio_url") or "audio_url" in value:
                inputs.add("audio")
            if kind in ("file", "input_file", "document") or "file_id" in value:
                inputs.add("document")
            for child in value.values():
                walk(child)
        elif isinstance(value, list):
            for child in value:
                walk(child)
        elif isinstance(value, str) and value.lower().startswith("data:image/"):
            inputs.add("image")

    walk(body.get("messages"))
    walk(body.get("input"))
    walk(body.get("contents"))
    walk(body.get("system"))
    walk(body.get("systemInstruction"))
    return {"inputs": sorted(inputs), "outputs": sorted(outputs), "features": sorted(features)}


def modality_endpoints(modality: str) -> list[str]:
    """Default endpoint set for a modality (OpenAI-compatible gateways)."""
    m = str(modality or "chat").lower()
    if m == "image":
        return [OPENAI_IMAGES]
    if m == "video":
        return [OPENAI_VIDEOS]
    if m == "audio":
        return [OPENAI_AUDIO, OPENAI_TRANSLATIONS]
    if m == "translation":
        return [OPENAI_TRANSLATIONS, OPENAI_AUDIO]
    if m == "other":
        return []
    return []


def classify_model_endpoints(vendor: dict | None, model_id: str) -> list[str]:
    """Heuristic endpoint classes for a model (no network).

    Used by the catalog filter so every inventory model has at least one
    endpoint tag even before a live probe.  Media ids map to media APIs;
    chat ids inherit the vendor's chat protocol family.
    """
    mid = str(model_id or "").strip()
    if not mid:
        return []
    extension = (vendor or {}).get('endpoint_type')
    if extension in EXTENSION_BUCKETS:
        return [extension]
    modality = model_modality(mid)
    media = modality_endpoints(modality)
    if media:
        return list(media)
    if modality == "other":
        return []
    vendor = vendor or {}
    return list(_chat_candidates_for_vendor(vendor))


def _chat_candidates_for_vendor(vendor: dict) -> list[str]:
    provider = str(vendor.get("provider") or "").strip().lower()
    endpoint_type = str(vendor.get("endpoint_type") or "").strip().lower()
    url = str(vendor.get("proxy_target") or vendor.get("api_url") or "").lower()
    # Providers that implement *only* chat completions: free.ai answers 404 on
    # /v1/responses and /v1/messages, so no other family may be advertised
    # regardless of the endpoint_type the vendor happens to carry. Matched by
    # host too, because a hand-made "custom" vendor pointed at the same API
    # must behave the same way as the preset.
    if provider in {"freeai"} or wire_profile(url).get("chat_only"):
        return [] if pinned_openai_endpoint(vendor) == OPENAI_RESPONSES else [OPENAI_CHAT]
    if pinned := pinned_openai_endpoint(vendor):
        return [pinned]
    if (
        endpoint_type in {"anthropic", "claude", "anthropic_messages"}
        or
        provider in {"anthropic", "claude"}
        or "anthropic" in provider
        or "claude" in provider
        or "api.anthropic.com" in url
        or "/anthropic" in url
        or "/claude" in url
    ):
        return [ANTHROPIC_MESSAGES]
    if endpoint_type in {"google", "gemini", "gemini_generate"} or provider in {"google", "gemini", "google-gemini"} or "generativelanguage.googleapis.com" in url:
        return [GEMINI_GENERATE]
    if endpoint_type == "openai":
        return [OPENAI_CHAT, OPENAI_RESPONSES]

    # Known OpenAI-compatible providers get the two OpenAI API styles.  A
    # genuinely custom gateway has no reliable family hint, so probe Messages
    # as well; the successful model×endpoint result, rather than the old
    # vendor-level field, decides what is eventually synced.
    known_openai = {
        "openai", "deepseek", "openrouter", "groq", "together", "xai",
        "mistral", "cohere", "moonshot", "kimi-code", "zai", "minimax",
        "alibaba", "volcengine", "volcengine-ark", "fireworks", "stepfun", "deepinfra",
        "cerebras", "novita", "venice", "zeroone", "ollama", "qianfan",
    }
    # free.ai was handled at the top of this function (chat-completions only).
    if provider in known_openai:
        return [OPENAI_CHAT, OPENAI_RESPONSES]
    return [OPENAI_CHAT, OPENAI_RESPONSES, ANTHROPIC_MESSAGES]


def endpoint_candidates(vendor: dict, model_id: str = "") -> list[str]:
    """Return endpoint candidates for a vendor (and optional model), ordered by preference.

    When ``model_id`` looks like a media model, only the matching media endpoints
    are returned so health runs stay cheap.  Chat models keep the historical
    chat/protocol matrix.  With no model id, return chat candidates plus all
    media endpoints (used for coarse vendor-level UI lists).
    """
    if vendor.get('endpoint_type') in EXTENSION_BUCKETS:
        return [vendor['endpoint_type']]
    chat = _chat_candidates_for_vendor(vendor)
    mid = str(model_id or "").strip()
    if not mid:
        # Vendor-level: chat family + media (UI may list all known types)
        out = list(chat)
        for ep in MEDIA_ENDPOINTS:
            if ep not in out:
                out.append(ep)
        return out

    modality = model_modality(mid)
    media = modality_endpoints(modality)
    if media:
        # Media models: only probe media APIs (plus chat if id is ambiguous)
        return list(media)
    if modality == "other":
        return []
    return list(chat)


def model_state(key: dict, model_id: str) -> dict:
    mapping = key.get("endpoint_capabilities")
    if not isinstance(mapping, dict):
        return {}
    state = mapping.get(str(model_id))
    return dict(state) if isinstance(state, dict) else {}


def reset_health_monitoring_cache() -> None:
    """Force the next :func:`health_monitoring_enabled` call to re-read settings."""
    _MONITOR_STATE["at"] = 0.0


def health_monitoring_enabled() -> bool:
    """Global health-monitoring switch (``settings.health_check_enabled``).

    Cached for a few seconds: sync asks this once per key per adapter.
    """
    now = time.monotonic()
    if now - _MONITOR_STATE["at"] < 5.0:
        return _MONITOR_STATE["value"]
    value = False
    try:
        from core.data import get_settings
        value = bool((get_settings() or {}).get("health_check_enabled"))
    except Exception:
        value = False
    _MONITOR_STATE["value"] = value
    _MONITOR_STATE["at"] = now
    return value


def key_health_ignored(vendor_id: str, key_id: str) -> bool:
    """Whether health verdicts must not gate this key.

    True when nothing is maintaining verdicts (global monitoring off) or when
    the user explicitly asked for this key to be synced right now.
    """
    if not health_monitoring_enabled():
        return True
    try:
        from backends.base import is_forced_key
        return is_forced_key(str(vendor_id), str(key_id))
    except Exception:
        return False


def key_force_synced(vendor_id: str, key_id: str) -> bool:
    """Whether the user explicitly asked to push this key right now."""
    try:
        from backends.base import is_forced_key
        return is_forced_key(str(vendor_id), str(key_id))
    except Exception:
        return False


def _fresh_checked_at(value: str, *, now: datetime = None,
                      max_age_seconds: float | None = MODEL_HEALTH_TTL_SECONDS) -> bool:
    """Whether a probe timestamp is within the freshness window.

    ``max_age_seconds=None`` means "any recorded timestamp counts": used by
    explicit user-triggered pushes, where the newest available verdict is
    better than silently dropping a key because no probe ran in the last day.
    """
    try:
        raw = str(value or "").strip()
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        checked = datetime.fromisoformat(raw)
        if checked.tzinfo is None:
            checked = checked.replace(tzinfo=timezone.utc)
        if max_age_seconds is None:
            return True
        now = now or datetime.now(timezone.utc)
        return now - checked <= timedelta(seconds=max_age_seconds)
    except (TypeError, ValueError):
        return False


def model_is_verified_usable(key: dict, model_id: str,
                             *, max_age_seconds: float | None = MODEL_HEALTH_TTL_SECONDS) -> bool:
    """Whether a model has a recent successful model and endpoint probe."""
    mid = str(model_id or "").strip()
    if not mid or key.get("enabled") is False or mid in set(key.get("disabled_models") or []):
        return False
    health = (key.get("model_health") or {}).get(mid) or {}
    if health.get("healthy") is not True or not _fresh_checked_at(health.get("checked_at"), max_age_seconds=max_age_seconds):
        return False
    state = model_state(key, mid)
    if not state or not _fresh_checked_at(state.get("checked_at"), max_age_seconds=max_age_seconds):
        return False
    mode = str(state.get("mode") or "auto").lower()
    endpoints = expand_endpoint_values(state.get("selected") if mode == "manual" else state.get("detected"))
    checks = state.get("checks") or {}
    return any(
        checks.get(endpoint, {}).get("healthy") is True
        and _fresh_checked_at(checks.get(endpoint, {}).get("checked_at"), max_age_seconds=max_age_seconds)
        for endpoint in endpoints
    )


def _model_explicitly_failed(key: dict, model_id: str) -> bool:
    """True when a recent probe recorded this model as unhealthy."""
    mid = str(model_id or "").strip()
    if not mid:
        return True
    if mid in set(key.get("disabled_models") or []):
        return True
    health = (key.get("model_health") or {}).get(mid) or {}
    if health.get("healthy") is False and _fresh_checked_at(health.get("checked_at")):
        return True
    return False


def effective_model_endpoints(vendor: dict, key: dict, model_id: str, *, verified_only: bool = False) -> list[str]:
    """Resolve the endpoints that may be used for one model.

    Priority:
    1. Manual selection (even if empty)
    2. Fresh successful probe (detected)
    3. Fallback for inventory models on an enabled key: classified tags or
       vendor/model candidates — so backend sync is not limited to the 1–2
       models key-health happened to probe.

    Explicitly failed / disabled models still return no endpoints, *unless* no
    health verdict is being maintained for this key at all: global health
    monitoring is off, or the user just clicked sync on this key. A failed probe
    from an abandoned monitoring run must not keep the key out of engine configs
    forever.

    ``disabled_models`` is ignored only for etc explicit push (force): that flag
    is where health checks park failed models, and a forced sync is the user
    saying "write what was scanned anyway".
    """
    mid = str(model_id or "").strip()
    if not mid or key.get("enabled") is False:
        return []

    vendor_id = str((vendor or {}).get("id") or "")
    key_id = str(key.get("id") or "")
    forced = key_force_synced(vendor_id, key_id)
    skip_health = bool(key.get("skip_health_monitoring"))
    # ``disabled_models`` is where health checks park failed models. An explicit
    # push or a key that opted out of monitoring must not inherit those verdicts.
    if not forced and not skip_health and mid in set(key.get("disabled_models") or []):
        return []

    candidates = endpoint_candidates(vendor, mid)
    pinned = pinned_openai_endpoint(vendor or {})

    def permitted(values):
        # Inventory may predate a vendor edit. Keep media and explicit model
        # restrictions, but never re-enable a conflicting text wire format.
        ext = (vendor or {}).get('endpoint_type')
        if ext in EXTENSION_BUCKETS:
            return [ext] if ext in expand_endpoint_values(values) else []
        return [ep for ep in expand_endpoint_values(values) if ep not in EXTENSION_BUCKETS and
                (not pinned or ep not in CHAT_ENDPOINTS or (ep == pinned and ep in candidates))]
    state = model_state(key, mid)
    mode = str(state.get("mode") or "auto").lower()

    if verified_only:
        # A quality check needs a successful probe for the exact wire format
        # it will use. Sync heuristics and monitoring preferences do not qualify.
        if not model_is_verified_usable(key, mid):
            return []
        checks = state.get("checks") or {}
        return [ep for ep in permitted(state.get("selected" if mode == "manual" else "detected"))
                if checks.get(ep, {}).get("healthy") is True
                and _fresh_checked_at(checks[ep].get("checked_at"))]

    if mode == "manual":
        # Manual empty selection is intentional
        return permitted(state.get("selected"))

    if (vendor or {}).get('endpoint_type') in EXTENSION_BUCKETS:
        return candidates  # explicit provider contract, never an inferred chat endpoint

    ignore_health = bool(key.get("skip_health_monitoring")) or key_health_ignored(
        str((vendor or {}).get("id") or ""), str(key.get("id") or "")
    )
    if not ignore_health:
        # Fresh probe wins
        if model_is_verified_usable(key, mid):
            detected = expand_endpoint_values(state.get("detected"))
            if detected:
                return permitted(detected)

        # Recent explicit failure → do not invent endpoints
        if _model_explicitly_failed(key, mid) and not model_is_verified_usable(key, mid):
            return []

    # Fallback: classified tags from inventory classification, then heuristics
    classified = expand_endpoint_values(state.get("classified") or [])
    if classified:
        # 'classified' is only a heuristic. Reclassify a text model against
        # the current setting instead of treating a prior guess as evidence.
        if pinned and all(ep in CHAT_ENDPOINTS for ep in classified):
            return candidates
        return permitted(classified)
    guessed = classify_model_endpoints(vendor, mid)
    if guessed:
        return list(guessed)
    return [x for x in endpoint_candidates(vendor, mid) if x in CHAT_ENDPOINTS or x in MEDIA_ENDPOINTS]


def choose_backend_endpoint(backend_name: str, endpoints: Iterable[str]) -> str:
    available = set(expand_endpoint_values(endpoints))
    supported = BACKEND_ENDPOINTS.get(backend_name)
    if supported:
        available.intersection_update(supported)
    for endpoint in BACKEND_PREFERENCES.get(backend_name, CHAT_ENDPOINTS):
        if endpoint in available:
            return endpoint
    for endpoint in CHAT_ENDPOINTS:
        if endpoint in available:
            return endpoint
    return ""


def model_supports_backend(vendor: dict, key: dict, model_id: str, backend_name: str) -> bool:
    return bool(selected_model_endpoint(vendor, key, model_id, backend_name))


def filter_models_for_backend(vendor: dict, key: dict, model_ids: Iterable[str], backend_name: str) -> list[str]:
    """Filter model ids and retain one selected endpoint per model."""
    out = []
    for model_id in model_ids or ():
        mid = str(model_id or "").strip()
        if mid and model_supports_backend(vendor, key, mid, backend_name):
            out.append(mid)
    return out


def selected_model_endpoint(vendor: dict, key: dict, model_id: str, backend_name: str) -> str:
    available = effective_model_endpoints(vendor, key, model_id)
    if pinned := pinned_openai_endpoint(vendor):
        if pinned not in BACKEND_ENDPOINTS.get(backend_name, ()):
            return ''
        available = [ep for ep in available if ep == pinned]
    return choose_backend_endpoint(backend_name, available)


def capability_record(*, detected: list[str], checks: dict, mode: str = "auto", selected=None) -> dict:
    return {
        "mode": "manual" if mode == "manual" else "auto",
        "detected": list(detected or []),
        "selected": list(selected or []),
        "checks": dict(checks or {}),
        "checked_at": datetime.now(timezone.utc).isoformat(),
    }


def catalog_endpoint_options() -> list[dict]:
    """Stable list for UI filters: id + short/long labels."""
    return [
        {"id": ep, "label": ENDPOINT_SHORT_LABELS.get(ep, ep), "description": ENDPOINT_LABELS.get(ep, ep)}
        for ep in ALL_ENDPOINTS
    ]


def downstream_types_for_endpoints(endpoints: Iterable[str]) -> list[str]:
    out, seen = [], set()
    for ep in expand_endpoint_values(endpoints):
        bucket = ENDPOINT_TO_DOWNSTREAM.get(ep) or ""
        if bucket and bucket not in seen:
            seen.add(bucket)
            out.append(bucket)
    return out
