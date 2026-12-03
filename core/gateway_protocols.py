"""Loss-aware gateway adapters. Native requests bypass conversion entirely.

The portable subset is explicit: unsupported fields raise before dispatch instead
of silently changing a request. No adapter fetches image URLs or executes tools.
"""
from __future__ import annotations

import copy
import json
import time
import uuid

PROTOCOLS = ("openai_chat", "openai_responses", "anthropic_messages", "gemini_generate")


class UnsupportedConversion(ValueError):
    pass


def fields(obj, allowed, context):
    if not isinstance(obj, dict):
        raise UnsupportedConversion(context + " must be an object")
    if set(obj) - set(allowed):
        # Do not echo arbitrary field names or values into diagnostics.
        raise UnsupportedConversion("Unsupported fields in " + context)


def array(value, context):
    if not isinstance(value, list):
        raise UnsupportedConversion(context + " must be an array")
    return value


def text(value, context):
    if not isinstance(value, str):
        raise UnsupportedConversion(context + " must be a string")
    return value


def arguments(value):
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            raise UnsupportedConversion("Tool arguments must be a JSON object") from None
    if not isinstance(value, dict):
        raise UnsupportedConversion("Tool arguments must be a JSON object")
    return value


def blocks(value, protocol):
    if isinstance(value, str):
        return [{"kind": "text", "text": value}]
    out = []
    for part in array(value, "content"):
        if not isinstance(part, dict):
            raise UnsupportedConversion("Invalid content block")
        kind = part.get("type")
        if protocol == "gemini_generate":
            if "text" in part:
                fields(part, {"text"}, "Gemini text (thoughts/signatures require native routing)")
                out.append({"kind": "text", "text": text(part["text"], "text")})
            elif "inlineData" in part:
                fields(part, {"inlineData"}, "Gemini image")
                data = part["inlineData"]
                fields(data, {"mimeType", "data"}, "inlineData")
                if not str(data.get("mimeType", "")).startswith("image/"):
                    raise UnsupportedConversion("Only image inlineData can be converted")
                out.append({"kind": "image", "url": "data:" + data["mimeType"] + ";base64," + text(data.get("data"), "image data")})
            elif "functionCall" in part:
                fields(part, {"functionCall"}, "Gemini tool call (signatures require native routing)")
                call = part["functionCall"]
                fields(call, {"id", "name", "args"}, "functionCall")
                out.append({"kind": "call", "id": call.get("id") or "call_" + uuid.uuid4().hex,
                            "name": text(call.get("name"), "tool name"), "args": arguments(call.get("args", {}))})
            elif "functionResponse" in part:
                fields(part, {"functionResponse"}, "Gemini tool result")
                result = part["functionResponse"]
                fields(result, {"id", "name", "response"}, "functionResponse")
                out.append({"kind": "result", "id": result.get("id"), "name": result.get("name"),
                            "text": json.dumps(arguments(result.get("response")), ensure_ascii=False)})
            else:
                raise UnsupportedConversion("Unsupported Gemini content block")
        elif kind in ("text", "input_text", "output_text"):
            fields(part, {"type", "text"}, "text block")
            out.append({"kind": "text", "text": text(part.get("text"), "text")})
        elif kind in ("image_url", "input_image"):
            fields(part, {"type", "image_url", "detail"}, "image block")
            image = part.get("image_url")
            detail = part.get("detail", "auto")
            if isinstance(image, dict):
                fields(image, {"url", "detail"}, "image URL")
                detail = image.get("detail", detail)
                image = image.get("url")
            if detail != "auto":
                raise UnsupportedConversion("Explicit image detail requires native routing")
            out.append({"kind": "image", "url": text(image, "image URL")})
        elif kind == "image":
            fields(part, {"type", "source"}, "Anthropic image")
            source = part.get("source")
            if not isinstance(source, dict):
                raise UnsupportedConversion("Invalid image source")
            if source.get("type") == "base64":
                fields(source, {"type", "media_type", "data"}, "image source")
                out.append({"kind": "image", "url": "data:" + text(source.get("media_type"), "media type") + ";base64," + text(source.get("data"), "image data")})
            elif source.get("type") == "url":
                fields(source, {"type", "url"}, "image source")
                out.append({"kind": "image", "url": text(source.get("url"), "image URL")})
            else:
                raise UnsupportedConversion("Unsupported image source")
        elif kind == "tool_use":
            fields(part, {"type", "id", "name", "input"}, "tool use")
            out.append({"kind": "call", "id": text(part.get("id"), "tool ID"),
                        "name": text(part.get("name"), "tool name"), "args": arguments(part.get("input"))})
        elif kind == "tool_result":
            fields(part, {"type", "tool_use_id", "content"}, "tool result")
            result = blocks(part.get("content", ""), protocol)
            if any(p["kind"] != "text" for p in result):
                raise UnsupportedConversion("Only text tool results can be converted")
            out.append({"kind": "result", "id": text(part.get("tool_use_id"), "tool ID"),
                        "text": "".join(p["text"] for p in result)})
        else:
            raise UnsupportedConversion("Unsupported content block (reasoning requires native routing)")
    return out


def decode_request(body, protocol):
    common = {"model", "stream", "temperature", "top_p", "tools", "tool_choice"}
    extras = {
        "openai_chat": {"messages", "max_tokens", "max_completion_tokens", "stop", "n", "stream_options"},
        "openai_responses": {"input", "instructions", "max_output_tokens", "store"},
        "anthropic_messages": {"messages", "system", "max_tokens", "stop_sequences"},
        "gemini_generate": {"contents", "systemInstruction", "generationConfig", "toolConfig"},
    }
    fields(body, common | extras[protocol], "request; advanced options require native routing")
    if body.get("n", 1) != 1 or body.get("store", False) is not False:
        raise UnsupportedConversion("Multiple candidates and stored responses require native routing")
    if "stream_options" in body:
        fields(body["stream_options"], {"include_usage"}, "stream options")
    messages = []
    system = body.get("system", body.get("instructions"))
    if protocol == "gemini_generate" and "systemInstruction" in body:
        fields(body["systemInstruction"], {"parts", "role"}, "systemInstruction")
        system = body["systemInstruction"].get("parts")
    if system is not None:
        messages.append({"role": "system", "blocks": blocks(system, protocol)})
    source = body.get("contents" if protocol == "gemini_generate" else "input" if protocol == "openai_responses" else "messages")
    if isinstance(source, str) and protocol == "openai_responses":
        source = [{"role": "user", "content": source}]
    for item in array(source, "conversation"):
        if not isinstance(item, dict):
            raise UnsupportedConversion("Invalid message")
        if protocol == "openai_responses" and item.get("type") in ("function_call", "function_call_output"):
            if item["type"] == "function_call":
                fields(item, {"type", "call_id", "name", "arguments"}, "function call")
                messages.append({"role": "assistant", "blocks": [{"kind": "call", "id": text(item.get("call_id"), "call ID"), "name": text(item.get("name"), "tool name"), "args": arguments(item.get("arguments"))}]})
            else:
                fields(item, {"type", "call_id", "output"}, "function result")
                messages.append({"role": "tool", "blocks": [{"kind": "result", "id": text(item.get("call_id"), "call ID"), "text": text(item.get("output"), "tool output")}]})
            continue
        fields(item, {"role", "parts"} if protocol == "gemini_generate" else {"role", "content", "tool_calls", "tool_call_id", "type"}, "message")
        role = item.get("role")
        if role == "model" and protocol == "gemini_generate":
            role = "assistant"
        if role not in ("system", "user", "assistant", "tool"):
            raise UnsupportedConversion("Unsupported message role")
        content = item.get("parts" if protocol == "gemini_generate" else "content", "")
        parts = blocks("" if content is None else content, protocol)
        if role == "tool":
            if any(p["kind"] != "text" for p in parts):
                raise UnsupportedConversion("Only text tool results can be converted")
            parts = [{"kind": "result", "id": text(item.get("tool_call_id"), "tool ID"), "text": "".join(p["text"] for p in parts)}]
        for call in array(item.get("tool_calls", []), "tool calls"):
            fields(call, {"id", "type", "function"}, "tool call")
            if call.get("type") != "function":
                raise UnsupportedConversion("Only function tools can be converted")
            f = call.get("function")
            fields(f, {"name", "arguments"}, "function")
            parts.append({"kind": "call", "id": text(call.get("id"), "call ID"), "name": text(f.get("name"), "tool name"), "args": arguments(f.get("arguments"))})
        messages.append({"role": role, "blocks": parts})
    # Link results by ID; name-only Gemini results are unambiguous only with one
    # outstanding call of that name. Preserve IDs across parallel tool turns.
    pending = {}
    for message in messages:
        for part in message["blocks"]:
            if part["kind"] == "call":
                if message["role"] != "assistant" or not part["id"] or part["id"] in pending:
                    raise UnsupportedConversion("Invalid or duplicate tool call ID")
                pending[part["id"]] = part["name"]
            elif part["kind"] == "result":
                ident = part.get("id")
                if not ident:
                    matches = [i for i, name in pending.items() if name == part.get("name")]
                    if len(matches) != 1:
                        raise UnsupportedConversion("Ambiguous Gemini tool result; supply call IDs")
                    ident = part["id"] = matches[0]
                if ident not in pending or (part.get("name") and pending[ident] != part["name"]):
                    raise UnsupportedConversion("Tool result does not match a preceding call")
                part["name"] = pending.pop(ident)
    tools = []
    for tool in array(body.get("tools", []), "tools"):
        if protocol == "gemini_generate":
            fields(tool, {"functionDeclarations"}, "Gemini tools")
            declarations = array(tool.get("functionDeclarations"), "functionDeclarations")
        else:
            if protocol == "openai_chat":
                fields(tool, {"type", "function"}, "tool")
                if tool.get("type") != "function":
                    raise UnsupportedConversion("Only function tools can be converted")
                declarations = [tool.get("function")]
            else:
                declarations = [tool]
        for f in declarations:
            fields(f, {"type", "name", "description", "parameters", "input_schema"}, "function declaration")
            if f.get("type", "function") != "function":
                raise UnsupportedConversion("Only function tools can be converted")
            tools.append({"name": text(f.get("name"), "tool name"), "description": f.get("description", ""),
                          "parameters": arguments(f.get("parameters", f.get("input_schema", {})))})
    options = {k: body[k] for k in ("temperature", "top_p") if k in body}
    limits = [body[k] for k in ("max_tokens", "max_completion_tokens", "max_output_tokens") if k in body]
    if len(limits) > 1:
        raise UnsupportedConversion("Conflicting output token limits")
    if limits:
        options["max_tokens"] = limits[0]
    stop = body.get("stop", body.get("stop_sequences"))
    if stop is not None:
        options["stop"] = [stop] if isinstance(stop, str) else array(stop, "stop")
    if protocol == "gemini_generate":
        config = body.get("generationConfig", {})
        fields(config, {"temperature", "topP", "maxOutputTokens", "stopSequences", "candidateCount"}, "generationConfig")
        if config.get("candidateCount", 1) != 1:
            raise UnsupportedConversion("Multiple candidates require native routing")
        for source, dest in (("temperature", "temperature"), ("topP", "top_p"), ("maxOutputTokens", "max_tokens"), ("stopSequences", "stop")):
            if source in config:
                options[dest] = config[source]
    choice = body.get("tool_choice")
    if protocol == "gemini_generate" and body.get("toolConfig") is not None:
        if choice is not None:
            raise UnsupportedConversion("Conflicting tool choices")
        config = body["toolConfig"].get("functionCallingConfig") if isinstance(body["toolConfig"], dict) else None
        fields(body["toolConfig"], {"functionCallingConfig"}, "toolConfig")
        fields(config, {"mode", "allowedFunctionNames"}, "functionCallingConfig")
        mode = config.get("mode", "AUTO")
        allowed = config.get("allowedFunctionNames", [])
        if not isinstance(allowed, list) or any(not isinstance(name, str) for name in allowed):
            raise UnsupportedConversion("Invalid allowed function names")
        if mode == "AUTO":
            choice = "auto"
        elif mode == "NONE":
            choice = "none"
        elif mode == "ANY":
            if len(allowed) > 1:
                raise UnsupportedConversion("Multiple allowed function names require native routing")
            choice = allowed[0] if allowed else "required"
        else:
            raise UnsupportedConversion("Unsupported Gemini function calling mode")
    if choice is not None:
        if protocol == "anthropic_messages":
            fields(choice, {"type", "name"}, "tool choice")
            choice = {"auto": "auto", "any": "required", "none": "none"}.get(choice.get("type"), choice.get("name") if choice.get("type") == "tool" else None)
        elif isinstance(choice, dict):
            if protocol == "openai_chat":
                fields(choice, {"type", "function"}, "tool choice")
                fields(choice.get("function"), {"name"}, "tool choice function")
                choice = choice["function"].get("name") if choice.get("type") == "function" else None
            else:
                fields(choice, {"type", "name"}, "tool choice")
                choice = choice.get("name") if choice.get("type") == "function" else None
        if not isinstance(choice, str) or choice not in {"auto", "required", "none"} | {t["name"] for t in tools}:
            raise UnsupportedConversion("Unsupported tool choice")
    return {"messages": messages, "tools": tools, "choice": choice, "options": options}


def encode_block(part, protocol):
    kind = part["kind"]
    if kind == "text":
        return {"text": part["text"]} if protocol == "gemini_generate" else {"type": "input_text" if protocol == "openai_responses" else "text", "text": part["text"]}
    if kind == "image":
        url = part["url"]
        if protocol == "openai_chat":
            return {"type": "image_url", "image_url": {"url": url}}
        if protocol == "openai_responses":
            return {"type": "input_image", "image_url": url}
        if url.startswith("data:image/") and ";base64," in url:
            mime, data = url[5:].split(";base64,", 1)
            if protocol == "gemini_generate":
                return {"inlineData": {"mimeType": mime, "data": data}}
            return {"type": "image", "source": {"type": "base64", "media_type": mime, "data": data}}
        if protocol == "gemini_generate":
            raise UnsupportedConversion("Gemini conversion requires inline base64 images; URLs are not fetched")
        return {"type": "image", "source": {"type": "url", "url": url}}
    if kind == "call":
        if protocol == "gemini_generate":
            return {"functionCall": {"id": part["id"], "name": part["name"], "args": part["args"]}}
        return {"type": "tool_use", "id": part["id"], "name": part["name"], "input": part["args"]}
    if kind == "result":
        if protocol == "gemini_generate":
            try:
                result = json.loads(part["text"])
            except ValueError:
                result = None
            if not isinstance(result, dict):
                result = {"result": part["text"]}
            return {"functionResponse": {"id": part["id"], "name": part["name"], "response": result}}
        return {"type": "tool_result", "tool_use_id": part["id"], "content": part["text"]}
    raise UnsupportedConversion("Unsupported portable content")


def encode_request(request, protocol, model, stream):
    out = {"model": model, "stream": stream}
    messages, system = [], []
    for message in request["messages"]:
        role, parts = message["role"], message["blocks"]
        if role == "system" and protocol in ("anthropic_messages", "gemini_generate"):
            if messages or any(p["kind"] != "text" for p in parts):
                raise UnsupportedConversion("Target requires leading text-only system instructions")
            system.extend(encode_block(p, protocol) for p in parts)
            continue
        if protocol in ("anthropic_messages", "gemini_generate"):
            target_role = "assistant" if role == "assistant" else "user"
            if protocol == "gemini_generate":
                target_role = "model" if role == "assistant" else "user"
            key = "parts" if protocol == "gemini_generate" else "content"
            encoded = [encode_block(p, protocol) for p in parts]
            if messages and messages[-1]["role"] == target_role:
                messages[-1][key].extend(encoded)
            else:
                messages.append({"role": target_role, key: encoded})
        elif protocol == "openai_responses":
            for part in parts:
                if part["kind"] == "call":
                    messages.append({"type": "function_call", "call_id": part["id"], "name": part["name"], "arguments": json.dumps(part["args"], ensure_ascii=False)})
                elif part["kind"] == "result":
                    messages.append({"type": "function_call_output", "call_id": part["id"], "output": part["text"]})
                else:
                    encoded = encode_block(part, protocol)
                    if role == "assistant" and encoded.get("type") == "input_text":
                        encoded["type"] = "output_text"
                    messages.append({"role": role, "content": [encoded]})
        else:
            # Chat cannot interleave text and tool results within one message.
            current = None
            for part in parts:
                if part["kind"] == "result":
                    messages.append({"role": "tool", "tool_call_id": part["id"], "content": part["text"]})
                    current = None
                    continue
                if current is None:
                    current = {"role": role, "content": []}
                    messages.append(current)
                if part["kind"] == "call":
                    current.setdefault("tool_calls", []).append({"type": "function", "id": part["id"], "function": {"name": part["name"], "arguments": json.dumps(part["args"], ensure_ascii=False)}})
                else:
                    current["content"].append(encode_block(part, protocol))
    out["contents" if protocol == "gemini_generate" else "input" if protocol == "openai_responses" else "messages"] = messages
    if system:
        out["systemInstruction" if protocol == "gemini_generate" else "system"] = {"parts": system} if protocol == "gemini_generate" else system
    opts = request["options"]
    if protocol == "gemini_generate":
        mapping = {"temperature": "temperature", "top_p": "topP", "max_tokens": "maxOutputTokens", "stop": "stopSequences"}
        out["generationConfig"] = {mapping[k]: v for k, v in opts.items()}
    else:
        for k, v in opts.items():
            if k == "stop" and protocol == "openai_responses":
                raise UnsupportedConversion("Responses does not support stop sequences")
            dest = "max_output_tokens" if k == "max_tokens" and protocol == "openai_responses" else "stop_sequences" if k == "stop" and protocol == "anthropic_messages" else k
            out[dest] = v
        if protocol == "anthropic_messages":
            out.setdefault("max_tokens", 4096)
        if protocol == "openai_responses":
            out["store"] = False
        if protocol == "openai_chat" and stream:
            out["stream_options"] = {"include_usage": True}
    tools = request["tools"]
    if tools:
        if protocol == "gemini_generate":
            out["tools"] = [{"functionDeclarations": copy.deepcopy(tools)}]
        elif protocol == "openai_chat":
            out["tools"] = [{"type": "function", "function": copy.deepcopy(t)} for t in tools]
        elif protocol == "openai_responses":
            out["tools"] = [dict(t, type="function") for t in tools]
        else:
            out["tools"] = [{"name": t["name"], "description": t["description"], "input_schema": t["parameters"]} for t in tools]
    choice = request["choice"]
    if choice is not None:
        named = choice not in ("auto", "required", "none")
        if protocol == "gemini_generate":
            config = {"mode": "ANY" if named or choice == "required" else choice.upper()}
            if named:
                config["allowedFunctionNames"] = [choice]
            out["toolConfig"] = {"functionCallingConfig": config}
        elif protocol == "anthropic_messages":
            out["tool_choice"] = {"type": "tool", "name": choice} if named else {"type": "any" if choice == "required" else choice}
        elif protocol == "openai_chat":
            out["tool_choice"] = {"type": "function", "function": {"name": choice}} if named else choice
        else:
            out["tool_choice"] = {"type": "function", "name": choice} if named else choice
    return out


def convert_request(body, source, target, model):
    if source == target:
        return dict(body, model=model)
    return encode_request(decode_request(body, source), target, model, body.get("stream") is True)


def usage_tokens(obj, protocol):
    usage = obj.get("usageMetadata" if protocol == "gemini_generate" else "usage") or {}
    if not isinstance(usage, dict):
        return {}
    names = (("promptTokenCount", "candidatesTokenCount") if protocol == "gemini_generate" else
             ("prompt_tokens", "completion_tokens") if protocol == "openai_chat" else ("input_tokens", "output_tokens"))
    out = {}
    for source, target in zip(names, ("input_tokens", "output_tokens")):
        value = usage.get(source)
        if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0:
            out[target] = value
    return out


def decode_response(obj, protocol):
    if not isinstance(obj, dict) or obj.get("error"):
        raise ValueError("Invalid upstream response")
    reason = "stop"
    if protocol == "openai_chat":
        choices = array(obj.get("choices"), "choices")
        if len(choices) != 1:
            raise UnsupportedConversion("Expected one upstream candidate")
        choice = choices[0]
        message = choice.get("message")
        fields(message, {"role", "content", "tool_calls", "refusal"}, "response message (reasoning requires native routing)")
        if message.get("refusal"):
            raise UnsupportedConversion("Refusal content requires native routing")
        parts = blocks(message.get("content") or "", protocol)
        for call in array(message.get("tool_calls", []), "tool calls"):
            fields(call, {"type", "id", "function"}, "response tool call")
            if call.get("type") != "function":
                raise UnsupportedConversion("Unsupported response tool")
            fields(call.get("function"), {"name", "arguments"}, "response function")
            parts.append({"kind": "call", "id": text(call.get("id"), "call ID"), "name": text(call["function"].get("name"), "function name"), "args": arguments(call["function"].get("arguments"))})
        reason = {"stop": "stop", "length": "length", "tool_calls": "tool"}.get(choice.get("finish_reason"))
    elif protocol == "anthropic_messages":
        parts = blocks(obj.get("content"), protocol)
        reason = {"end_turn": "stop", "stop_sequence": "stop", "max_tokens": "length", "tool_use": "tool"}.get(obj.get("stop_reason"))
        if obj.get("stop_sequence"):
            raise UnsupportedConversion("Named stop sequence requires native routing")
    elif protocol == "openai_responses":
        if obj.get("status") not in ("completed", "incomplete"):
            raise ValueError("Unfinished upstream response")
        if obj.get("status") == "incomplete":
            if (obj.get("incomplete_details") or {}).get("reason") != "max_output_tokens":
                raise UnsupportedConversion("Unsupported incomplete response")
            reason = "length"
        parts = []
        for item in array(obj.get("output"), "output"):
            if item.get("type") == "message":
                for part in array(item.get("content"), "output content"):
                    # Empty annotations are common but carry no semantics.
                    part = dict(part)
                    if part.get("annotations") == []:
                        part.pop("annotations")
                    if part.get("logprobs") == []:
                        part.pop("logprobs")
                    parts.extend(blocks([part], protocol))
            elif item.get("type") == "function_call":
                parts.append({"kind": "call", "id": text(item.get("call_id"), "call ID"), "name": text(item.get("name"), "tool name"), "args": arguments(item.get("arguments"))})
            else:
                raise UnsupportedConversion("Unsupported output item (reasoning requires native routing)")
        if reason != "length" and any(p["kind"] == "call" for p in parts):
            reason = "tool"
    else:
        candidates = array(obj.get("candidates"), "candidates")
        if len(candidates) != 1:
            raise UnsupportedConversion("Expected one Gemini candidate")
        candidate = candidates[0]
        if candidate.get("groundingMetadata") or candidate.get("citationMetadata"):
            raise UnsupportedConversion("Grounded/cited responses require native routing")
        parts = blocks((candidate.get("content") or {}).get("parts"), protocol)
        reason = {"STOP": "stop", "MAX_TOKENS": "length"}.get(candidate.get("finishReason"))
        if reason == "stop" and any(p["kind"] == "call" for p in parts):
            reason = "tool"
    if reason is None or not parts or any(p["kind"] not in ("text", "call") for p in parts):
        raise UnsupportedConversion("Unsupported response content or finish reason")
    return {"blocks": parts, "reason": reason, "usage": usage_tokens(obj, protocol)}


def encode_response(response, protocol, model):
    parts, reason, usage = response["blocks"], response["reason"], response["usage"]
    ident = uuid.uuid4().hex
    if protocol == "openai_chat":
        message = {"role": "assistant", "content": "".join(p["text"] for p in parts if p["kind"] == "text") or None}
        calls = [{"type": "function", "id": p["id"], "function": {"name": p["name"], "arguments": json.dumps(p["args"], ensure_ascii=False)}} for p in parts if p["kind"] == "call"]
        if calls:
            message["tool_calls"] = calls
        tokens = {("prompt_tokens" if k == "input_tokens" else "completion_tokens"): v for k, v in usage.items()}
        if len(tokens) == 2:
            tokens["total_tokens"] = sum(tokens.values())
        return {"id": "chatcmpl-" + ident, "object": "chat.completion", "created": int(time.time()), "model": model,
                "choices": [{"index": 0, "message": message, "finish_reason": {"stop": "stop", "length": "length", "tool": "tool_calls"}[reason]}], "usage": tokens}
    if protocol == "anthropic_messages":
        return {"id": "msg_" + ident, "type": "message", "role": "assistant", "model": model,
                "content": [encode_block(p, protocol) for p in parts if p["kind"] != "text" or p["text"]],
                "stop_reason": {"stop": "end_turn", "length": "max_tokens", "tool": "tool_use"}[reason], "stop_sequence": None, "usage": usage}
    if protocol == "gemini_generate":
        tokens = {("promptTokenCount" if k == "input_tokens" else "candidatesTokenCount"): v for k, v in usage.items()}
        if len(tokens) == 2:
            tokens["totalTokenCount"] = sum(tokens.values())
        return {"responseId": ident, "modelVersion": model, "candidates": [{"index": 0, "content": {"role": "model", "parts": [encode_block(p, protocol) for p in parts]}, "finishReason": "MAX_TOKENS" if reason == "length" else "STOP"}], "usageMetadata": tokens}
    output = []
    for p in parts:
        if p["kind"] == "call":
            output.append({"id": "fc_" + uuid.uuid4().hex, "type": "function_call", "call_id": p["id"], "name": p["name"], "arguments": json.dumps(p["args"], ensure_ascii=False), "status": "completed"})
        elif p["text"]:
            output.append({"id": "msg_" + uuid.uuid4().hex, "type": "message", "role": "assistant", "status": "completed", "content": [{"type": "output_text", "text": p["text"], "annotations": []}]})
    tokens = dict(usage)
    if len(tokens) == 2:
        tokens["total_tokens"] = sum(tokens.values())
    return {"id": "resp_" + ident, "object": "response", "created_at": int(time.time()), "model": model,
            "status": "incomplete" if reason == "length" else "completed", "output": output, "usage": tokens,
            "error": None, "incomplete_details": {"reason": "max_output_tokens"} if reason == "length" else None}


def sse(obj, event=None):
    return (("event: " + event + "\n" if event else "") + "data: " + json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n\n").encode()


def response_events(obj, protocol):
    """Serialize a validated, bounded response as a complete downstream SSE lifecycle.

    Cross-protocol requests currently buffer upstream JSON before these events;
    native streams remain byte-for-byte incremental. No synthetic usage values.
    """
    if protocol == "gemini_generate":
        yield sse(obj)
    elif protocol == "openai_chat":
        choice = obj["choices"][0]
        base = {k: obj[k] for k in ("id", "created", "model")}
        base["object"] = "chat.completion.chunk"
        yield sse(dict(base, choices=[{"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}]))
        message = choice["message"]
        if message.get("content"):
            yield sse(dict(base, choices=[{"index": 0, "delta": {"content": message["content"]}, "finish_reason": None}]))
        for index, call in enumerate(message.get("tool_calls", [])):
            yield sse(dict(base, choices=[{"index": 0, "delta": {"tool_calls": [dict(call, index=index)]}, "finish_reason": None}]))
        yield sse(dict(base, choices=[{"index": 0, "delta": {}, "finish_reason": choice["finish_reason"]}]))
        yield sse(dict(base, choices=[], usage=obj["usage"]))
        yield b"data: [DONE]\n\n"
    elif protocol == "anthropic_messages":
        yield sse({"type": "message_start", "message": dict(obj, content=[], stop_reason=None, usage={k: v for k, v in obj["usage"].items() if k == "input_tokens"})}, "message_start")
        for index, block in enumerate(obj["content"]):
            is_text = block["type"] == "text"
            initial = {"type": "text", "text": ""} if is_text else dict(block, input={})
            yield sse({"type": "content_block_start", "index": index, "content_block": initial}, "content_block_start")
            delta = {"type": "text_delta", "text": block["text"]} if is_text else {"type": "input_json_delta", "partial_json": json.dumps(block["input"], ensure_ascii=False)}
            yield sse({"type": "content_block_delta", "index": index, "delta": delta}, "content_block_delta")
            yield sse({"type": "content_block_stop", "index": index}, "content_block_stop")
        yield sse({"type": "message_delta", "delta": {"stop_reason": obj["stop_reason"], "stop_sequence": None}, "usage": {k: v for k, v in obj["usage"].items() if k == "output_tokens"}}, "message_delta")
        yield sse({"type": "message_stop"}, "message_stop")
    else:
        sequence = 0

        def event(kind, **payload):
            nonlocal sequence
            result = sse(dict(type=kind, sequence_number=sequence, **payload), kind)
            sequence += 1
            return result

        initial = dict(obj, status="in_progress", output=[], usage=None, incomplete_details=None)
        yield event("response.created", response=initial)
        yield event("response.in_progress", response=initial)
        for index, item in enumerate(obj["output"]):
            is_text = item["type"] == "message"
            start = dict(item, status="in_progress", **({"content": []} if is_text else {"arguments": ""}))
            yield event("response.output_item.added", output_index=index, item=start)
            if is_text:
                part = item["content"][0]
                refs = {"item_id": item["id"], "output_index": index, "content_index": 0}
                yield event("response.content_part.added", **refs, part=dict(part, text=""))
                yield event("response.output_text.delta", **refs, delta=part["text"])
                yield event("response.output_text.done", **refs, text=part["text"])
                yield event("response.content_part.done", **refs, part=part)
            else:
                refs = {"item_id": item["id"], "output_index": index}
                yield event("response.function_call_arguments.delta", **refs, delta=item["arguments"])
                yield event("response.function_call_arguments.done", **refs, arguments=item["arguments"])
            yield event("response.output_item.done", output_index=index, item=item)
        yield event("response.incomplete" if obj["status"] == "incomplete" else "response.completed", response=obj)
