"""Interactive text chat for individually verified keys; normalized SSE output."""
import json
import time
import base64
import re

import requests
from core.chat_events import decode_frame
from core import chat_av, model_guard

from core.data import get_vendors, get_vendor, list_model_ids, vendor_headers
from core.endpoints import (
    model_capability_record,
    model_is_verified_usable,
    model_state,
    expand_endpoint_values,
    endpoint_candidates,
    pinned_openai_endpoint,
)
from core.providers import normalize_api_url, responses_payload, text_wire_headers, text_wire_url

PROTOCOLS = ('openai_chat', 'openai_responses', 'anthropic_messages', 'gemini_generate')
MODES = ('text', 'multimodal', 'image', 'video', *chat_av.MODES)


def vision_source(key, model):
    """Return the canonical image-input evidence source, if supported."""
    image = model_capability_record(None, key, model).get('inputs', {}).get('image') or {}
    if image.get('supported') is True and image.get('source') in ('metadata', 'family'):
        return image['source']
    return ''


def chat_endpoints(key, model, mode='text', vendor=None):
    if mode in ('image', 'video'):
        return media_endpoints(key, model, mode, vendor)
    if mode in ('speak', 'transcribe', 'listen'):
        return audio_endpoints(key, model, mode, vendor)
    # Use latest successful evidence, including opted-out keys. Never invent a
    # successful test from the global monitoring switch or another key's result.
    if (vendor or {}).get('archived') or key.get('archived') or not key.get('api_key') or not model_is_verified_usable(key, model, max_age_seconds=None):
        return []
    state = model_state(key, model)
    selected = expand_endpoint_values(state.get('selected') if state.get('mode') == 'manual' else state.get('detected'))
    protocols = {'text': PROTOCOLS, 'multimodal': PROTOCOLS if vision_source(key, model) else (),
                 'image': ('openai_images',), 'video': ('openai_videos',)}.get(mode, ())
    if mode in chat_av.MODES:
        protocols = chat_av.protocols(model_capability_record(None, key, model), mode) if key.get('enabled') is not False else ()
    if mode in ('text','multimodal') and vendor:
        pinned = pinned_openai_endpoint(vendor)
        if pinned:
            # A vendor edit invalidates old evidence for a different wire format.
            # For an otherwise usable model allow the configured protocol on an
            # explicit user send; never override a failed check or manual exclusion.
            if pinned not in protocols or pinned not in endpoint_candidates(vendor, model):
                return []
            if state.get('mode') == 'manual' and pinned not in selected:
                return []
            check = (state.get('checks') or {}).get(pinned)
            return [pinned] if check is None or check.get('healthy') is True else []
    return [ep for ep in protocols if ep in selected and (state.get('checks', {}).get(ep) or {}).get('healthy') is True]


def audio_endpoints(key, model, mode, vendor=None):
    """Speech inventory can be tried explicitly without a paid health probe."""
    if ((vendor or {}).get('archived') or key.get('archived')
            or key.get('enabled') is False or not key.get('api_key')
            or model in set(key.get('disabled_models') or [])
            or ((key.get('model_health') or {}).get(model) or {}).get('healthy') is False):
        return []
    capability = model_capability_record(vendor, key, model)
    protocols = chat_av.protocols(capability, mode)
    state = model_state(key, model)
    checks = state.get('checks') or {}
    # The task/direction above decides the operation. A generic audio endpoint
    # probe or manual selection alone cannot convert ASR into TTS or vice versa.
    selected = expand_endpoint_values(state.get('selected') if state.get('mode') == 'manual'
                                      else state.get('detected'))
    candidates = selected if state.get('mode') == 'manual' or any(ep in protocols for ep in selected) else endpoint_candidates(vendor or {}, '')
    return [ep for ep in protocols if (checks.get(ep) or {}).get('healthy') is not False
            and ep in candidates]


def media_endpoints(key, model, mode, vendor=None):
    """Explicit media sends need inventory, not a prior billable generation.

    Availability is not proof of successful generation. Honour exclusions and
    failed endpoint evidence, and leave text chat's verified-only gate intact.
    """
    if ((vendor or {}).get('archived') or key.get('archived')
            or key.get('enabled') is False or not key.get('api_key')
            or model in set(key.get('disabled_models') or [])
            or ((key.get('model_health') or {}).get(model) or {}).get('healthy') is False):
        return []
    endpoint = 'openai_images' if mode == 'image' else 'openai_videos'
    state = model_state(key, model)
    capability = model_capability_record(vendor, key, model)
    checks = state.get('checks') or {}
    if (checks.get(endpoint) or {}).get('healthy') is False:
        return []
    if state.get('mode') == 'manual':
        return [endpoint] if endpoint in expand_endpoint_values(state.get('selected')) else []
    # Explicit output metadata takes precedence over a model-name heuristic.
    output = capability['outputs'][mode]
    if output['source'] == 'metadata' and output['supported'] is not True:
        return []
    if endpoint in expand_endpoint_values(state.get('detected')):
        return [endpoint]
    if output['supported'] is not True:
        return []
    candidates = endpoint_candidates(vendor or {}, model)
    return [endpoint] if endpoint in candidates or (
        output['source'] == 'metadata' and any(ep in PROTOCOLS for ep in candidates)
    ) else []


def targets(mode='text'):
    rows = []
    blocked = model_guard.blocked_scopes()
    for vendor in get_vendors():
        if mode in chat_av.MODES and vendor.get('archived'):
            continue
        for key in vendor.get('keys') or []:
            models = []
            for mid in list_model_ids(key):
                if model_guard.scope(vendor['id'], mid) in blocked:
                    continue
                endpoints = chat_endpoints(key, mid, mode, vendor)
                if endpoints:
                    models.append({'id': mid, 'name': (key.get('model_aliases') or {}).get(mid) or mid,
                                   'endpoints': endpoints,
                                   'configured_only': [ep for ep in endpoints if
                                       (model_state(key, mid).get('checks', {}).get(ep) or {}).get('healthy') is not True],
                                   'vision_source': vision_source(key, mid) if mode == 'multimodal' else '',
                                   'capabilities': model_capability_record(vendor, key, mid)})
            if models:
                rows.append({'kind': 'key',
                             'vendor_id': str(vendor['id']), 'vendor_name': vendor.get('name') or vendor.get('provider'),
                             'key_id': str(key['id']), 'key_name': key.get('name') or str(key['id']), 'models': models})
    return rows


def gateway_targets(mode='text'):
    """Expose enabled, currently routable text groups without downstream secrets."""
    if mode not in ('text', 'multimodal'):
        return []
    from core import gateway, downstream
    from core.endpoints import request_capability_match
    out = []
    for group in gateway.groups():
        if not group.get('enabled') or group.get('protocol') not in gateway.PROTOCOLS:
            continue
        owner = downstream.get_downstream_key(group.get('downstream_id'), include_secret=True)
        model = gateway.exposed_model(group)
        candidates = gateway.candidates(owner, model, group.get('protocol'))[1] if owner else []
        if not candidates:
            continue
        if mode == 'multimodal':
            if not any(request_capability_match(
                model_capability_record(member.get('vendor'), member.get('key'), member['model']),
                inputs=('image',),
            )['matches'] for member in candidates):
                continue
        name = gateway.exposed_model(group)
        out.append({
            'target_id': 'group:' + str(group['id']),
            'kind': 'gateway_group',
            'group_id': str(group['id']),
            'vendor_name': 'AI Switch Gateway',
            'key_name': name,
            'models': [{'id': name, 'name': name, 'endpoints': [group['protocol']], 'vision_source': 'gateway'}],
        })
    return out


class _TextRequest(tuple):
    """Local routing metadata stays outside the four wire fields and provider payload."""


def prepare(body, *, unlimited_image_prompt=False, unlimited_scheduled_text=False):
    if not isinstance(body, dict):
        raise ValueError('Invalid chat request')
    mode = body.get('mode', 'text')
    # Only trusted schedule callers opt out; never read either switch from JSON.
    unlimited_image_prompt = ((unlimited_image_prompt and mode == 'image') or
                              (unlimited_scheduled_text and mode == 'text'))
    if mode not in MODES:
        raise ValueError('Invalid mode')
    target_type = body.get('target_type', 'key')
    gateway_group = None
    vendor = key = None
    if target_type == 'gateway_group':
        if mode not in ('text', 'multimodal'):
            raise ValueError('Gateway groups are available for text and multimodal chat only')
        from core import gateway, downstream
        group_id = str(body.get('group_id') or '')
        gateway_group = next((g for g in gateway.groups() if str(g.get('id')) == group_id), None)
        if not gateway_group or not gateway_group.get('enabled'):
            raise ValueError('Gateway group is unavailable')
        owner = downstream.get_downstream_key(gateway_group.get('downstream_id'), include_secret=True)
        protocol = gateway_group.get('protocol')
        if not owner or protocol not in gateway.PROTOCOLS or not gateway.candidates(owner, gateway.exposed_model(gateway_group), protocol)[1]:
            raise ValueError('Gateway group has no currently eligible route')
        model = gateway.exposed_model(gateway_group)
        endpoint = protocol
    elif target_type == 'key':
        vendor = get_vendor(str(body.get('vendor_id') or ''))
        key = next((k for k in (vendor or {}).get('keys', []) if str(k['id']) == str(body.get('key_id'))), None)
        model = body.get('model')
        if not vendor or not key or not isinstance(model, str) or model not in list_model_ids(key):
            raise ValueError('Vendor, key or model not found')
        if model_guard.blocked(vendor['id'], model):
            raise ValueError('model_quarantined')
        endpoints = chat_endpoints(key, model, mode, vendor)
        if mode in chat_av.MODES and vendor.get('archived'):
            endpoints = []
        endpoint = body.get('endpoint') or next(iter(endpoints), None)
        if endpoint not in endpoints:
            if mode in ('image', 'video', 'speak', 'transcribe', 'listen'):
                raise ValueError('Media model is disabled, excluded, unsupported or has a failed endpoint check')
            raise ValueError('This key/model has no successful test for the selected endpoint; run a health check first')
    else:
        raise ValueError('Invalid chat target')
    messages = body.get('messages')
    if not isinstance(messages, list) or not 1 <= len(messages) <= 100:
        raise ValueError('Chat requires 1–100 messages')
    for m in messages:
        if not isinstance(m, dict) or m.get('role') not in ('user', 'assistant') or not isinstance(m.get('content'), str) or not m['content'].strip():
            raise ValueError('Messages must contain a role and nonempty text')
    if messages[-1]['role'] != 'user' or (not unlimited_image_prompt and sum(len(m['content']) for m in messages) > 200000):
        raise ValueError('End with a user message; conversation limit is 200,000 characters')
    normalized = []
    total_images = 0
    skill = ''
    if body.get('skill_id'):
        from core.prompt_center import skill_text
        if mode not in ('text','multimodal'):
            raise ValueError('Skills require text or multimodal chat')
        skill = skill_text(body['skill_id'])
    total_text = len(skill)
    for m in messages:
        files = m.get('files') or []
        if not isinstance(files, list) or len(files) > 8:
            raise ValueError('At most 8 text attachments per message')
        if files and (mode not in ('text', 'multimodal') or m['role'] != 'user'):
            raise ValueError('Attachments require a user chat message')
        content = m['content']
        for file in files:
            if (not isinstance(file, dict) or not isinstance(file.get('name'), str)
                    or not 1 <= len(file['name']) <= 255 or not isinstance(file.get('text'), str)
                    or len(file['text']) > 100000 or '\x00' in file['text']):
                raise ValueError('Invalid text attachment (100,000 characters per file)')
            content += '\n\n--- Attachment: ' + file['name'].replace('\n', ' ').replace('\r', ' ') + ' ---\n' + file['text'] + '\n--- End attachment ---'
        total_text += len(content)
        if not unlimited_image_prompt and total_text > 200000:
            raise ValueError('Conversation and attachments exceed 200,000 characters')
        images = m.get('images') or []
        if not isinstance(images, list) or len(images) > 4 or len(images) + len(files) > 8:
            raise ValueError('At most 4 images per message')
        if images and (mode != 'multimodal' or m['role'] != 'user'):
            raise ValueError('Images require multimodal mode and a user message')
        for image in images:
            if not isinstance(image, str) or not re.fullmatch(r'data:image/(png|jpeg|webp);base64,[A-Za-z0-9+/=]+', image):
                raise ValueError('Use PNG, JPEG or WebP images')
            try:
                raw = base64.b64decode(image.split(',', 1)[1], validate=True)
            except ValueError:
                raise ValueError('Invalid image encoding') from None
            total_images += len(raw)
            if len(raw) > 5 * 1024 * 1024 or total_images > 15 * 1024 * 1024:
                raise ValueError('Images exceed 5 MiB each or 15 MiB per request')
        normalized.append({'role': m['role'], 'content': content, 'images': images})
    messages = [{'role': m['role'], 'content': m['content']} for m in normalized]
    if gateway_group:
        from core.gateway_protocols import convert_request
        session_id = body.get('session_id', '')
        if not isinstance(session_id, str) or len(session_id) > 200:
            raise ValueError('Invalid chat session')
        chat_body = {'model': model, 'messages': messages, 'stream': True}
        for dest, source in zip(messages, normalized):
            if source['images']:
                dest['content'] = [{'type': 'text', 'text': source['content']}] + [
                    {'type': 'image_url', 'image_url': {'url': image}} for image in source['images']]
        protocol = gateway_group['protocol']
        if skill:
            messages.insert(0, {'role':'system', 'content':skill})
        payload = convert_request(chat_body, 'openai_chat', protocol, model)
        return {'kind': 'gateway_group', 'group': gateway_group, 'downstream_id': str(owner['id']),
                'protocol': protocol, 'payload': payload, 'mode': mode,
                'session_id': 'chat:' + session_id if session_id else ''}
    base = normalize_api_url(str(vendor.get('proxy_target') or vendor.get('api_url') or '')).rstrip('/')
    headers = requests.structures.CaseInsensitiveDict(vendor_headers(vendor))
    headers.update({'Content-Type': 'application/json', 'Accept': 'text/event-stream'})
    headers.setdefault('User-Agent', 'AI-Switch/Chat')
    # Auth always comes from the selected key, not an imported header template.
    for name in ('Authorization', 'api-key', 'x-api-key', 'x-goog-api-key'):
        headers.pop(name, None)
    payload = {'model': model, 'messages': messages, 'stream': True}
    if mode in chat_av.MODES:
        if len(messages) != 1:
            raise ValueError('Media operations accept one user message at a time')
        return chat_av.prepare(mode, endpoint, model, base, headers, key, messages[0]['content'], body.get('clip'))
    if mode in ('image', 'video'):
        from core.chat_media import prepare_media
        return prepare_media(body, vendor, key, base, headers, model, endpoint, messages[-1]['content'])
    url = text_wire_url(endpoint, base, model, stream=True)
    headers = text_wire_headers(endpoint, key['api_key'], vendor.get('provider'), vendor_headers(vendor))
    if endpoint == 'anthropic_messages':
        payload['max_tokens'] = 4096
        for dest, m in zip(messages, normalized):
            if m['images']:
                dest['content'] = [{'type': 'text', 'text': m['content']}] + [
                    {'type': 'image', 'source': {'type': 'base64', 'media_type': image[5:].split(';')[0], 'data': image.split(',', 1)[1]}} for image in m['images']]
    elif endpoint == 'gemini_generate':
        payload = {'contents': [{'role': 'model' if m['role'] == 'assistant' else 'user',
                                  'parts': [{'text': m['content']}] + [{'inlineData': {'mimeType': image[5:].split(';')[0], 'data': image.split(',', 1)[1]}} for image in m['images']]} for m in normalized]}
    else:
        if endpoint == 'openai_responses':
            single_text = len(messages) == 1 and not normalized[0]['images']
            payload = responses_payload(model, messages[0]['content'] if single_text else messages)
            for dest, m in zip(messages, normalized):
                if m['images']:
                    dest['content'] = [{'type': 'input_text', 'text': m['content']}] + [{'type': 'input_image', 'image_url': image} for image in m['images']]
        else:
            for dest, m in zip(messages, normalized):
                if m['images']:
                    dest['content'] = [{'type': 'text', 'text': m['content']}] + [{'type': 'image_url', 'image_url': {'url': image}} for image in m['images']]
    if skill:
        if endpoint == 'openai_chat':
            messages.insert(0, {'role':'system','content':skill})
        elif endpoint == 'openai_responses':
            payload['instructions'] = skill
        elif endpoint == 'anthropic_messages':
            payload['system'] = skill
        else:
            payload['systemInstruction'] = {'parts':[{'text':skill}]}
    prepared = _TextRequest((url, dict(headers), payload, endpoint))
    prepared.target = (vendor['id'], key['id'], model, 'scheduled' if unlimited_scheduled_text else 'chat')
    return prepared


def sse(event, **data):
    return 'event: ' + event + '\ndata: ' + json.dumps(data, ensure_ascii=False) + '\n\n'


def _scheduled_usage(endpoint, obj, previous=None):
    """Normalize provider-reported token/cost fields without inventing usage."""
    usage = {}
    if endpoint == 'openai_chat':
        usage = obj.get('usage') or {}
    elif endpoint == 'openai_responses':
        usage = (obj.get('response') or {}).get('usage') or obj.get('usage') or {}
    elif endpoint == 'anthropic_messages':
        usage = obj.get('usage') or {}
    elif endpoint == 'gemini_generate':
        usage = obj.get('usageMetadata') or {}
    if not isinstance(usage, dict):
        return previous or {}
    merged = dict(previous or {})
    for dest, keys in {
        'prompt_tokens': ('prompt_tokens', 'input_tokens', 'promptTokenCount'),
        'completion_tokens': ('completion_tokens', 'output_tokens', 'candidatesTokenCount'),
        'total_tokens': ('total_tokens', 'totalTokenCount'),
    }.items():
        for key in keys:
            value = usage.get(key)
            if type(value) is int and value >= 0:
                merged[dest] = value
                break
    raw_cost = usage.get('cost', obj.get('cost'))
    if isinstance(raw_cost, dict):
        raw_cost = raw_cost.get('total')
    if isinstance(raw_cost, (int, float)) and not isinstance(raw_cost, bool) and raw_cost > 0:
        merged['reported_cost_usd'] = float(raw_cost)
    return merged


def stream_gateway(prepared, send, usage_callback):
    """Adapt the shared gateway stream into the browser chat event contract."""
    from core import gateway, downstream

    started = time.monotonic()
    group = prepared['group']
    current = next((row for row in gateway.groups() if row.get('id') == group['id']), None)
    owner = downstream.get_downstream_key(group.get('downstream_id'), include_secret=True)
    if (not owner or not current or not current.get('enabled')
        or any(current.get(field) != group.get(field) for field in ('name', 'client_model', 'protocol', 'downstream_id'))
        or not gateway.candidates(owner, gateway.exposed_model(group), group['protocol'])[1]):
        yield sse('error', message='Gateway group is unavailable')
        return
    result = gateway.dispatch(
        owner, prepared['payload'], prepared['protocol'], prepared['session_id'], send, usage_callback, client_source='web_chat',
    )
    if isinstance(result, tuple):
        result, status = result
    else:
        status = result.status_code
    request_id = result.headers.get('X-Request-ID', '')
    detail_url = '/api/gateway/requests/' + request_id if request_id else ''

    def metadata(*, successful_only=False):
        try:
            trace = next((row for row in gateway.traces() if row.get('id') == request_id), {})
        except Exception:
            trace = {}
        rows = trace.get('attempts', [])
        selected = next((row for row in reversed(rows) if trace.get('actual_model') == row.get('model')
                         and (row.get('status') == 'success' or
                              (not successful_only and row.get('http_status') is not None))), {})
        return dict(request_id=request_id, detail_url=detail_url, requested_model=gateway.exposed_model(group),
                    actual_vendor=selected.get('vendor_name') or selected.get('vendor_id'),
                    actual_key=selected.get('key_name') or selected.get('key_id'),
                    actual_vendor_id=selected.get('vendor_id'), actual_key_id=selected.get('key_id'),
                    actual_model=trace.get('actual_model'), fallback=[{
                        'vendor': row.get('vendor_name') or row.get('vendor_id'),
                        'key': row.get('key_name') or row.get('key_id'),
                        'model': row.get('model'), 'reason': row.get('error_class') or row.get('status'),
                    } for row in rows if row.get('status') != 'success'])

    if status != 200:
        try:
            data = result.get_json(silent=True) or {}
            error = data.get('error') if isinstance(data.get('error'), dict) else {}
            reason = str(error.get('message') or 'Gateway request failed')
        except Exception:
            reason = 'Gateway request failed'
        result.close()
        yield sse('error', message=reason, **metadata())
        return

    protocol = prepared['protocol']
    buffer = b''
    terminal = False
    stream_error = False

    def frame_events(raw):
        data_lines = [line[5:].lstrip() for line in raw.split('\n') if line.startswith('data:')]
        if not data_lines:
            return [], False, False
        raw_data = '\n'.join(data_lines)
        if raw_data == '[DONE]':
            return [], True, False
        obj = json.loads(raw_data)
        if not isinstance(obj, dict):
            raise ValueError('Invalid stream event')
        return decode_frame(protocol, obj)

    try:
        yield sse('ready', endpoint=protocol, **metadata())
        for chunk in result.response:
            if isinstance(chunk, str):
                chunk = chunk.encode()
            buffer += chunk
            while (separator := re.search(rb'\r?\n\r?\n', buffer)):
                if separator.start() > 2 * 1024 * 1024:
                    raise ValueError('Stream frame too large')
                raw, buffer = buffer[:separator.start()], buffer[separator.end():]
                events, done, failed = frame_events(raw.decode('utf-8'))
                for event, fields in events:
                    yield sse(event, **fields)
                terminal |= done
                stream_error |= failed
            if len(buffer) > 2 * 1024 * 1024:
                raise ValueError('Stream frame too large')
        # Exhaust the shared generator so it finalizes success/usage before reading metadata.
        if not terminal or stream_error:
            yield sse('error', message='Gateway stream interrupted', **metadata())
        else:
            yield sse('done', duration_ms=int((time.monotonic() - started) * 1000), **metadata(successful_only=True))
    except Exception:
        result.close()
        yield sse('error', message='Gateway stream interrupted', **metadata())
    finally:
        result.close()


def stream_chat(prepared):
    url, headers, payload, endpoint = prepared
    inspector = model_guard.Inspector(*prepared.target) if hasattr(prepared, 'target') else None
    # Own session: closing a chat must not close another worker's cached session.
    started = time.monotonic()
    try:
        if inspector:
            inspector.check()
        with requests.Session() as session:
            session.verify = False  # same transport policy as providers.py
            with session.post(url, headers=headers, json=payload, stream=True, timeout=(10, 60)) as response:
                if response.status_code != 200:
                    details = {}
                    if response.status_code == 403:
                        from core.providers import _requires_agentic_request, _is_quota_exhausted_body
                        # Classify a bounded prefix, never forward provider diagnostics or credentials.
                        snippet = next(response.iter_content(2048), b'').decode('utf-8', 'replace')
                        details['code'] = ('agent403' if _requires_agentic_request(snippet) else
                                           'quota403' if _is_quota_exhausted_body(snippet) else 'upstream403')
                    yield sse('error', message='Upstream HTTP ' + str(response.status_code), **details)
                    return
                yield sse('ready', endpoint=endpoint)
                response.encoding = 'utf-8'
                frame = []
                size = 0
                terminal = False
                usage = {}
                pending = []
                for line in response.iter_lines(chunk_size=1, decode_unicode=True):
                    if time.monotonic() - started > 600:
                        raise TimeoutError()
                    size += len(line)
                    if size > 4 * 1024 * 1024:
                        raise ValueError('Stream too large')
                    if line.startswith('data:'):
                        frame.append(line[5:].lstrip())
                    elif not line and frame:
                        raw = '\n'.join(frame)
                        frame = []
                        if raw == '[DONE]':
                            terminal = True
                            break
                        data = json.loads(raw)
                        if isinstance(data, dict):
                            usage = _scheduled_usage(endpoint, data, usage)
                        if data.get('error') or data.get('type') in ('error', 'response.failed', 'response.incomplete'):
                            yield sse('error', message='Upstream could not complete the response')
                            return
                        if inspector:
                            inspector.inspect(data)
                        events, terminal, failed = decode_frame(endpoint, data)
                        if failed:
                            yield sse('error', message='Upstream could not complete the response')
                            return
                        for event, fields in events:
                            if inspector and (inspector.hold or event == 'tool' or pending):
                                pending.append(sse(event, **fields))
                            else:
                                yield sse(event, **fields)
                        if terminal:
                            break
                if not terminal:
                    yield sse('error', message='Stream ended before completion')
                    return
                if inspector:
                    inspector.finish()
                yield from pending
                result = dict(duration_ms=int((time.monotonic() - started) * 1000))
                if usage:
                    result['usage'] = usage
                    try:
                        if usage.get('reported_cost_usd') is not None:
                            result.update(cost_usd=round(usage['reported_cost_usd'], 8), cost_status='reported')
                        elif usage.get('total_tokens') or usage.get('prompt_tokens') or usage.get('completion_tokens'):
                            from core import pricing
                            model = payload.get('model', '')
                            table = pricing._rates_table()
                            if pricing.matching_price_key(model, table):
                                cost = pricing.estimate_cost(model, usage.get('prompt_tokens', 0),
                                                             usage.get('completion_tokens', 0),
                                                             usage.get('total_tokens', 0))
                                result.update(cost_usd=cost, cost_status='estimated')
                            else:
                                result['cost_status'] = 'unknown'
                    except Exception:
                        result['cost_status'] = 'unknown'
                yield sse('done', **result)
    except model_guard.Blocked as exc:
        yield sse('error', message='Model output blocked', code=exc.code)
    except (requests.Timeout, TimeoutError):
        yield sse('error', message='Upstream response timed out')
    except requests.ConnectionError:
        yield sse('error', message='Upstream connection failed')
    except requests.RequestException:
        yield sse('error', message='Invalid or oversized upstream stream')
    except (ValueError, TypeError, AttributeError, KeyError):
        yield sse('error', message='Invalid or oversized upstream stream')
