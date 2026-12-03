import json
import socket

import pytest

from scripts.provider_matrix_plan import build_plan, main


def test_plan_is_explicit_and_contains_no_secret_or_network_execution():
    plan = build_plan("openai", "gpt-test", ["chat", "stream", "tools"])
    assert plan["real_execution"] is False
    assert plan["network_requests_made"] == 0
    assert plan["estimated_requests"] == 3
    assert all(item["auth"]["value_in_plan"] is False for item in plan["operations"])
    assert all(item["status"] == "unverified" for item in plan["evidence_template"])


def test_plan_uses_provider_wire_paths_and_media_confirmation():
    plan = build_plan("freeai", "sdxl", ["chat", "image"])
    routes = {item["name"]: item["expected_route"] for item in plan["operations"]}
    assert routes["chat"].endswith("/v1/chat/")
    assert routes["image"].endswith("/v1/image/generate/")
    assert plan["cost_confirmation_required"] is True


def test_video_plan_counts_polling_budget_and_marks_confirmation():
    plan = build_plan("openai", "sora-test", ["video"])
    assert plan["estimated_requests"] == 3
    assert plan["operations"][0]["requires_cost_confirmation"] is True
    assert "ambiguous timeout" in plan["operations"][0]["notes"]


def test_plan_rejects_unknown_provider_or_operation():
    with pytest.raises(ValueError, match="unknown provider"):
        build_plan("missing", "model", ["chat"])
    with pytest.raises(ValueError, match="unknown operation"):
        build_plan("openai", "model", ["quality"])


def test_cli_output_is_json_and_does_not_open_sockets(capsys, monkeypatch):
    def blocked(*args, **kwargs):
        raise AssertionError("provider plan must not open sockets")

    monkeypatch.setattr(socket, "socket", blocked)
    assert main(["--provider", "anthropic", "--model", "claude-test", "--operations", "messages"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["network_requests_made"] == 0
    assert payload["operations"][0]["expected_route"].endswith("/v1/messages")
