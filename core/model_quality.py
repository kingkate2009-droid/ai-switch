"""Versioned diagnostic evaluation with per-sample evidence."""
from __future__ import annotations

import hashlib
import re
import json
import time
import math
import threading
from collections import Counter, defaultdict
from contextvars import ContextVar
from core import model_guard, quality_regression
import requests
from urllib3.exceptions import ReadTimeoutError
from datetime import datetime, timezone

from core.data import _DATA_LOCK, get_vendor, get_vendors, list_model_ids, update_model_quality_score, vendor_headers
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
_quality_inspector = ContextVar('quality_inspector', default=None)
_eval_lock = threading.Lock()
_active_evaluations = set()
_QUALITY_ENDPOINTS = ('anthropic_messages', 'openai_chat', 'openai_responses')


def quality_endpoint(vendor, key, model_id):
    endpoints = effective_model_endpoints(vendor, key, model_id, verified_only=True)
    return next((item for item in _QUALITY_ENDPOINTS if item in endpoints), '')


def quality_request_settings(endpoint):
    return {"max_output_tokens": MAX_OUTPUT_TOKENS, "temperature": None if endpoint == "openai_responses" else 0,
            "timeout_seconds": QUALITY_REQUEST_TIMEOUT_SECONDS, "max_response_bytes": QUALITY_MAX_RESPONSE_BYTES,
            "stream": False}


def quality_comparison_endpoint(vendor, key, model_id, saved_endpoint):
    # Loss of availability alone doesn't supersede a quality cohort. Actual
    # protocol edits rotate the snapshot even if no live probe is available.
    available_key = dict(key, enabled=True, disabled_models=[])
    return quality_endpoint(vendor, available_key, model_id) or saved_endpoint


def saved_quality_report(vendor, key, model_id, record):
    if not quality_regression.has_state(record):
        return quality_regression.current_report(record, None, '', {})
    endpoint = quality_comparison_endpoint(vendor, key, model_id, record.get('endpoint'))
    marker = quality_regression.route_marker(quality_regression.evaluation_snapshot(vendor, key, model_id))
    return quality_regression.current_report(record, marker, endpoint, quality_request_settings(endpoint))


def _read_quality_response(response, deadline, *, trace=None, started=None):
    """Bound the body even if a gateway keeps trickling bytes forever."""
    chunks = bytearray()
    try:
        # A large chunk can wait forever on a trickling upstream. Small chunks
        # let us check the total deadline independently of the read-idle timeout.
        for chunk in response.iter_content(chunk_size=1):
            now = time.monotonic()
            if chunk and not chunks and trace is not None:
                trace.update(first_body_ms=int((now - started) * 1000), phase='reading_body')
            if now >= deadline:
                raise QualityRequestError('timeout')
            chunks.extend(chunk)
            if len(chunks) > QUALITY_MAX_RESPONSE_BYTES:
                raise QualityRequestError('response_too_large')
        response._content = bytes(chunks)
        response._content_consumed = True
        if trace is not None:
            trace['phase'] = 'body_complete'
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
    def __init__(self, kind, status=None, attempts=1, *, request_trace=None):
        self.kind = kind
        self.status = status
        self.request_trace = request_trace
        self.attempts = len(request_trace) if request_trace is not None else attempts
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


def _request_id_tags(headers) -> dict:
    # The upstream controls these values and may echo credentials, even on errors.
    return {name: 'sha256:' + hashlib.sha256(str(headers[name]).encode()).hexdigest()[:16]
            for name in ('x-request-id', 'request-id') if headers.get(name)}


def _response_fingerprint(data: dict, headers) -> dict:
    """Collect provider-returned diagnostics; none of these authenticate the model."""
    header_names = ("server", "via", "x-provider",
                    "x-gateway", "x-served-by", "anthropic-version")
    selected_headers = _request_id_tags(headers)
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
    deadline = started + QUALITY_REQUEST_TIMEOUT_SECONDS
    request_trace = []

    def send():
        if inspector := _quality_inspector.get():
            inspector.check()
        attempt_started = time.monotonic()
        remaining = deadline - attempt_started
        if remaining <= 0:
            raise QualityRequestError('timeout', request_trace=request_trace)
        trace = {'started_at': datetime.now(timezone.utc).isoformat(timespec='milliseconds'),
                 'phase': 'waiting_headers'}
        request_trace.append(trace)
        try:
            response = _new_session().post(url, headers=headers, json=payload,
                                           timeout=remaining, stream=True)
            trace.update(headers_ms=int((time.monotonic() - attempt_started) * 1000),
                         http_status=response.status_code, phase='waiting_body')
            tags = _request_id_tags(getattr(response, 'headers', {}) or {})
            if tags:
                trace['request_ids'] = tags
            return _read_quality_response(response, deadline, trace=trace, started=attempt_started)
        except QualityRequestError as exc:
            raise QualityRequestError(exc.kind, request_trace=request_trace) from exc
        except requests.RequestException as exc:
            kind = "timeout" if isinstance(exc, requests.Timeout) else "transport_error"
            raise QualityRequestError(kind, request_trace=request_trace) from exc
        finally:
            trace['elapsed_ms'] = int((time.monotonic() - attempt_started) * 1000)

    response = send()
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
        raise QualityRequestError(kind, response.status_code, request_trace=request_trace)
    try:
        data = response.json()
    except Exception as exc:
        raise QualityRequestError("invalid_response_json", request_trace=request_trace) from exc
    if not isinstance(data, dict):
        raise QualityRequestError("invalid_response_shape", request_trace=request_trace)
    if data.get("error") or (endpoint == "openai_responses" and data.get("status") in ("failed", "cancelled")):
        raise QualityRequestError("upstream_error", request_trace=request_trace)
    if inspector := _quality_inspector.get():
        try:
            inspector.inspect(data)
            inspector.finish()
        except model_guard.Blocked as exc:
            raise QualityRequestError(exc.code, request_trace=request_trace) from None
    if ((endpoint == "openai_chat" and not (isinstance(data.get("choices"), list) and data["choices"]
            and isinstance(data["choices"][0], dict) and isinstance(data["choices"][0].get("message"), dict)))
            or (endpoint == "anthropic_messages" and not isinstance(data.get("content"), list))
            or (endpoint == "openai_responses" and not (isinstance(data.get("output"), list)
                                                       or isinstance(data.get("output_text"), str)))):
        raise QualityRequestError("invalid_response_shape", request_trace=request_trace)
    finish = str(data.get("stop_reason") or "")
    if endpoint == "openai_chat":
        finish = str((data.get("choices") or [{}])[0].get("finish_reason") or "")
    elif endpoint == "openai_responses" and data.get("status") == "incomplete":
        details = data.get("incomplete_details") or {}
        if not isinstance(details, dict):
            raise QualityRequestError("invalid_response_shape", request_trace=request_trace)
        finish = str(details.get("reason") or "incomplete")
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
        "response_model": data.get('model') if isinstance(data.get('model'), str) else '',
        "fingerprint": _response_fingerprint(data, getattr(response, "headers", {}) or {}),
        "latency_ms": latency_ms,
        "finish_reason": finish,
        "truncated": incomplete or finish in ("length", "max_tokens", "max_output_tokens", "incomplete"),
        "input_tokens": token_count("input_tokens", "prompt_tokens"),
        "output_tokens": token_count("output_tokens", "completion_tokens"),
        "attempts": len(request_trace),
        "request_trace": request_trace,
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
    profile = options.get("profile", "standard")
    repeats = options.get("repeats", 1)
    if profile not in ("quick", "standard", "community", "center"):
        raise ValueError("Unknown quality profile")
    if profile == 'center' or options.get('case_ids') is not None:
        select_cases(profile, options.get('case_ids'))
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


def _signal(value):
    if not isinstance(value, str) or '[redacted]' in value or len(value) > 256:
        return ''
    return value.strip()


def _samples(record):
    for row in record.get('results') or []:
        if not isinstance(row, dict) or row.get('status') not in ('passed', 'failed', 'truncated'):
            continue
        fp = row.get('fingerprint') or {}
        yield row, _signal(row.get('response_model')), _signal(fp.get('system_fingerprint') if isinstance(fp, dict) else '')


def _answer_signature(record, row):
    # Compare only identical test conditions and complete, non-redacted answers.
    answer = row.get('answer')
    if (row.get('status') == 'truncated' or row.get('answer_clipped') or not isinstance(answer, str)
            or not answer.strip() or '[redacted]' in answer or not row.get('id') or not row.get('prompt')
            or not record.get('suite_id') or not record.get('benchmark_version')):
        return None
    key = json.dumps([record['endpoint'], record['suite_id'], record['benchmark_version'], record.get('settings'),
                      row['id'], row['prompt']], sort_keys=True)
    return key, hashlib.sha256(answer.strip().encode()).digest()


def fingerprint_index(vendors):
    """Only compare with direct preset endpoints that reported their own requested name."""
    index = defaultdict(set)
    answers = defaultdict(lambda: defaultdict(set))
    for vendor in vendors:
        if not official_vendor_info(vendor)['official']:
            continue
        for key in vendor.get('keys') or []:
            for mid, record in (key.get('quality_scores') or {}).items():
                if (not isinstance(record, dict) or not isinstance(record.get('endpoint'), str)
                        or not record.get('endpoint') or record.get('direct_endpoint') is False):
                    continue
                for row, name, fp in _samples(record):
                    if not _model_identity_matches(mid, name):
                        continue
                    if fp:
                        index[record['endpoint'], fp].add(mid)
                    if signature := _answer_signature(record, row):
                        answers[signature[0]][mid].add(signature[1])
    return index, answers


def identity_evidence(model, record, baselines):
    """Empirical probabilities over comparable observations, never a posterior over hidden weights."""
    index, answers = baselines
    votes, returned, fingerprints, references, behavior = Counter(), Counter(), Counter(), Counter(), Counter()
    conflicts = ambiguous = missing = matches = 0
    for row, name, fp in _samples(record):
        if record.get('endpoint') and not record.get('direct_endpoint') and (signature := _answer_signature(record, row)):
            options = answers.get(signature[0], {})
            # Shared correct answers cannot distinguish two models. Keep these
            # weaker observations separate from the provider's metadata.
            if len(options) >= 2 and any(_model_identity_matches(model, mid) for mid in options):
                unique = [mid for mid, variants in options.items() if signature[1] in variants]
                if len(unique) == 1:
                    behavior[unique[0]] += 1
        if name:
            returned[name] += 1
        if fp:
            fingerprints[fp] += 1
        refs = index.get((record.get('endpoint'), fp), ()) if fp else ()
        if len(refs) > 1:
            ambiguous += 1
        reference = next(iter(refs)) if len(refs) == 1 else ''
        if reference:
            references[reference] += 1
        if reference and name and not _model_identity_matches(reference, name):
            conflicts += 1
        # A uniquely matched system fingerprint is a stronger *signal* than a
        # copied request name. Each response contributes at most one vote.
        candidate = reference or name
        if not candidate:
            missing += 1
            continue
        if _model_identity_matches(model, candidate):
            candidate = model
            matches += 1
        votes[candidate] += 1
    n = sum(votes.values())
    # Version 1 kept a deduplicated set of names only. Neither the size of
    # that set nor the number of graded answers is a count of model votes.
    aggregate = record.get('response_models')
    legacy_names = []
    if not n and isinstance(aggregate, list):
        legacy_names = sorted({name for raw in aggregate if (name := _signal(raw))})
    def distribution(counts):
        total = sum(counts.values())
        return [dict(value=name, count=count, percent=round(100 * count / total, 1))
                for name, count in counts.most_common()]
    return dict(requested=model, observed=n, missing=missing, total=record.get('total', n + missing),
                mismatch_percent=round(100 * (n - matches) / n, 1) if n else None,
                candidates=distribution(votes), reported=distribution(returned), fingerprints=distribution(fingerprints),
                aggregate_names=legacy_names,
                aggregate_mismatch=any(not _model_identity_matches(model, name) for name in legacy_names),
                references=distribution(references), distinct_answers=distribution(behavior),
                conflicting_samples=conflicts, ambiguous_samples=ambiguous,
                method='observed_signal_frequency_v1', verified_identity=False)


def evaluate_model_quality(vendor_id: str, key_id: str, model_id: str, *, profile="standard", repeats=1, case_ids=None,
                           progress=None, cancelled=None, job_id=None) -> dict:
    model_id = str(model_id or '').strip()
    scope = str(vendor_id), str(key_id), model_id
    with _eval_lock:
        if scope in _active_evaluations:
            return {'error': 'A quality evaluation is already running for this model and key', 'model': model_id}
        _active_evaluations.add(scope)
    try:
        return _evaluate_model_quality(vendor_id, key_id, model_id, profile=profile, repeats=repeats, case_ids=case_ids,
                                       progress=progress, cancelled=cancelled, job_id=job_id)
    finally:
        with _eval_lock:
            _active_evaluations.remove(scope)


def _evaluate_model_quality(vendor_id, key_id, model_id, *, profile, repeats, case_ids, progress, cancelled, job_id):
    try:
        profile, repeats = quality_options({"profile": profile, "repeats": repeats, "case_ids": case_ids})
        cases = select_cases(profile, case_ids)
    except ValueError as exc:
        return {"error": str(exc), "model": model_id}
    if model_guard.blocked(vendor_id, model_id):
        return {'error': 'model_quarantined', 'model': model_id}
    with _DATA_LOCK:
        vendor = get_vendor(vendor_id)
        key = next((item for item in (vendor or {}).get("keys") or []
                    if str(item.get("id")) == str(key_id)), None)
        if not vendor or not key or vendor.get("archived") or key.get("archived"):
            return {"error": "Vendor or key not found", "model": model_id}
        if not model_is_verified_usable(key, model_id):
            return {"error": "Model must pass a current health and endpoint check first", "model": model_id}
        endpoint = quality_endpoint(vendor, key, model_id)
        if not endpoint:
            return {"error": "No verified endpoint available for quality evaluation", "model": model_id}
        snapshot = quality_regression.evaluation_snapshot(vendor, key, model_id)
        vendor, key = dict(vendor), dict(key)
        started_at = datetime.now(timezone.utc).isoformat()
    api_url = str(vendor.get("proxy_target") or vendor.get("api_url") or "")
    settings = quality_request_settings(endpoint)
    previous_headers = get_extra_headers()
    set_extra_headers(vendor_headers(vendor))
    results = []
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
                    token = _quality_inspector.set(model_guard.Inspector(vendor_id, key_id, model_id, 'quality'))
                    try:
                        response = _request_text(endpoint, api_url, str(key.get("api_key") or ""), model_id, case["prompt"])
                    finally:
                        _quality_inspector.reset(token)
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
                except model_guard.Blocked as exc:
                    stop_reason = exc.code
                    sample.update(status='skipped', reason=stop_reason, attempts=0, latency_ms=0)
                except Exception as exc:
                    kind = ("timeout" if isinstance(exc, requests.Timeout) else
                            exc.kind if isinstance(exc, QualityRequestError) else
                            "transport_error" if isinstance(exc, requests.RequestException) else "invalid_response_shape")
                    if kind == 'model_quarantined' or kind.startswith('guard_'):
                        stop_reason = kind
                    sample.update(status="error", reason=kind, error=kind,
                                  attempts=getattr(exc, "attempts", 1),
                                  http_status=getattr(exc, "status", None),
                                  latency_ms=int((time.monotonic() - request_started) * 1000))
                    if isinstance(exc, QualityRequestError) and exc.request_trace:
                        sample['request_trace'] = exc.request_trace
                        sample['http_status'] = exc.request_trace[-1].get('http_status')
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
        "suite_id": suite_id(profile, repeats, cases=cases),
        **({'case_ids': [case['id'] for case in cases]} if profile == 'center' else {}),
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
        "settings": settings,
        "benchmark_version": BENCHMARK_VERSION,
        "started_at": started_at,
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "results": results,
    }
    record['direct_endpoint'] = official_vendor_info(vendor)['official']
    record['identity_evidence'] = identity_evidence(model_id, record, fingerprint_index(get_vendors()))
    if job_id:
        record['job_id'] = job_id
    if cancelled and cancelled():
        return {"error": "Evaluation cancelled", "status": "cancelled", "model": model_id,
                "completed": len(results), "results": results}
    notify(phase="saving")
    saved = update_model_quality_score(vendor_id, key_id, model_id, record, snapshot)
    if saved is None:
        return {"error": "Evaluation target changed before saving", "model": model_id}
    return {"vendor_id": vendor_id, "key_id": key_id, "model": model_id,
            **quality_regression.public_report(saved)}


def evaluate_key_quality(vendor_id: str, key_id: str, *, profile="standard", repeats=1, case_ids=None,
                         progress=None, cancelled=None, job_id=None) -> dict:
    try:
        profile, repeats = quality_options({"profile": profile, "repeats": repeats, "case_ids": case_ids})
        cases = select_cases(profile, case_ids)
    except ValueError as exc:
        return {"error": str(exc), "results": []}
    vendor = get_vendor(vendor_id)
    key = next(
        (item for item in (vendor or {}).get("keys") or [] if str(item.get("id")) == str(key_id)),
        None,
    )
    if not vendor or not key:
        return {"error": "Vendor or key not found", "results": []}
    blocked = model_guard.blocked_scopes()
    models = [mid for mid in list_model_ids(key) if model_guard.scope(vendor_id, mid) not in blocked and model_is_verified_usable(key, mid)]
    results = []
    per_model = len(cases) * repeats
    for index, mid in enumerate(models):
        if cancelled and cancelled():
            return {"error": "Evaluation cancelled", "status": "cancelled", "results": results}
        def report(event):
            if progress:
                progress({**event, "completed": index * per_model + event["completed"],
                          "total": len(models) * per_model, "model_index": index + 1,
                          "models_total": len(models)})
        results.append(evaluate_model_quality(vendor_id, key_id, mid, profile=profile, repeats=repeats, case_ids=case_ids,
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
    blocked = model_guard.blocked_scopes()
    for vendor in get_vendors():
        official = official_vendor_info(vendor)
        if official["official"] and not include_official:
            continue
        selected = {}
        for key in vendor.get("keys") or []:
            for model_id in list_model_ids(key):
                if (model_id not in selected and model_guard.scope(vendor.get('id'), model_id) not in blocked
                        and quality_endpoint(vendor, key, model_id)):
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
    alerts = []
    health = get_all_health_status()
    vendors = get_vendors()
    index = fingerprint_index(vendors)
    blocked = model_guard.blocked_scopes()
    for vendor in vendors:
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
        regressions = {}
        for key, model_id in candidates:
            record = (key.get("quality_scores") or {}).get(model_id)
            if not isinstance(record, dict) or 'regression' not in record:
                continue
            kid = str(key['id'])
            report = saved_quality_report(vendor, key, model_id, record)
            regressions[kid, model_id] = report
            for drift in report['regressions']:
                if drift["active"] or drift["status"] == "suspected":
                    alerts.append({"vendor_id": str(vendor["id"]), "key_id": kid, "key_name": key.get("name") or "",
                                   "vendor_name": vendor.get("name") or vendor.get("provider") or "Vendor",
                                   "model": model_id, "regression": {k: v for k, v in drift.items() if k != 'events'}})
        candidates.sort(key=lambda pair: not model_is_verified_usable(pair[0], pair[1]))
        for key, model_id in candidates:
            if not model_id or model_id in seen:
                continue
            seen.add(model_id)
            record = (key.get("quality_scores") or {}).get(model_id)
            report = regressions.get((str(key['id']), model_id))
            summary = None
            if isinstance(record, dict):
                summary = ({k: record[k] for k in ('suite_id','case_ids','benchmark_version','status','profile','score','correct','total',
                                                    'checked_at','endpoint') if k in record} if compact else
                           {k: v for k, v in (report or quality_regression.public_report(record)).items() if k != 'results'})
                if record.get('results') or record.get('response_models'):
                    summary['identity_evidence'] = record.get('identity_evidence') or identity_evidence(model_id, record, index)
            quarantined = model_guard.scope(vendor.get('id'), model_id) in blocked
            rows.append({
                "vendor_id": str(vendor.get("id") or ""),
                "vendor_name": vendor.get("name") or vendor.get("provider") or "Vendor",
                "key_id": str(key.get("id") or ""),
                "key_name": key.get("name") or "",
                "model": model_id,
                "official": official["official"],
                "vendor_healthy": vendor_healthy,
                "quarantined": quarantined,
                "model_syncable": not quarantined and model_is_verified_usable(key, model_id),
                "quality_checked": isinstance(record, dict) and record.get("benchmark_version") == BENCHMARK_VERSION and record.get("status") == "completed",
                "quality": summary,
                "regression": quality_regression.catalog_status(report.get('regression')) if report else None,
                "price": get_model_price(model_id),
            })
    rows.sort(key=lambda item: (item["vendor_name"].lower(), item["model"].lower()))
    alerts.sort(key=lambda item: (not item["regression"]["active"], item["vendor_name"].lower(), item["model"].lower()))
    return {"count": len(rows), "checked": sum(1 for row in rows if row["quality_checked"]),
            "benchmark": benchmark_catalog(), "rows": rows,
            "regression_policy": quality_regression.POLICY, "regression_alerts": alerts}
