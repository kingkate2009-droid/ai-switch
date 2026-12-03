import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from test_gateway import inventory

from core.gateway_protocols import (
    UnsupportedConversion,
    convert_request,
    decode_response,
    encode_response,
    response_events,
)


class _GeminiHandler(BaseHTTPRequestHandler):
    requests = []

    def do_POST(self):
        size = int(self.headers.get("Content-Length", "0"))
        self.requests.append({
            "path": self.path,
            "key": self.headers.get("x-goog-api-key"),
            "body": json.loads(self.rfile.read(size) or b"{}"),
        })
        payload = {"candidates": [{"content": {"role": "model", "parts": [{"text": "local Gemini"}]}, "finishReason": "STOP"}], "usageMetadata": {"promptTokenCount": 2, "candidatesTokenCount": 3}}
        is_stream = self.path.endswith(':streamGenerateContent?alt=sse')
        if self.path not in ('/v1beta/models/gemini-test:generateContent',
                             '/v1beta/models/gemini-test:streamGenerateContent?alt=sse'):
            self.send_error(404)
            return
        encoded = (('data: ' + json.dumps(payload) + '\n\n') if is_stream else json.dumps(payload)).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream" if is_stream else "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def log_message(self, *_args):
        return


def chat_request(stream=False):
    return {
        "model": "public-group",
        "stream": stream,
        "messages": [
            {"role": "system", "content": "Be concise."},
            {"role": "user", "content": [{"type": "text", "text": "Use the tool."}, {
                "type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"},
            }]},
            {"role": "assistant", "content": None, "tool_calls": [{
                "id": "call-1", "type": "function", "function": {
                    "name": "lookup", "arguments": '{"q":"status"}',
                },
            }]},
            {"role": "tool", "tool_call_id": "call-1", "content": "ready"},
        ],
        "tools": [{"type": "function", "function": {
            "name": "lookup", "description": "Look up status", "parameters": {
                "type": "object", "properties": {"q": {"type": "string"}},
            },
        }}],
        "tool_choice": {"type": "function", "function": {"name": "lookup"}},
        "temperature": 0.2,
        "max_tokens": 80,
    }


def test_chat_to_gemini_preserves_image_tool_ids_and_limits():
    payload = convert_request(chat_request(), "openai_chat", "gemini_generate", "gemini-test")
    assert payload["model"] == "gemini-test"
    assert payload["contents"][0]["role"] == "user"
    assert payload["contents"][0]["parts"][1]["inlineData"]["mimeType"] == "image/png"
    function_calls = [p["functionCall"] for item in payload["contents"] for p in item["parts"] if "functionCall" in p]
    function_results = [p["functionResponse"] for item in payload["contents"] for p in item["parts"] if "functionResponse" in p]
    assert function_calls[0]["id"] == "call-1"
    assert function_results[0]["id"] == "call-1"
    assert payload["tools"][0]["functionDeclarations"][0]["name"] == "lookup"
    assert payload["generationConfig"] == {"temperature": 0.2, "maxOutputTokens": 80}
    assert payload["toolConfig"]["functionCallingConfig"]["allowedFunctionNames"] == ["lookup"]


def test_gemini_to_anthropic_converts_native_content():
    body = {
        "model": "gemini-test",
        "contents": [{"role": "user", "parts": [{"text": "hello"}, {
            "inlineData": {"mimeType": "image/jpeg", "data": "AQI="},
        }]}],
        "generationConfig": {"maxOutputTokens": 12},
    }
    payload = convert_request(body, "gemini_generate", "anthropic_messages", "claude-test")
    assert payload["model"] == "claude-test"
    assert payload["max_tokens"] == 12
    assert payload["messages"][0]["content"][1]["source"] == {
        "type": "base64", "media_type": "image/jpeg", "data": "AQI="
    }


def test_gemini_tool_config_preserves_function_selection():
    body = {
        "model": "gemini-test",
        "contents": [{"role": "user", "parts": [{"text": "hello"}]}],
        "tools": [{"functionDeclarations": [{"name": "lookup", "parameters": {"type": "object"}}]}],
        "toolConfig": {"functionCallingConfig": {"mode": "ANY", "allowedFunctionNames": ["lookup"]}},
    }
    payload = convert_request(body, "gemini_generate", "openai_chat", "gpt-test")
    assert payload["tool_choice"] == {"type": "function", "function": {"name": "lookup"}}


def test_tool_call_response_converts_to_openai_and_stream_events():
    upstream = {
        "candidates": [{"content": {"role": "model", "parts": [{
            "functionCall": {"id": "call-9", "name": "lookup", "args": {"q": "x"}},
        }]}, "finishReason": "STOP"}],
        "usageMetadata": {"promptTokenCount": 4, "candidatesTokenCount": 3},
    }
    portable = decode_response(upstream, "gemini_generate")
    result = encode_response(portable, "openai_chat", "gpt-test")
    assert result["choices"][0]["finish_reason"] == "tool_calls"
    call = result["choices"][0]["message"]["tool_calls"][0]
    assert call["id"] == "call-9"
    assert json.loads(call["function"]["arguments"]) == {"q": "x"}
    events = b"".join(response_events(result, "openai_chat"))
    assert b"tool_calls" in events and events.endswith(b"data: [DONE]\n\n")


def test_responses_incomplete_max_tokens_is_convertible():
    upstream = {
        "status": "incomplete",
        "incomplete_details": {"reason": "max_output_tokens"},
        "output": [{"type": "message", "content": [{"type": "output_text", "text": "partial"}]}],
        "usage": {"input_tokens": 2, "output_tokens": 5},
    }
    portable = decode_response(upstream, "openai_responses")
    assert portable["reason"] == "length"
    assert encode_response(portable, "anthropic_messages", "claude-test")["stop_reason"] == "max_tokens"


@pytest.mark.parametrize("source,target", [
    ("openai_chat", "anthropic_messages"),
    ("openai_chat", "openai_responses"),
    ("anthropic_messages", "gemini_generate"),
    ("gemini_generate", "openai_chat"),
])
def test_conversion_matrix_has_a_real_text_path(source, target):
    if source == "openai_chat":
        body = {"model": "m", "messages": [{"role": "user", "content": "hello"}]}
    elif source == "anthropic_messages":
        body = {"model": "m", "max_tokens": 32, "messages": [{"role": "user", "content": [{"type": "text", "text": "hello"}]}]}
    else:
        body = {"model": "m", "contents": [{"role": "user", "parts": [{"text": "hello"}]}]}
    payload = convert_request(body, source, target, "target-model")
    assert payload["model"] == "target-model"


def test_unsupported_reasoning_is_rejected_instead_of_dropped():
    with pytest.raises(UnsupportedConversion):
        convert_request({"model": "m", "messages": [{"role": "assistant", "content": [{"type": "reasoning", "text": "hidden"}]}]}, "openai_chat", "gemini_generate", "m")


@pytest.mark.parametrize('stream', [False, True])
def test_public_gemini_route_uses_native_wire_shape(inventory, monkeypatch, stream):
    import app as module
    from core import gateway as gateway_module

    downstream, vendor, keys, _ = inventory
    vendor.update({"api_url": "", "proxy_target": "http://127.0.0.1:0", "provider": "google", "endpoint_type": "google"})
    keys["1"]["models"] = ["gemini-test"]
    downstream["routes"] = [{"vendor_id": "v", "key_id": "1", "models": ["gemini-test"]}]
    monkeypatch.setattr(module, "_record_proxy_usage", lambda *args, **kwargs: None)
    monkeypatch.setattr(gateway_module, "effective_model_endpoints", lambda *args: ["gemini_generate"])
    _GeminiHandler.requests = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), _GeminiHandler)
    vendor["proxy_target"] = f"http://127.0.0.1:{server.server_port}/v1beta"
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        action = 'streamGenerateContent' if stream else 'generateContent'
        response = module.app.test_client().post(
            "/v1beta/models/gemini-test:" + action,
            json={"contents": [{"role": "user", "parts": [{"text": "hello"}]}]},
            headers={"x-goog-api-key": "downstream-secret"},
        )
        assert response.status_code == 200
        if stream:
            assert b'local Gemini' in response.get_data()
            assert gateway_module.traces()[0]['status'] == 'success'
        else:
            assert response.get_json()["candidates"][0]["content"]["parts"][0]["text"] == "local Gemini"
        assert len(_GeminiHandler.requests) == 1
        sent = _GeminiHandler.requests[0]
        assert sent["path"] == "/v1beta/models/gemini-test:" + action + ('?alt=sse' if stream else '')
        assert sent["key"] == "private-1"
        assert sent["body"] == {"contents": [{"role": "user", "parts": [{"text": "hello"}]}]}
        monkeypatch.setattr(module, "is_read_only", lambda: True)
        blocked = module.app.test_client().post(
            "/api/v1beta/models/gemini-test:generateContent",
            json={"contents": [{"role": "user", "parts": [{"text": "blocked"}]}]},
            headers={"x-goog-api-key": "downstream-secret"},
        )
        assert blocked.status_code == 403
    finally:
        server.shutdown()
        server.server_close()
        worker.join(2)
