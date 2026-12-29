"""Deterministic quality benchmark grading and report semantics."""
import json
import re
from datetime import date, timedelta
from pathlib import Path
import pytest

# tests/conftest.py establishes a shared throwaway HOME before module imports.
from core.quality_benchmarks import BENCHMARK_VERSION, CASES, CATEGORIES, benchmark_catalog, grade, select_cases, suite_id
import requests

import core.model_quality as quality
from core.model_quality import _percentile, _wilson, quality_options
from app import app
import core.data as core_data

from isolation import HOME
if not core_data.DATA_DIR.is_relative_to(Path(HOME)):
    raise RuntimeError("quality tests are not isolated from the user's AI Switch data")


def test_profiles_have_expected_balanced_sample_counts():
    quick = select_cases("quick")
    standard = select_cases("standard")
    assert len(quick) == 12
    assert len(standard) == 44
    assert {c["category"] for c in quick} == set(CATEGORIES)
    assert len({c["id"] for c in standard}) == len(standard)
    assert all(sum(c["category"] == category for c in quick) == 2 for category in CATEGORIES)


def test_suite_identifiers_capture_profile_and_repeat_count():
    assert suite_id("quick", 1) != suite_id("standard", 1)
    assert suite_id("quick", 1) != suite_id("quick", 2)
    catalog = benchmark_catalog()
    assert catalog["benchmark_version"] == BENCHMARK_VERSION


def test_chinese_catalog_sources_and_prompt_templates():
    from core.prompt_center import listing
    public = [c for c in CASES if c['source']]
    assert BENCHMARK_VERSION == 4 and len(public) == 20
    assert all(re.search('[\u4e00-\u9fff]', c['prompt']) and re.search('[\u4e00-\u9fff]', c['title']) for c in CASES)
    assert all('/blob/' in c['source'] and c['license'] == 'MIT' and c['source_index'] >= 0 for c in public)
    templates = {p['id']: p for p in listing() if p.get('collection') == 'quality'}
    assert len(templates) == 44
    for case in CASES:
        template = templates['qa-'+case['id']]
        assert template['body'] == case['prompt'] and 'expected' not in template
        assert template['source'] == case['source']


def test_public_answers_against_independent_calculations():
    # Independently solve translated arithmetic/state/logic tasks, not by
    # sending the evaluator its own expected values.
    books = {'艾': '尤利西斯', '鲍': '弗兰肯斯坦', '克': '洛丽塔'}
    for a, b in [('克', '鲍'), ('鲍', '艾'), ('克', '鲍')]:
        books[a], books[b] = books[b], books[a]
    answers = {
        'gsm_eggs': (16-3-4)*2, 'gsm_fabric': 2+2/2,
        'gsm_house': 80000*2.5-80000-50000, 'gsm_sprints': 3*3*60,
        'gsm_feed': 20*3-15-25, 'gsm_glasses': 8*5+8*5*.6,
        'bbh_arithmetic': (-1+2+9*5)-(-2+-4+-4*-7),
        'bbh_arithmetic_nested': (-9*-5-6+-2)-(-8- -6*-3*1),
        'bbh_boolean_not': '真' if (not True) and True else '假',
        'bbh_boolean_nested': '真' if True and not (not (not False)) else '假',
        'bbh_christmas': (date(1937,12,24)+timedelta(days=1)).isoformat(),
        'bbh_uk_date': date(1986,12,2).isoformat(),
        'bbh_brackets': '] ]', 'bbh_brackets_mixed': '] ] >',
        'bbh_instruments': len(['长笛','钢琴','长号','小提琴','手风琴','单簧管','鼓','小号']),
        'bbh_fruits': sum([1,3,1,1,3,1,1,2,1,1]),
        'bbh_book_swaps': books['鲍'], 'bbh_birds': ['鹌鹑','蓝松鸦','隼'][1],
        'bbh_lies': '否', 'bbh_navigation': '是' if (-9+3, -1-2+6+4-4)==(0,0) else '否',
    }
    for case in CASES:
        if case['id'] in answers:
            answer = str(answers[case['id']])
            assert grade(case, answer) == (True, 'pass'), case['id']
            assert not grade(case, '解释：'+answer)[0], case['id']
            assert not grade(case, '错误答案')[0], case['id']
    assert set(answers) == {c['id'] for c in CASES if c['source']}


def test_strict_exact_and_typed_json_scoring():
    exact = next(case for case in CASES if case["id"] == "literal")
    assert grade(exact, "AISWITCH-7F2A") == (True, "pass")
    assert grade(exact, "`AISWITCH-7F2A`")[0] is False
    json_case = next(case for case in CASES if case["id"] == "json_copy")
    assert grade(json_case, '{"a":3,"b":[2,4,6]}')[0]
    assert not grade(json_case, '```json {"a":3,"b":[2,4,6]} ```')[0]
    assert not grade(json_case, '{"a":true,"b":[2,4,6]}')[0]
    assert not grade(json_case, '{"a":3,"a":3,"b":[2,4,6]}')[0]
    assert not grade(json_case, '{"a":NaN,"b":[2,4,6]}')[0]


def test_numeric_grader_rejects_explanations_and_nonfinite_values():
    case = next(case for case in CASES if case["id"] == "multiply")
    assert grade(case, "1073")[0]
    assert not grade(case, "The answer is 1073")[0]
    assert not grade(case, "NaN")[0]
    assert not grade(case, "1e3")[0]


def test_profile_options_reject_boolean_repeats_and_unknown_fields_are_ignored():
    assert quality_options({"profile": "quick", "repeats": 2}) == ("quick", 2)
    for value in (True, 0, 3, "2"):
        try:
            quality_options({"repeats": value})
        except ValueError:
            pass
        else:
            raise AssertionError("invalid repeat accepted: %r" % (value,))
    for profile in ("", "full", None):
        try:
            quality_options({"profile": profile})
        except ValueError:
            pass
        else:
            raise AssertionError("invalid profile accepted: %r" % (profile,))


def test_statistics_are_null_safe_and_order_statistic_based():
    assert _percentile([], 0.5) is None
    assert _percentile([9, 1, 5], 0.5) == 5
    assert _percentile([9, 1, 5], 0.95) == 9
    assert _wilson(0, 0) is None
    low, high = _wilson(6, 12)
    assert low < 50 < high


@pytest.fixture(autouse=True)
def fake_response_bodies(monkeypatch):
    # Protocol unit tests use already-decoded fake responses; real HTTP body
    # limits are exercised separately in test_quality_jobs.py.
    monkeypatch.setattr(quality, '_read_quality_response', lambda response, deadline, **kw: response)


def test_chat_request_uses_wire_path_and_reports_truncation(monkeypatch):
    captured = {}

    class Response:
        status_code = 200
        text = ""
        headers = {"x-request-id": "req-123", "server": "gateway-test"}

        def json(self):
            return {"model": "alias", "choices": [{"message": {"content": "partial"}, "finish_reason": "length"}],
                    "usage": {"prompt_tokens": 8, "completion_tokens": 3},
                    "system_fingerprint": "fp-test", "service_tier": "standard", "id": "chatcmpl-test"}

    class Session:
        def post(self, url, **kwargs):
            captured.update(url=url, **kwargs)
            return Response()

    monkeypatch.setattr(quality, "_new_session", lambda: Session())
    monkeypatch.setattr(quality, "get_probe_timeout", lambda: 9)
    result = quality._request_text("openai_chat", "https://api.free.ai/v1", "secret", "m", "p")
    assert captured["url"] == "https://api.free.ai/v1/chat/"
    assert captured["json"]["max_tokens"] == 1024
    assert 0 < captured["timeout"] <= quality.QUALITY_REQUEST_TIMEOUT_SECONDS
    assert captured["stream"] is True
    assert result["truncated"] is True
    assert result["input_tokens"] == 8
    assert result["fingerprint"] == {"system_fingerprint": "fp-test", "response_id": "chatcmpl-test",
                                     "service_tier": "standard",
                                     "headers": {"server": "gateway-test", "x-request-id": "sha256:4e4af1e8fe818e12"}}


def test_http_failure_is_classified_without_saving_upstream_body(monkeypatch):
    class Response:
        status_code = 429
        text = "secret-bearing upstream diagnostic"

    class Session:
        def post(self, *args, **kwargs):
            return Response()

    monkeypatch.setattr(quality, "_new_session", lambda: Session())
    monkeypatch.setattr(quality, "get_probe_timeout", lambda: 9)
    try:
        quality._request_text("openai_chat", "https://example.test/v1", "key", "m", "p")
    except quality.QualityRequestError as exc:
        assert exc.kind == "rate_limited"
        assert "secret-bearing" not in str(exc)
    else:
        raise AssertionError("429 response accepted")


@pytest.mark.parametrize("endpoint,path,body", [
    ("anthropic_messages", "/v1/messages", {"content": [{"type": "text", "text": "ok"}],
        "stop_reason": "end_turn", "usage": {"input_tokens": 4, "output_tokens": 1}}),
    ("openai_responses", "/v1/responses", {"status": "completed", "output": [
        {"type": "message", "content": [{"type": "output_text", "text": "ok"}]}],
        "usage": {"input_tokens": 4, "output_tokens": 1}}),
])
def test_other_protocol_shapes_and_pasted_urls(monkeypatch, endpoint, path, body):
    captured = {}

    class Session:
        def post(self, url, **kwargs):
            captured.update(url=url, **kwargs)
            return type("Response", (), {"status_code": 200, "text": "",
                                          "json": lambda self: body})()

    monkeypatch.setattr(quality, "_new_session", lambda: Session())
    result = quality._request_text(endpoint, "https://example.test" + path, "key", "m", "p")
    assert captured["url"] == "https://example.test" + path
    assert result["text"] == "ok"
    assert result["input_tokens"] == 4
    assert result["truncated"] is False
    assert captured["headers"].get("x-api-key", captured["headers"].get("Authorization")) in ("key", "Bearer key")


def test_retry_timeout_counts_both_requests(monkeypatch):
    calls = []

    class Session:
        def post(self, *args, **kwargs):
            calls.append(kwargs)
            if len(calls) == 1:
                return type("Response", (), {"status_code": 403, "text": "non_agentic_blocked"})()
            raise requests.Timeout()

    monkeypatch.setattr(quality, "_new_session", lambda: Session())
    with pytest.raises(quality.QualityRequestError) as error:
        quality._request_text("openai_responses", "https://example.test", "key", "m", "p")
    assert error.value.attempts == 2
    assert error.value.kind == "timeout"
    first, second = error.value.request_trace
    assert first['http_status'] == 403
    assert second['phase'] == 'waiting_headers' and 'http_status' not in second
    assert calls[-1]["json"]["tools"][0]["type"] == "function"


def test_expired_agentic_retry_budget_does_not_invent_second_attempt(monkeypatch):
    from types import SimpleNamespace

    now = 100
    calls = []

    def post(*args, **kwargs):
        nonlocal now
        calls.append(1)
        now += quality.QUALITY_REQUEST_TIMEOUT_SECONDS
        return SimpleNamespace(status_code=403, text='non_agentic_blocked')

    monkeypatch.setattr(quality, 'time', SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setattr(quality, '_new_session', lambda: SimpleNamespace(post=post))
    with pytest.raises(quality.QualityRequestError, match='timeout') as error:
        quality._request_text('openai_chat', 'https://example.test', 'key', 'm', 'p')
    assert len(calls) == error.value.attempts == len(error.value.request_trace) == 1
    assert error.value.request_trace[0]['http_status'] == 403


def _mock_evaluation(monkeypatch, request):
    key = {"id": "key", "api_key": "local-test-key", "quality_scores": {"model-x": {
        "checked_at": "old", "score": 40, "history": [{"score": 30}]}}}
    vendor = {"id": "vendor", "api_url": "https://example.test/v1", "keys": [key]}
    monkeypatch.setattr(quality, "get_vendor", lambda _: vendor)
    monkeypatch.setattr(quality, "model_is_verified_usable", lambda *_: True)
    monkeypatch.setattr(quality, "effective_model_endpoints", lambda *_, **_options: ["openai_chat"])
    monkeypatch.setattr(quality, "vendor_headers", lambda _: {})
    monkeypatch.setattr(quality, "get_extra_headers", lambda: {})
    monkeypatch.setattr(quality, "set_extra_headers", lambda _: None)
    monkeypatch.setattr(quality, "get_probe_timeout", lambda: 9)
    monkeypatch.setattr(quality, "get_model_price", lambda _: {"input": 1, "output": 3, "known": True})
    saved = {}
    def save(_vendor_id, _key_id, _model_id, record, _snapshot):
        # Keep the small persistence contract used by production: return the
        # merged report, including the previous report's history entry.
        previous = key["quality_scores"]["model-x"]
        history = {"score": previous.get("score"), "job_id": previous.get("job_id")}
        merged = dict(record, history=[history])
        saved["record"] = merged
        return merged
    monkeypatch.setattr(quality, "update_model_quality_score", save)
    monkeypatch.setattr(quality, "_request_text", request)
    return key, saved


def test_evaluate_score_errors_and_history_are_explicit(monkeypatch):
    _key, saved = _mock_evaluation(monkeypatch, lambda *_: (_ for _ in ()).throw(requests.Timeout()))
    result = quality.evaluate_model_quality("vendor", "key", "model-x", profile="quick")
    assert result["status"] == "failed"
    assert result["score"] == 0
    assert result["error_count"] == 12
    assert result["identity_match"] is None
    assert {row["reason"] for row in result["results"]} == {"timeout", "consecutive_request_errors"}
    assert result['request_count'] == 3
    assert result['skipped_count'] == 9
    assert saved["record"]["history"][-1]["score"] == 40


def test_standard_chinese_suite_reports_all_cases_and_equal_dimension_weights(monkeypatch):
    sent = []
    def response(_endpoint, _url, _key, _model, prompt):
        sent.append(prompt)
        case = next(c for c in CASES if c['prompt'] == prompt)
        answer = json.dumps(case['expected'], ensure_ascii=False) if case['scorer']=='json' else str(case['expected'])
        if case['category'] == 'math':
            answer = '错误答案'
        return {'text': answer, 'response_model': 'model-x', 'latency_ms': 1,
                'truncated': False, 'finish_reason': 'stop', 'attempts': 1}
    _mock_evaluation(monkeypatch, response)
    report = quality.evaluate_model_quality('vendor', 'key', 'model-x', profile='standard')
    assert len(sent) == report['request_count'] == report['completed'] == 44
    assert report['correct'] == 32 and report['score'] == pytest.approx(83.3, abs=.1)
    assert report['benchmark_version'] == 4 and len(report['results']) == 44
    assert sum(bool(r['source']) for r in report['results']) == 20
    assert all(r['title'] for r in report['results'])


def test_nov12_partial_report_timeouts_and_job_correlation(monkeypatch):
    # Same case order as the recorded quick run. Current early-stop rules skip
    # python_alias after the last three timeouts; the historical run sent it.
    failed = {'deduction', 'multiply', 'python_slice', 'word_problem', 'json_extract', 'context_unknown'}
    def response(_endpoint, _url, _key, _model, prompt):
        case = next(c for c in CASES if c['prompt'] == prompt)
        if case['id'] in failed:
            raise requests.Timeout()
        answer = json.dumps(case['expected']) if case['scorer']=='json' else str(case['expected'])
        return {'text':answer, 'response_model':'model-x','latency_ms':1,'truncated':False,
                'finish_reason':'stop','attempts':1}

    key, saved = _mock_evaluation(monkeypatch,response)
    key['quality_scores']['model-x']['job_id'] = 'previous'
    quality.evaluate_model_quality('vendor','key','model-x', job_id='current', profile='quick')
    report = saved['record']
    assert report['job_id']=='current' and report['history'][-1]['job_id']=='previous'
    assert report['status']=='partial' and report['request_count']==11 and report['completed']==5
    assert {r['id'] for r in report['results'] if r['reason']=='timeout'}==failed
    assert report['results'][-1]['status']=='skipped' and report['results'][-1]['request_count']==0


def test_evaluate_truncation_is_not_correct_but_is_http_complete(monkeypatch):
    def response(_endpoint, _url, _key, _model, prompt):
        case = next(case for case in CASES if case["prompt"] == prompt)
        return {"text": json.dumps(case["expected"], ensure_ascii=False) if case["scorer"] == "json" else str(case["expected"]),
                "response_model": "model-x", "latency_ms": 25, "truncated": True,
                "finish_reason": "length", "input_tokens": 10, "output_tokens": 5, "attempts": 1}

    _mock_evaluation(monkeypatch, response)
    result = quality.evaluate_model_quality("vendor", "key", "model-x", profile="quick", repeats=2)
    assert result["status"] == "completed"
    assert result["completed"] == 24
    assert result["correct"] == 0
    assert result["truncated_count"] == 24
    assert result["reliability"] == 100
    assert result["identity_match"] is True
    assert result["consistency"] is None
    assert result["estimated_cost_usd"] == 0.0006


def test_repeated_answers_report_consistency_for_comparable_samples(monkeypatch):
    calls = {}

    def response(_endpoint, _url, _key, _model, prompt):
        case = next(case for case in CASES if case["prompt"] == prompt)
        calls[case["id"]] = calls.get(case["id"], 0) + 1
        answer = str(case["expected"])
        if case["scorer"] == "json":
            answer = json.dumps(case["expected"], ensure_ascii=False)
        if case["id"] == "literal" and calls[case["id"]] == 2:
            answer = "wrong"
        return {"text": answer, "response_model": "model-x", "latency_ms": 25,
                "truncated": False, "finish_reason": "stop", "input_tokens": 10,
                "output_tokens": 5, "attempts": 1}

    _mock_evaluation(monkeypatch, response)
    result = quality.evaluate_model_quality("vendor", "key", "model-x", profile="quick", repeats=2)
    assert result["consistency"] == round(11 / 12 * 100, 1)


def test_successful_retries_leave_cost_unknown_and_redact_metadata(monkeypatch):
    def response(*_):
        return {"text": "local-test-key", "response_model": "local-test-key", "latency_ms": 25,
                "truncated": False, "finish_reason": "local-test-key", "input_tokens": 10,
                "output_tokens": 5, "attempts": 2}

    _mock_evaluation(monkeypatch, response)
    result = quality.evaluate_model_quality("vendor", "key", "model-x")
    assert result["request_count"] == 2 * len(CASES)
    assert result["estimated_cost_usd"] is None
    assert not result["usage"]["complete"]
    assert "local-test-key" not in json.dumps(result)


def test_fingerprint_values_are_redacted_and_aggregated(monkeypatch):
    def response(*_):
        return {"text": "ok", "response_model": "model-x", "latency_ms": 25,
                "truncated": False, "finish_reason": "stop", "input_tokens": 10,
                "output_tokens": 5, "attempts": 1,
                "fingerprint": {"system_fingerprint": "local-test-key", "response_id": "resp-1",
                                "service_tier": "tier", "headers": {"x-request-id": "local-test-key"}}}

    _mock_evaluation(monkeypatch, response)
    result = quality.evaluate_model_quality("vendor", "key", "model-x")
    assert result["results"][0]["fingerprint"]["system_fingerprint"] == "[redacted]"
    assert result["results"][0]["fingerprint"]["headers"]["x-request-id"] == "[redacted]"
    assert result["fingerprints"] == [{"system_fingerprint": "[redacted]", "response_id": "resp-1",
                                        "service_tier": "tier", "headers": {"x-request-id": "[redacted]"}}]


def test_quality_api_validates_options_and_report_route_isolated():
    app.config["TESTING"] = True
    client = app.test_client()
    for body in ({"repeats": True}, {"profile": "leaderboard"}, {"repeats": 3}):
        response = client.post("/api/vendors/no/keys/no/models/no/quality", json=body)
        assert response.status_code == 400
    response = client.post("/api/vendors/no/keys/no/models/no/quality", data="{", content_type="application/json")
    assert response.status_code == 400
    response = client.get("/api/vendors/no/keys/no/models/no/quality")
    assert response.status_code == 404
    catalog = client.get("/api/models/quality-catalog").get_json()
    assert "quick" not in catalog["benchmark"]["profiles"]
    assert catalog["benchmark"]["profiles"]["standard"]["cases"] == len(CASES)
