from datetime import datetime, timedelta, timezone

from core.endpoints import model_capability_record, request_capability_match, request_requirements


def _stamp(age_seconds=0):
    return (datetime.now(timezone.utc) - timedelta(seconds=age_seconds)).isoformat()


def test_metadata_overrides_family_inference_and_exposes_limits():
    key = {
        "models": [{
            "id": "gpt-4o",
            "input_modalities": ["text"],
            "context_window": 128000,
            "max_output_tokens": 4096,
            "tool_calling": True,
        }],
    }
    record = model_capability_record({"provider": "openai"}, key, "gpt-4o")
    assert record["inputs"]["image"] == {"supported": False, "source": "metadata"}
    assert record["features"]["tool_calling"] == {"supported": True, "source": "metadata"}
    assert record["limits"]["context_window"] == {"value": 128000, "source": "metadata"}
    assert record["evidence"]["status"] == "declared"


def test_old_string_inventory_uses_inference_without_claiming_verification():
    record = model_capability_record({"provider": "openai"}, {"models": ["gpt-4o"]}, "gpt-4o")
    assert record["inputs"]["image"] == {"supported": True, "source": "family"}
    assert record["features"]["tool_calling"]["supported"] is None
    assert record["evidence"]["status"] == "inferred"
    assert request_capability_match(record, inputs=["image"])["unknown"] == ["inputs.image"]


def test_fresh_endpoint_probe_is_recorded_but_stale_probe_is_not_verified():
    key = {
        "models": ["model"],
        "endpoint_capabilities": {
            "model": {
                "checked_at": _stamp(),
                "detected": ["openai_chat"],
                "checks": {"openai_chat": {"healthy": True, "checked_at": _stamp()}},
            },
        },
    }
    fresh = model_capability_record({"provider": "openai"}, key, "model")
    assert fresh["endpoints"]["verified"] == ["openai_chat"]
    assert fresh["evidence"]["status"] == "verified"
    key["endpoint_capabilities"]["model"]["checks"]["openai_chat"]["checked_at"] = _stamp(3 * 24 * 60 * 60)
    stale = model_capability_record({"provider": "openai"}, key, "model")
    assert stale["endpoints"]["verified"] == []
    assert stale["evidence"]["status"] == "inferred"


def test_request_match_distinguishes_missing_and_unknown_capabilities():
    key = {"models": [{"id": "text", "input_modalities": ["text"]}]}
    record = model_capability_record({}, key, "text")
    assert request_capability_match(record, inputs=["image"])["missing"] == ["inputs.image"]
    result = request_capability_match(record, features=["tool_calling"])
    assert result["matches"] is False
    assert result["unknown"] == ["features.tool_calling"]


def test_request_requirements_detects_explicit_media_and_optional_features():
    body = {
        "messages": [{
            "role": "user",
            "content": [{"type": "text", "text": "look"}, {"type": "image_url", "image_url": {"url": "x"}}],
        }],
        "tools": [{"type": "function", "function": {"name": "status"}}],
        "response_format": {"type": "json_schema", "json_schema": {"name": "answer"}},
    }
    assert request_requirements(body) == {
        "inputs": ["image"],
        "outputs": [],
        "features": ["structured_output", "tool_calling"],
    }
