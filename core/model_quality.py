"""Versioned diagnostic evaluation with per-sample evidence."""
from __future__ import annotations

import re
import json
import time
import math
import requests
from urllib3.exceptions import ReadTimeoutError
from datetime import datetime, timezone

from core.data import get_vendor, get_vendors, list_model_ids, update_model_quality_score, vendor_headers
from core.endpoints import effective_model_endpoints, model_is_verified_usable
from core.pricing import get_model_price
from core.providers import (
    _anthropic_messages_url,
    _new_session,
    _requires_agentic_request,
    _responses_url,
    get_probe_timeout,
    official_vendor_info,
    set_extra_headers,
    get_extra_headers,
    normalize_api_url,
    wire_path,
)
from core.quality_benchmarks import BENCHMARK_VERSION, CATEGORIES, benchmark_catalog, grade, select_cases, suite_id


MAX_OUTPUT_TOKENS = 1024
QUALITY_REQUEST_TIMEOUT_SECONDS = 60
QUALITY_MAX_RESPONSE_BYTES = 2 * 1024 * 1024


def _read_quality_response(response, deadline):
    """Bound the body even if a gateway keeps trickling bytes forever."""
    chunks = bytearray()
    try:
        # A large chunk can wait forever on a trickling upstream. Small chunks
        # let us check the total deadline independently of the read-idle timeout.
        for chunk in response.iter_content(chunk_size=1):
            if time.monotonic() >= deadline:
                raise QualityRequestError('timeout')
            chunks.extend(chunk)
            if len(chunks) > QUALITY_MAX_RESPONSE_BYTES:
                raise QualityRequestError('response_too_large')
        response._content = bytes(chunks)
        response._content_consumed = True
        return response
    except requests.ConnectionError as exc:
        # requests.iter_content wraps urllib3 body read timeouts in ConnectionError.
        # Inspect the typed cause, never text (which can contain URLs or secrets).
        if any(isinstance(arg, ReadTimeoutError) for arg in exc.args):
            raise QualityRequestError('timeout') from exc
        raise
    finally:
        response.close()


class QualityRequestError(RuntimeError):
    def __init__(self, kind, status=None, attempts=1):
        self.kind = kind
        self.status = status
        self.attempts = attempts
        # Never persist an upstream error body: it may echo auth headers.
        super().__init__(kind + (f" (HTTP {status})" if status else ""))


def _extract_text(data: dict, endpoint: str) -> str:
    if endpoint == "openai_chat":
        value = ((data.get("choices") or [{}])[0].get("message") or {}).get("content")
        if isinstance(value, list):
            return "".join(str(x.get("text") or "") for x in value if isinstance(x, dict))
        return str(value or "")
    if endpoint == "anthropic_messages":
        return "".join(
            str(block.get("text") or "")
            for block in (data.get("content") or [])
            if isinstance(block, dict) and block.get("type") == "text"
        )
    # Responses API non-streaming shape.
    if data.get("output_text"):
        return str(data.get("output_text"))
    parts = []
    for item in data.get("output") or []:
        for block in item.get("content") or [] if isinstance(item, dict) else []:
            if isinstance(block, dict) and block.get("text"):
                parts.append(str(block["text"]))
    return "".join(parts)


def _response_fingerprint(data: dict, headers) -> dict:
    """Collect provider-returned diagnostics; none of these authenticate the model."""
    header_names = ("server", "via", "x-request-id", "request-id", "x-provider",
                    "x-gateway", "x-served-by", "anthropic-version")
    selected_headers = {}
    for name in header_names:
        value = headers.get(name)
        if value:
            selected_headers[name] = str(value)[:256]
    return {
        "system_fingerprint": str(data.get("system_fingerprint") or "")[:256],
        "response_id": str(data.get("id") or "")[:256],
        "service_tier": str(data.get("service_tier") or "")[:128],
        "headers": selected_headers,
    }


def _request_text(endpoint: str, api_url: str, api_key: str, model: str, prompt: str) -> dict:
    headers = {"Content-Type": "application/json"}
    api_url = normalize_api_url(api_url)
    if endpoint == "anthropic_messages":
        url = _anthropic_messages_url(api_url)
        headers.update({"x-api-key": api_key, "anthropic-version": "2023-06-01"})
        payload = {
            "model": model,
            "max_tokens": MAX_OUTPUT_TOKENS,
            "temperature": 0,
            "messages": [{"role": "user", "content": prompt}],
        }
    elif endpoint == "openai_responses":
        url = _responses_url(api_url)
        headers["Authorization"] = f"Bearer {api_key}"
        payload = {"model": model, "input": prompt, "max_output_tokens": MAX_OUTPUT_TOKENS, "stream": False}
    else:
        base = normalize_api_url(api_url).rstrip("/")
        path = wire_path(api_url, "chat/completions")
        url = base + "/" + path if base.endswith(("/v1", "/v2", "/v3", "/v4")) else base + "/v1/" + path
        headers["Authorization"] = f"Bearer {api_key}"
        payload = {
            "model": model,
            "temperature": 0,
            "max_tokens": MAX_OUTPUT_TOKENS,
            "messages": [{"role": "user", "content": prompt}],
        }

    started = time.monotonic()
    attempts = 0
    def send():
        nonlocal attempts
        attempts += 1
        try:
            remaining = QUALITY_REQUEST_TIMEOUT_SECONDS - (time.monotonic() - started)
            if remaining <= 0:
                raise QualityRequestError('timeout', attempts=attempts)
            response = _new_session().post(url, headers=headers, json=payload,
                                           timeout=remaining, stream=True)
            return _read_quality_response(response, started + QUALITY_REQUEST_TIMEOUT_SECONDS)
        except QualityRequestError as exc:
            exc.attempts = attempts
            raise
        except requests.RequestException as exc:
            kind = "timeout" if isinstance(exc, requests.Timeout) else "transport_error"
            raise QualityRequestError(kind, attempts=attempts) from exc

    response = send()
    latency_ms = int((time.monotonic() - started) * 1000)
    if response.status_code != 200 and _requires_agentic_request(response.text):
        if endpoint == "anthropic_messages":
            payload["tools"] = [{
                "name": "get_status",
                "description": "Get current status",
                "input_schema": {"type": "object", "properties": {}},
            }]
        elif endpoint == "openai_chat":
            payload["tools"] = [{
                "type": "function",
                "function": {
                    "name": "get_status",
                    "description": "Get current status",
                    "parameters": {"type": "object", "properties": {}},
                },
            }]
            payload["tool_choice"] = "auto"
        else:
            payload["tools"] = [{"type": "function", "name": "get_status",
                                 "description": "Get current status",
                                 "parameters": {"type": "object", "properties": {}}}]
        response = send()
        latency_ms = int((time.monotonic() - started) * 1000)
    if response.status_code != 200:
        kind = "rate_limited" if response.status_code == 429 else "http_error"
        raise QualityRequestError(kind, response.status_code, attempts)
    try:
        data = response.json()
    except Exception as exc:
        raise QualityRequestError("invalid_response_json", attempts=attempts) from exc
    if not isinstance(data, dict):
        raise QualityRequestError("invalid_response_shape", attempts=attempts)
    if data.get("error"):
        raise QualityRequestError("upstream_error", attempts=attempts)
    if endpoint == "openai_responses" and data.get("status") in ("failed", "cancelled"):
        raise QualityRequestError("upstream_error", attempts=attempts)
    if ((endpoint == "openai_chat" and not (isinstance(data.get("choices"), list) and data["choices"]
            and isinstance(data["choices"][0], dict) and isinstance(data["choices"][0].get("message"), dict)))
            or (endpoint == "anthropic_messages" and not isinstance(data.get("content"), list))
            or (endpoint == "openai_responses" and not (isinstance(data.get("output"), list)
                                                       or isinstance(data.get("output_text"), str)))):
        raise QualityRequestError("invalid_response_shape", attempts=attempts)
    finish = str(data.get("stop_reason") or "")
    if endpoint == "openai_chat":
        finish = str((data.get("choices") or [{}])[0].get("finish_reason") or "")
    elif endpoint == "openai_responses" and data.get("status") == "incomplete":
        finish = str((data.get("incomplete_details") or {}).get("reason") or "incomplete")
    usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
    def token_count(*names):
        for name in names:
            value = usage.get(name)
            if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                return value
        return None
    incomplete = endpoint == "openai_responses" and data.get("status") == "incomplete"
    return {
        "text": _extract_text(data, endpoint).strip(),
        "response_model": str(data.get("model") or ""),
        "fingerprint": _response_fingerprint(data, getattr(response, "headers", {}) or {}),
        "latency_ms": latency_ms,
        "finish_reason": finish,
        "truncated": incomplete or finish in ("length", "max_tokens", "max_output_tokens", "incomplete"),
        "input_tokens": token_count("input_tokens", "prompt_tokens"),
        "output_tokens": token_count("output_tokens", "completion_tokens"),
        "attempts": attempts,
    }


def _model_identity_matches(requested: str, returned: str) -> bool:
    if not returned:
        return False
    norm = lambda value: re.sub(r"[^a-z0-9]+", "", str(value or "").lower())
    left, right = norm(requested), norm(returned)
    # Suffixes such as ``-thinking`` are meaningful product variants. A relay
    # returning the base model is a downgrade signal, not a compatible alias.
    return bool(left and right and left == right)


def quality_options(options=None):
    options = options if options is not None else {}
    if not isinstance(options, dict):
        raise ValueError("Evaluation options must be an object")
    profile = options.get("profile", "quick")
    repeats = options.get("repeats", 1)
    if profile not in ("quick", "standard", "community"):
        raise ValueError("profile must be quick, standard or community")
    if type(repeats) is not int or repeats not in (1, 2):
        raise ValueError("repeats must be 1 or 2")
    return profile, repeats


def _percentile(values, fraction):
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(0, math.ceil(len(ordered) * fraction) - 1)]


def _wilson(correct, total):
    """Descriptive interval for the sampled prompts, not a population claim."""
    if not total:
        return None
    p, z = correct / total, 1.96
    center = p + z * z / (2 * total)
    margin = z * math.sqrt(p * (1 - p) / total + z * z / (4 * total * total))
    denom = 1 + z * z / total
    return [round(100 * max(0, (center - margin) / denom), 1),
            round(100 * min(1, (center + margin) / denom), 1)]


def evaluate_model_quality(vendor_id: str, key_id: str, model_id: str, *, profile="quick", repeats=1,
                           progress=None, cancelled=None, job_id=None) -> dict:
    try:
        profile, repeats = quality_options({"profile": profile, "repeats": repeats})
    except ValueError as exc:
        return {"error": str(exc), "model": model_id}
    vendor = get_vendor(vendor_id)
    key = next(
        (item for item in (vendor or {}).get("keys") or [] if str(item.get("id")) == str(key_id)),
        None,
    )
    model_id = str(model_id or "").strip()
    if not vendor or not key:
        return {"error": "Vendor or key not found", "model": model_id}
    if not model_is_verified_usable(key, model_id):
        return {"error": "Model must pass a current health and endpoint check first", "model": model_id}

    endpoints = effective_model_endpoints(vendor, key, model_id)
    endpoint = next((item for item in ("anthropic_messages", "openai_chat", "openai_responses") if item in endpoints), "")
    if not endpoint:
        return {"error": "No verified endpoint available for quality evaluation", "model": model_id}

    api_url = str(vendor.get("proxy_target") or vendor.get("api_url") or "")
    previous_headers = get_extra_headers()
    set_extra_headers(vendor_headers(vendor))
    results = []
    cases = select_cases(profile)
    started = time.monotonic()
    consecutive_errors = 0
    stop_reason = None
    total_samples = len(cases) * repeats
    def notify(**fields):
        if progress:
            progress({"model": model_id, "completed": len(results), "total": total_samples, **fields})
    try:
        for repeat in range(repeats):
            for case in cases:
                if cancelled and cancelled():
                    # Cancellation must never replace a previously completed report.
                    return {"error": "Evaluation cancelled", "status": "cancelled", "model": model_id,
                            "completed": len(results), "results": results}
                sample = {**case, "repeat": repeat + 1, "correct": False}
                if stop_reason:
                    sample.update(status="skipped", reason=stop_reason, request_count=0, attempts=0, latency_ms=0)
                    results.append(sample)
                    notify(phase="skipped", case_id=case["id"], reason=stop_reason)
                    continue
                notify(phase="requesting", case_id=case["id"], repeat=repeat + 1)
                request_started = time.monotonic()
                try:
                    response = _request_text(endpoint, api_url, str(key.get("api_key") or ""), model_id, case["prompt"])
                    correct, reason = grade(case, response["text"])
                    # Never award a pass to an incomplete response, even if its prefix matches.
                    status = "truncated" if response["truncated"] else "passed" if correct else "failed"
                    sample.update({k: v for k, v in response.items() if k != "text"})
                    answer = response["text"]
                    # Exclude known credential values even if an upstream echoes them.
                    for secret in [key.get("api_key"), *vendor_headers(vendor).values()]:
                        if secret:
                            answer = answer.replace(str(secret), "[redacted]")
                    response_model = str(response.get("response_model") or "")
                    for secret in [key.get("api_key"), *vendor_headers(vendor).values()]:
                        if secret:
                            response_model = response_model.replace(str(secret), "[redacted]")
                    sample["response_model"] = response_model[:512]
                    fingerprint = response.get("fingerprint") or {}
                    safe_fingerprint = {}
                    for field in ("system_fingerprint", "response_id", "service_tier"):
                        value = str(fingerprint.get(field) or "")
                        for secret in [key.get("api_key"), *vendor_headers(vendor).values()]:
                            if secret:
                                value = value.replace(str(secret), "[redacted]")
                        safe_fingerprint[field] = value[:256]
                    safe_headers = {}
                    for name, raw_value in (fingerprint.get("headers") or {}).items():
                        value = str(raw_value)
                        for secret in [key.get("api_key"), *vendor_headers(vendor).values()]:
                            if secret:
                                value = value.replace(str(secret), "[redacted]")
                        safe_headers[str(name)[:64]] = value[:256]
                    sample["fingerprint"] = {**safe_fingerprint, "headers": safe_headers}
                    finish_reason = str(response.get("finish_reason") or "")
                    for secret in [key.get("api_key"), *vendor_headers(vendor).values()]:
                        if secret:
                            finish_reason = finish_reason.replace(str(secret), "[redacted]")
                    sample["finish_reason"] = finish_reason[:128]
                    sample.update(correct=correct and status == "passed", status=status,
                                  reason="output_truncated" if status == "truncated" else reason,
                                  answer=answer[:4096], answer_clipped=len(answer) > 4096)
                except Exception as exc:
                    kind = ("timeout" if isinstance(exc, requests.Timeout) else
                            exc.kind if isinstance(exc, QualityRequestError) else
                            "transport_error" if isinstance(exc, requests.RequestException) else "invalid_response_shape")
                    sample.update(status="error", reason=kind, error=kind,
                                  attempts=getattr(exc, "attempts", 1),
                                  http_status=getattr(exc, "status", None),
                                  latency_ms=int((time.monotonic() - request_started) * 1000))
                results.append(sample)
                consecutive_errors = consecutive_errors + 1 if sample["status"] == "error" else 0
                if sample.get("http_status") in (401, 403, 429):
                    stop_reason = "request_rejected"
                elif consecutive_errors >= 3:
                    stop_reason = "consecutive_request_errors"
                notify(phase="graded", case_id=case["id"], sample_status=sample["status"])
    finally:
        set_extra_headers(previous_headers)

    correct_count = sum(item["correct"] for item in results)
    total_cases = len(results)
    completed = [item for item in results if item["status"] in ("passed", "failed", "truncated")]
    latencies = [item["latency_ms"] for item in completed]
    def redact(value):
        text = str(value or "")
        for secret in [key.get("api_key"), *vendor_headers(vendor).values()]:
            if secret:
                text = text.replace(str(secret), "[redacted]")
        return text[:512]

    response_models = sorted({redact(item["response_model"]) for item in completed if item.get("response_model")})
    raw_response_models = [item["response_model"] for item in completed if item.get("response_model")]
    identity_coverage_count = sum(bool(item.get("response_model")) for item in completed)
    identity_match = (all(item.get("response_model") and _model_identity_matches(model_id, item["response_model"])
                          for item in completed) if completed and identity_coverage_count == len(completed)
                      else False if raw_response_models and any(not _model_identity_matches(model_id, name)
                                                                 for name in raw_response_models) else None)
    dimensions = {}
    for item in results:
        item["request_count"] = int(item.get("attempts", 1))
    for category in CATEGORIES:
        samples = [item for item in results if item["category"] == category]
        count = sum(item["correct"] for item in samples)
        dimensions[category] = {"correct": count, "total": len(samples),
                                "score": round(count / len(samples) * 100, 1) if samples else None}
    # Equal category weights. Request failures remain in the denominator.
    scored_dimensions = [item for item in dimensions.values() if item['total']]
    score = round(sum(item["score"] or 0 for item in scored_dimensions) / len(scored_dimensions), 1)
    price = get_model_price(model_id)
    usage_complete = len(completed) == total_cases and all(
        item.get("input_tokens") is not None and item.get("output_tokens") is not None
        and item.get("attempts", 1) == 1 for item in completed)
    input_tokens = sum(item.get("input_tokens") or 0 for item in completed)
    output_tokens = sum(item.get("output_tokens") or 0 for item in completed)
    estimated_cost = ((input_tokens * price["input"] + output_tokens * price["output"]) / 1_000_000
                      if usage_complete and price.get("known") else None)
    consistency = None
    if repeats > 1:
        stable = 0
        comparable_total = 0
        for case in cases:
            samples = [item for item in results if item["id"] == case["id"]]
            if all(item["status"] in ("passed", "failed") for item in samples):
                comparable_total += 1
                stable += len({item["correct"] for item in samples}) == 1
        consistency = round(stable / comparable_total * 100, 1) if comparable_total else None
    record = {
        "score": score,
        "score_kind": "category_macro_accuracy",
        "profile": profile,
        "repeats": repeats,
        "suite_id": suite_id(profile, repeats),
        "dimensions": dimensions,
        "status": "completed" if len(completed) == total_cases else "partial" if completed else "failed",
        "price": price,
        "correct": correct_count,
        "total": total_cases,
        "completed": len(completed),
        "error_count": total_cases - len(completed),
        "skipped_count": sum(item["status"] == "skipped" for item in results),
        "stop_reason": stop_reason,
        "request_count": sum(item["request_count"] for item in results),
        "truncated_count": sum(item["status"] == "truncated" for item in results),
        "reliability": round(len(completed) / total_cases * 100, 1),
        "answer_accuracy": round(correct_count / len(completed) * 100, 1) if completed else None,
        # Repeated samples are correlated; interval uses the first round only.
        "sample_interval_95": _wilson(sum(item["correct"] for item in results if item["repeat"] == 1), len(cases)),
        "consistency": consistency,
        "consistency_total": comparable_total if repeats > 1 else 0,
        "avg_latency_ms": round(sum(latencies) / len(latencies)) if latencies else None,
        "p50_latency_ms": _percentile(latencies, 0.5),
        "p95_latency_ms": _percentile(latencies, 0.95),
        "duration_ms": int((time.monotonic() - started) * 1000),
        "usage": {"input_tokens": input_tokens, "output_tokens": output_tokens, "complete": usage_complete},
        "estimated_cost_usd": estimated_cost,
        "endpoint": endpoint,
        "response_models": response_models,
        "fingerprints": list({json.dumps(item.get("fingerprint"), sort_keys=True): item.get("fingerprint")
                              for item in completed if item.get("fingerprint")}.values()),
        "identity_match": identity_match,
        "identity_coverage": round(identity_coverage_count / total_cases * 100, 1),
        "settings": {"max_output_tokens": MAX_OUTPUT_TOKENS, "temperature": None if endpoint == "openai_responses" else 0,
                     "timeout_seconds": QUALITY_REQUEST_TIMEOUT_SECONDS, "stream": False},
        "benchmark_version": BENCHMARK_VERSION,
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "results": results,
    }
    old_record = (key.get("quality_scores") or {}).get(model_id) or {}
    if job_id:
        record['job_id'] = job_id
    history = old_record.get("history", [])
    record["history"] = [dict(item) for item in history[-4:]] if isinstance(history, list) else []
    if old_record.get("checked_at"):
        record["history"].append({k: old_record.get(k) for k in (
            "score", "status", "profile", "repeats", "suite_id", "benchmark_version", "checked_at",
            "correct", "total", "reliability", "p50_latency_ms", "p95_latency_ms",
            "estimated_cost_usd", "dimensions", "job_id")})
    record["history"] = record["history"][-5:]
    if cancelled and cancelled():
        return {"error": "Evaluation cancelled", "status": "cancelled", "model": model_id,
                "completed": len(results), "results": results}
    notify(phase="saving")
    update_model_quality_score(vendor_id, key_id, model_id, record)
    return {"vendor_id": vendor_id, "key_id": key_id, "model": model_id, **record}


def evaluate_key_quality(vendor_id: str, key_id: str, *, profile="quick", repeats=1,
                         progress=None, cancelled=None, job_id=None) -> dict:
    try:
        profile, repeats = quality_options({"profile": profile, "repeats": repeats})
    except ValueError as exc:
        return {"error": str(exc), "results": []}
    vendor = get_vendor(vendor_id)
    key = next(
        (item for item in (vendor or {}).get("keys") or [] if str(item.get("id")) == str(key_id)),
        None,
    )
    if not vendor or not key:
        return {"error": "Vendor or key not found", "results": []}
    models = [mid for mid in list_model_ids(key) if model_is_verified_usable(key, mid)]
    results = []
    per_model = len(select_cases(profile)) * repeats
    for index, mid in enumerate(models):
        if cancelled and cancelled():
            return {"error": "Evaluation cancelled", "status": "cancelled", "results": results}
        def report(event):
            if progress:
                progress({**event, "completed": index * per_model + event["completed"],
                          "total": len(models) * per_model, "model_index": index + 1,
                          "models_total": len(models)})
        results.append(evaluate_model_quality(vendor_id, key_id, mid, profile=profile, repeats=repeats,
                                             progress=report, cancelled=cancelled, job_id=job_id))
    return {
        "vendor_id": vendor_id,
        "key_id": key_id,
        "ok": sum(1 for item in results if not item.get("error") and item.get("status") == "completed"),
        "fail": sum(1 for item in results if item.get("error") or item.get("status") != "completed"),
        "results": results,
    }


def list_quality_targets(*, include_official: bool = False) -> list[dict]:
    """One currently usable key per vendor+model, excluding official APIs by default."""
    targets = []
    for vendor in get_vendors():
        official = official_vendor_info(vendor)
        if official["official"] and not include_official:
            continue
        selected = {}
        for key in vendor.get("keys") or []:
            for model_id in list_model_ids(key):
                if model_id not in selected and model_is_verified_usable(key, model_id):
                    selected[model_id] = key
        for model_id, key in selected.items():
            targets.append({
                "vendor_id": str(vendor.get("id") or ""),
                "vendor_name": vendor.get("name") or vendor.get("provider") or "Vendor",
                "key_id": str(key.get("id") or ""),
                "key_name": key.get("name") or "",
                "model": model_id,
                **official,
            })
    targets.sort(key=lambda item: (item["vendor_name"].lower(), item["model"].lower()))
    return targets


def get_quality_catalog(*, include_official: bool = False, compact: bool = False) -> dict:
    """List every known model with health, syncability and quality state."""
    from core.health_checker import get_all_health_status
    rows = []
    health = get_all_health_status()
    for vendor in get_vendors():
        official = official_vendor_info(vendor)
        if official["official"] and not include_official:
            continue
        vendor_healthy = any(
            (health.get(f"{vendor.get('id')}:{key.get('id')}") or {}).get("healthy") is True
            for key in vendor.get("keys") or []
        )
        # Prefer a currently usable key, consistently with list_quality_targets.
        seen = set()
        keys = vendor.get("keys") or []
        candidates = [(key, mid) for key in keys for mid in list_model_ids(key)]
        candidates.sort(key=lambda pair: not model_is_verified_usable(pair[0], pair[1]))
        for key, model_id in candidates:
            if not model_id or model_id in seen:
                continue
            seen.add(model_id)
            record = (key.get("quality_scores") or {}).get(model_id)
            summary = None
            if isinstance(record, dict):
                summary = ({k: record[k] for k in ('suite_id','benchmark_version','status','profile','score','correct','total',
                                                    'checked_at','endpoint') if k in record} if compact else
                           {k: v for k, v in record.items() if k != 'results'})
            rows.append({
                "vendor_id": str(vendor.get("id") or ""),
                "vendor_name": vendor.get("name") or vendor.get("provider") or "Vendor",
                "key_id": str(key.get("id") or ""),
                "key_name": key.get("name") or "",
                "model": model_id,
                "official": official["official"],
                "vendor_healthy": vendor_healthy,
                "model_syncable": model_is_verified_usable(key, model_id),
                "quality_checked": isinstance(record, dict) and record.get("benchmark_version") == BENCHMARK_VERSION and record.get("status") == "completed",
                "quality": summary,
                "price": get_model_price(model_id),
            })
    rows.sort(key=lambda item: (item["vendor_name"].lower(), item["model"].lower()))
    return {"count": len(rows), "checked": sum(1 for row in rows if row["quality_checked"]),
            "benchmark": benchmark_catalog(), "rows": rows}
