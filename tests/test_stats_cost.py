import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

import pytest

from app import app, _record_proxy_usage
from core import data, pricing, usage_import


@pytest.fixture(autouse=True)
def clear_rates():
    pricing.clear_pricing_cache()
    yield
    pricing.clear_pricing_cache()


def test_proxy_stats_prefers_reported_cost_and_marks_fallback_as_estimated(monkeypatch):
    vendor = {"id": "v", "name": "Vendor", "provider": "test"}
    key = {"id": "k", "name": "Key"}
    monkeypatch.setattr(pricing, "get_user_pricing", lambda: {
        "sample-model": {"input": 2.0, "output": 10.0},
    })

    _record_proxy_usage(vendor, key, json.dumps({"usage": {
        "prompt_tokens": 1_000_000, "completion_tokens": 100_000, "total_tokens": 1_100_000,
        "cost": {"total": 0.73},
    }}).encode(), 10, model="sample-model")
    _record_proxy_usage(vendor, key, json.dumps({"usage": {
        "prompt_tokens": 1_000_000, "completion_tokens": 100_000, "total_tokens": 1_100_000,
    }}).encode(), 10, model="sample-model")

    records = data.get_usage_records(auto_import=False)
    by_cost = {r["cost"]: r for r in records}
    assert set(by_cost) == {0.73, 3.0}
    assert by_cost[0.73].get("_cost_estimated") is None
    assert by_cost[3.0]["_cost_estimated"] is True


def test_stats_totals_groupings_and_charts_agree_on_usd_cost(monkeypatch):
    monkeypatch.setattr(pricing, "get_user_pricing", lambda: {
        "model-a": {"input": 2.0, "output": 10.0},
    })
    data.add_usage_record({
        "timestamp": "2026-11-27T10:00:00+00:00", "vendor_id": "v1", "vendor_name": "Vendor 1",
        "key_id": "k1", "key_name": "Key 1", "provider": "p1", "model": "model-a",
        "prompt_tokens": 1_000_000, "completion_tokens": 100_000, "total_tokens": 1_100_000,
        "cost": 0.73, "_cost_reported": True, "success": True, "source": "proxy",
    })
    data.add_usage_record({
        "timestamp": "2026-11-27T11:00:00+00:00", "vendor_id": "v2", "vendor_name": "Vendor 2",
        "key_id": "k2", "key_name": "Key 2", "provider": "p2", "model": "model-a",
        "prompt_tokens": 500_000, "completion_tokens": 50_000, "total_tokens": 550_000,
        "cost": 0, "success": False, "source": "openclaw",
    })

    client = app.test_client()
    response = client.get("/api/stats?from=2026-11-27T00:00:00&to=2026-11-27T23:59:59&group_by=model")
    assert response.status_code == 200
    payload = response.get_json()
    assert payload["total"]["total_cost"] == 2.23
    assert payload["total"]["cost_estimated_count"] == 1
    assert payload["total"]["cost_reported_count"] == 1
    assert payload["total"]["cost_source_unknown_count"] == 0
    assert payload["summary"][0]["total_cost"] == 2.23
    assert payload["summary"][0]["total_tokens"] == 1_650_000
    assert payload["charts"]["daily"]["count"] == [2]
    assert payload["charts"]["models"]["count"] == [2]


def test_native_importers_distinguish_reported_from_estimated_cost(monkeypatch):
    monkeypatch.setattr(pricing, "get_user_pricing", lambda: {
        "model-a": {"input": 2.0, "output": 10.0},
    })
    openclaw_reported = usage_import._extract_from_line({
        "type": "message", "id": "oc-reported", "timestamp": "2026-11-27T10:00:00Z",
        "message": {"role": "assistant", "model": "model-a", "usage": {
            "input": 1000, "output": 100, "totalTokens": 1100, "cost": {"total": 0.01},
        }},
    })
    openclaw_estimated = usage_import._extract_from_line({
        "type": "message", "id": "oc-estimated", "timestamp": "2026-11-27T10:00:00Z",
        "message": {"role": "assistant", "model": "model-a", "usage": {
            "input": 1000, "output": 100, "totalTokens": 1100,
        }},
    })
    opencode_reported = usage_import._extract_opencode_message("op-reported", {
        "role": "assistant", "modelID": "model-a", "tokens": {"input": 1000, "output": 100}, "cost": 0.01,
    })
    opencode_estimated = usage_import._extract_opencode_message("op-estimated", {
        "role": "assistant", "modelID": "model-a", "tokens": {"input": 1000, "output": 100},
    })
    assert openclaw_reported["cost"] == opencode_reported["cost"] == 0.01
    assert openclaw_reported["_cost_reported"] and opencode_reported["_cost_reported"]
    assert openclaw_estimated["cost"] == opencode_estimated["cost"] == pytest.approx(0.003)
    assert openclaw_estimated["_cost_estimated"] and opencode_estimated["_cost_estimated"]
    assert not openclaw_estimated["_cost_reported"] and not opencode_estimated["_cost_reported"]


def test_codex_rollout_usage_is_imported_once_and_cached_input_is_not_overpriced(tmp_path, monkeypatch):
    from core import native_monitoring
    now = datetime.now(timezone.utc).isoformat()
    home = tmp_path / "codex"
    home.mkdir()
    rollout = home / "rollout.jsonl"
    rollout.write_text("\n".join([
        json.dumps({"type": "token_usage_record", "ordinal": 12, "timestamp": now, "payload": {
            "usage": {"input_tokens": 1_000_000, "cached_input_tokens": 800_000,
                      "output_tokens": 100_000, "reasoning_output_tokens": 20_000,
                      "total_tokens": 1_120_000},
        }}),
        json.dumps({"type": "event_msg", "ordinal": 13, "timestamp": now, "payload": {
            "info": {"total_token_usage": {"total_tokens": 9_999_999}},
        }}),
    ]) + "\n", encoding="utf-8")
    db = home / "state_5.sqlite"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE threads (id TEXT, rollout_path TEXT, model_provider TEXT, model TEXT, updated_at INTEGER)")
    con.execute("INSERT INTO threads VALUES (?, ?, ?, ?, ?)",
                ("thread-fixture", str(rollout), "fixture-provider", "gpt-6-astra", int(datetime.now(timezone.utc).timestamp())))
    con.commit()
    con.close()
    monkeypatch.setattr(native_monitoring, "_vendor_key_index", lambda: {
        "fixture-provider": {"vendor_id": "v", "vendor_name": "Vendor", "key_id": "k", "key_name": "Key"},
    })

    first = usage_import.import_codex_usage(home=home, state_db_path=db)
    assert first["added"] == 1
    record = next(r for r in data.get_usage_records(auto_import=False) if r.get("source") == "codex_cli")
    assert record["model"] == "gpt-6-astra"
    assert record["prompt_tokens"] == 1_000_000
    assert record["uncached_input_tokens"] == 200_000
    assert record["cached_input_tokens"] == 800_000
    assert record["completion_tokens"] == 100_000  # reasoning is included in output
    assert record["reasoning_tokens"] == 20_000
    assert record["cost"] == pytest.approx(7.0)
    assert record["_cost_estimated"] is True and record["_cost_reported"] is False
    assert record["vendor_id"] == "v" and record["key_id"] == "k"
    assert usage_import.import_codex_usage(home=home, state_db_path=db)["added"] == 0


def test_codex_stats_api_keeps_local_day_and_exposes_unpriced_cache(monkeypatch):
    monkeypatch.setattr(pricing, "get_user_pricing", lambda: {
        "gpt-6-astra": {"input": 10.0, "output": 50.0},
    })
    data.add_usage_record({
        "timestamp": "2026-12-01T23:45:00.000000", "source": "codex_cli", "source_id": "codex_cli:t:1",
        "model": "gpt-6-astra", "provider": "codex-provider", "total_tokens": 1_120_000,
        "prompt_tokens": 1_000_000, "uncached_input_tokens": 200_000, "cached_input_tokens": 800_000,
        "completion_tokens": 100_000, "reasoning_tokens": 20_000, "cost": 7.0,
        "_cost_estimated": True, "_cost_reported": False,
    })
    payload = app.test_client().get(
        "/api/stats?from=2026-12-01T00:00:00&to=2026-12-01T23:59:59&group_by=source&source=codex_cli"
    ).get_json()
    assert payload["total"]["count"] == 1
    assert payload["total"]["total_cost"] == 7.0
    assert payload["total"]["cost_estimated"] is True
    assert payload["total"]["cost_reported_count"] == 0
    assert payload["total"]["unpriced_cache_tokens"] == 800_000
    assert payload["summary"][0]["cached_input_tokens"] == 800_000
    assert payload["summary"][0]["unpriced_cache_tokens"] == 800_000


def test_codex_rollout_day_boundary_finds_exact_first_current_day_line():
    import io
    rows = [
        {"timestamp": "2026-11-30T15:59:59Z"},  # local date 2026-11-30
        {"timestamp": "2026-11-30T16:00:00Z"},  # local date 2026-12-01
        {"timestamp": "2026-12-01T00:00:01Z"},
    ]
    content = b"".join(json.dumps(row).encode() + b"\n" for row in rows)
    stream = io.BytesIO(content)
    offset = usage_import._codex_day_boundary(stream, len(content), "2026-12-01")
    assert content[offset:] == content[content.index(b'{"timestamp": "2026-11-30T16:00:00Z"}'):]


def test_concurrent_import_appends_preserve_all_distinct_usage_rows():
    def append(index):
        return data._append_usage_records([{
            "source": "codex_cli", "source_id": f"codex_cli:thread:{index}",
            "timestamp": "2026-12-02T09:00:00", "model": "gpt-6-astra", "total_tokens": index + 1,
        }], deduplicate=True)

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(append, range(32)))
    records = [r for r in data.get_usage_records(auto_import=False) if r.get("source") == "codex_cli"]
    assert len(records) == 32
    assert len({r["source_id"] for r in records}) == 32
    assert len({r["id"] for r in records}) == 32


def test_stats_time_filter_excludes_records_outside_requested_day(monkeypatch):
    monkeypatch.setattr(pricing, "get_user_pricing", lambda: {
        "model-a": {"input": 2.0, "output": 10.0},
    })
    for day, cost in (("2026-11-26", 0.4), ("2026-11-27", 0.7), ("2026-11-28", 0.9)):
        data.add_usage_record({
            "timestamp": f"{day}T10:00:00+00:00", "vendor_id": "v", "vendor_name": "Vendor",
            "provider": "p", "model": "model-a", "prompt_tokens": 1, "completion_tokens": 1,
            "total_tokens": 2, "cost": cost, "success": True, "source": "proxy",
        })
    result = app.test_client().get(
        "/api/stats?from=2026-11-27T00:00:00&to=2026-11-27T23:59:59&group_by=source"
    )
    assert result.status_code == 200
    payload = result.get_json()
    assert payload["total"]["count"] == 1
    assert payload["total"]["total_cost"] == 0.7
    assert payload["summary"][0]["total_cost"] == 0.7
    assert payload["charts"]["daily"]["labels"] == ["2026-11-27"]


def test_legacy_positive_cost_is_not_misrepresented_as_reported():
    data.add_usage_record({
        "timestamp": "2026-11-27T10:00:00+00:00", "vendor_id": "v", "vendor_name": "Vendor",
        "provider": "p", "model": "legacy-model", "prompt_tokens": 1, "completion_tokens": 1,
        "total_tokens": 2, "cost": 0.8, "success": True, "source": "proxy",
    })
    result = app.test_client().get("/api/stats?from=2026-11-27T00:00:00&to=2026-11-27T23:59:59")
    total = result.get_json()["total"]
    assert total["total_cost"] == 0.8
    assert total["cost_reported_count"] == 0
    assert total["cost_source_unknown_count"] == 1


def test_pricing_api_saves_single_model_override_and_invalidates_lookup_cache():
    client = app.test_client()
    saved = client.post("/api/pricing", json={"pricing": {
        "provider/custom-model": {"input": 0.25, "output": 1.75},
    }})
    assert saved.status_code == 200
    assert saved.get_json()["user"]["provider/custom-model"] == {"input": 0.25, "output": 1.75}
    assert pricing.get_model_price("provider/custom-model")["input"] == 0.25
    assert pricing.estimate_cost("provider/custom-model", 1_000_000, 1_000_000) == 2.0


@pytest.mark.parametrize("rate", [-1, float("inf"), float("nan")])
def test_pricing_api_rejects_negative_or_nonfinite_rates(rate):
    response = app.test_client().post("/api/pricing", json={
        "pricing": {"model-a": {"input": rate, "output": 1}},
    })
    assert response.status_code == 400


def test_pricing_catalog_has_auditable_verified_sources_and_estimates(monkeypatch):
    client = app.test_client()
    response = client.get('/api/pricing')
    assert response.status_code == 200
    payload = response.get_json()
    assert len(payload['builtin']) >= 100
    for model in ('gpt-5.2', 'claude-opus-5-5', 'grok-4.7', 'gemini-4-carbon',
                  'deepseek-flash', 'qwen4-max', 'glm-5.3', 'doubao-seed-2.1-pro',
                  'minimax-m3', 'kimi-k3.1-pro', 'mimo-v2.6-pro'):
        source = payload['sources'][model]
        assert source['url'].startswith('https://')
        assert source['verified_on'] in ('2026-11-18', '2026-11-27')
        assert source['region'] and source['tier']
        assert payload['builtin'][model]['input'] > 0
        assert pricing.get_model_price('provider/' + model)['known'] is True
    assert pricing.estimate_cost('gpt-5.2', 1_000_000, 1_000_000) == 15.75
    assert payload['sources']['doubao-seed-2.1-pro']['fx']['cny_per_usd'] == 6.7075
    assert payload['sources']['mimo-v2.6-pro']['verified_on'] == '2026-11-18'
    assert 'ernie-5.0' in payload['builtin']
    assert 'hy4' in payload['builtin']


@pytest.mark.parametrize('route,payload', [
    ('/api/settings', {'pricing': {'x': {'input': -1, 'output': 2}}}),
    ('/api/settings', {'pricing': {'x': {'input': 'NaN', 'output': 2}}}),
    ('/api/settings', {'pricing': {'x': {'input': True, 'output': 2}}}),
    ('/api/pricing', {'pricing': {'x': {'input': 1, 'output': float('inf')}}}),
    ('/api/pricing', {'pricing': {'x': {'input': 1}}}),
])
def test_pricing_write_routes_reject_invalid_rates(route, payload):
    response = app.test_client().post(route, json=payload)
    assert response.status_code == 400


@pytest.mark.parametrize('body', ['[]', 'null', '{invalid'])
def test_settings_pricing_rejects_non_object_or_invalid_json(body):
    response = app.test_client().post('/api/settings', data=body, content_type='application/json')
    assert response.status_code == 400


@pytest.mark.parametrize("reported", [0, -1, "invalid", float("inf")])
def test_proxy_invalid_or_zero_reported_cost_uses_estimate(reported, monkeypatch):
    monkeypatch.setattr(pricing, "get_user_pricing", lambda: {
        "sample-model": {"input": 2.0, "output": 10.0},
    })
    _record_proxy_usage({"id": "v", "name": "Vendor", "provider": "test"}, {"id": "k"},
        json.dumps({"usage": {"prompt_tokens": 1000, "completion_tokens": 100,
                               "cost": reported}}).encode(), 10, model="sample-model")
    record = data.get_usage_records(auto_import=False)[0]
    assert record["cost"] == pytest.approx(0.003)
    assert record["_cost_estimated"] is True
