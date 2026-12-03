#!/usr/bin/env python3
"""Build a no-network provider compatibility validation plan.

This command describes future real-provider calls. It never loads application
state, reads credentials, opens a socket, or sends a request.
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.providers import (  # noqa: E402
    PROVIDERS,
    _anthropic_messages_url,
    _responses_url,
    get_provider,
    normalize_api_url,
    wire_path,
)

OPERATIONS = (
    "chat",
    "stream",
    "responses",
    "messages",
    "gemini",
    "tools",
    "image",
    "video",
    "audio",
    "translation",
)

REQUEST_ESTIMATES = {
    "chat": 1,
    "stream": 1,
    "responses": 1,
    "messages": 1,
    "gemini": 1,
    "tools": 1,
    "image": 1,
    # One creation request plus two example status/content requests. The real
    # number depends on the upstream task duration.
    "video": 3,
    "audio": 1,
    "translation": 1,
}

MEDIA_OPERATIONS = {"image", "video", "audio", "translation"}


def _provider_choices() -> str:
    return ", ".join(p["id"] for p in PROVIDERS)


def _route(base_url: str, operation: str, model: str) -> str:
    base = normalize_api_url(base_url).rstrip("/")
    if operation in {"chat", "stream", "tools"}:
        path = wire_path(base_url, "chat/completions")
        return f"{base}/{path}" if base.endswith(("/v1", "/v2", "/v3", "/v4")) else f"{base}/v1/{path}"
    if operation == "responses":
        return _responses_url(base)
    if operation == "messages":
        return _anthropic_messages_url(base)
    if operation == "gemini":
        return f"{base}/models/{model}:generateContent"
    paths = {
        "image": "images/generations",
        "video": "videos",
        "audio": "audio/speech",
        "translation": "audio/translations",
    }
    path = wire_path(base_url, paths[operation])
    return f"{base}/{path}" if base.endswith(("/v1", "/v2", "/v3", "/v4")) else f"{base}/v1/{path}"


def _auth(check_type: str, operation: str) -> dict:
    if check_type == "gemini" or operation == "gemini":
        return {"mode": "query", "header": "x-goog-api-key", "value_in_plan": False}
    if check_type == "anthropic" or operation == "messages":
        return {"mode": "header", "header": "x-api-key", "value_in_plan": False}
    if check_type == "openai_chat_apikey":
        return {"mode": "header", "header": "api-key", "value_in_plan": False}
    return {"mode": "header", "header": "Authorization", "scheme": "Bearer", "value_in_plan": False}


def _evidence(operation: str) -> dict:
    return {
        "operation": operation,
        "status": "unverified",
        "http_status": None,
        "response_shape": None,
        "requested_model": None,
        "returned_model": None,
        "finish_reason": None,
        "usage": None,
        "request_id": None,
        "error_class": None,
        "error_detail_redacted": None,
        "started_at": None,
        "duration_ms": None,
    }


def build_plan(provider_id: str, model: str, operations: list[str], base_url: str | None = None) -> dict:
    provider = get_provider(provider_id)
    if provider is None:
        raise ValueError(f"unknown provider {provider_id!r}; choose one of: {_provider_choices()}")
    model = str(model or "").strip()
    if not model:
        raise ValueError("model is required")
    if not operations:
        raise ValueError("at least one operation is required")
    unknown = [op for op in operations if op not in OPERATIONS]
    if unknown:
        raise ValueError(f"unknown operation(s): {', '.join(unknown)}")
    operations = list(dict.fromkeys(operations))
    base = str(base_url or provider["base_url"]).strip()
    estimate = sum(REQUEST_ESTIMATES[op] for op in operations)
    return {
        "format": "ai-switch-provider-validation-plan",
        "version": 1,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "real_execution": False,
        "network_requests_made": 0,
        "provider": {
            "id": provider["id"],
            "name": provider["name"],
            "check_type": provider["check_type"],
            "base_url": base,
            "custom_base_url": base != provider["base_url"],
        },
        "model": model,
        "operations": [
            {
                "name": operation,
                "expected_route": _route(base, operation, model),
                "auth": _auth(provider["check_type"], operation),
                "estimated_requests": REQUEST_ESTIMATES[operation],
                "requires_cost_confirmation": operation in MEDIA_OPERATIONS,
                "notes": (
                    "Use one short, non-sensitive prompt; do not retry a video creation request after an ambiguous timeout."
                    if operation == "video"
                    else "Record response shape and usage without storing prompt, credentials, raw headers, or raw error body."
                ),
            }
            for operation in operations
        ],
        "estimated_requests": estimate,
        "cost_confirmation_required": bool(MEDIA_OPERATIONS.intersection(operations)),
        "evidence_template": [_evidence(operation) for operation in operations],
    }


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--provider", required=True, help=f"Provider preset ({_provider_choices()})")
    parser.add_argument("--model", required=True, help="Exact authorized model ID")
    parser.add_argument(
        "--operations",
        default="chat,stream",
        help="Comma-separated operations: " + ", ".join(OPERATIONS),
    )
    parser.add_argument("--base-url", help="Optional custom base URL; no request is made")
    parser.add_argument("--output", type=Path, help="Write JSON plan to this path instead of stdout")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    operations = [part.strip().lower() for part in args.operations.split(",") if part.strip()]
    try:
        plan = build_plan(args.provider, args.model, operations, args.base_url)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    encoded = json.dumps(plan, ensure_ascii=False, indent=2) + "\n"
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(encoded, encoding="utf-8")
    else:
        print(encoded, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
