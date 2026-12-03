"""Chat-group integration: shared dispatch, resource ownership and exact history metadata."""
import json

import pytest

import app as app_module
from app import app
from core import chat, gateway as gw
from test_gateway import inventory, group, Upstream, ErrorUpstream


def request_body(row, **extra):
    return dict(target_type='gateway_group', group_id=row['id'], model=row['name'],
                mode='text', session_id='browser-session',
                messages=[{'role': 'user', 'content': 'hello'}], **extra)


def events(response):
    return [(frame.splitlines()[0][7:], json.loads(frame.split('data: ', 1)[1]))
            for frame in response.get_data(as_text=True).split('\n\n') if frame]


def stream(chunks):
    return Upstream(chunks=chunks, headers={'Content-Type': 'text/event-stream'})


def wire(obj):
    return ('data: ' + json.dumps(obj, ensure_ascii=False) + '\r\n\r\n').encode()


@pytest.mark.parametrize('protocol,frames', [
    ('openai_chat', [{'choices': [{'delta': {'content': '你好🌍'}}]},
                     {'choices': [{'delta': {}, 'finish_reason': 'stop'}]},
                     {'choices': [], 'usage': {'prompt_tokens': 8, 'completion_tokens': 2}}, '[DONE]']),
    ('openai_responses', [{'type': 'response.output_text.delta', 'delta': '你好🌍'},
                          {'type': 'response.completed', 'response': {'usage': {'input_tokens': 8, 'output_tokens': 2}}}]),
    ('anthropic_messages', [{'type': 'content_block_delta', 'delta': {'text': '你好🌍'}},
                            {'type': 'message_delta', 'usage': {'input_tokens': 8, 'output_tokens': 2}},
                            {'type': 'message_stop'}]),
    ('gemini_generate', [{'candidates': [{'content': {'parts': [{'text': '你好🌍'}]}}]},
                         {'candidates': [{'finishReason': 'STOP'}],
                          'usageMetadata': {'promptTokenCount': 8, 'candidatesTokenCount': 2}}]),
])
def test_four_protocols_fragmented_unicode_finish_and_usage(inventory, monkeypatch, protocol, frames):
    row = group()
    row = gw.save_group(dict(row, protocol=protocol), row['id'])
    raw = b''.join(b'data: [DONE]\r\n\r\n' if frame == '[DONE]' else wire(frame) for frame in frames)
    # One-byte chunks split both multibyte characters and CRLF frame boundaries.
    upstream = stream([raw[i:i+1] for i in range(len(raw))] + [AssertionError('read past terminal frame')])
    usage = []
    monkeypatch.setattr(app_module, '_gateway_send', lambda *a, **kw: upstream)
    monkeypatch.setattr(app_module, '_gateway_usage', lambda *args: usage.append(args))
    result = events(app.test_client().post('/api/chat/stream', json=request_body(row)))
    assert ''.join(data['text'] for kind, data in result if kind == 'delta') == '你好🌍'
    assert [kind for kind, _ in result][-1] == 'done'
    assert result[-1][1]['actual_vendor'] == 'Provider'
    assert result[-1][1]['actual_key'] == 'Key1'
    trace = gw.traces()[0]
    assert trace['client_source'] == 'web_chat' and trace['client_tool'] is None
    assert trace['status'] == 'success' and trace['attempts'][0]['status'] == 'success'
    assert trace['usage'].get('input_tokens', trace['usage'].get('prompt_tokens')) == 8
    assert trace['usage'].get('output_tokens', trace['usage'].get('completion_tokens')) == 2
    assert len(usage) == 1 and usage[0][-1] is True and upstream.closed


@pytest.mark.parametrize('cancel_after_delta', [False, True])
def test_cancel_after_ready_or_delta_closes_upstream_without_retry(inventory, cancel_after_delta):
    row = group()
    upstream = stream([wire({'choices': [{'delta': {'content': 'partial'}}]}), b'data: [DONE]\n\n'])
    calls, usage = [], []
    with app.test_request_context():
        iterator = chat.stream_gateway(chat.prepare(request_body(row)),
            lambda *args: calls.append(args) or upstream, lambda *args: usage.append(args))
        assert 'event: ready' in next(iterator)
        if cancel_after_delta:
            assert 'partial' in next(iterator)
        iterator.close()
    assert upstream.closed and len(calls) == 1
    assert gw.traces()[0]['status'] == 'cancelled'
    assert len(usage) == 1 and usage[0][-1] is False
    assert not gw.cooldowns()


@pytest.mark.parametrize('tail', [[], [TimeoutError()], [wire({'error': {'message': 'private-1'}})]])
def test_midstream_failures_are_visible_and_not_replayed(inventory, monkeypatch, tail):
    row = group()
    calls = []
    upstream = stream([wire({'choices': [{'delta': {'content': 'partial'}}]})] + tail)
    monkeypatch.setattr(app_module, '_gateway_send', lambda *a, **kw: calls.append(a) or upstream)
    monkeypatch.setattr(app_module, '_gateway_usage', lambda *a: None)
    result = events(app.test_client().post('/api/chat/stream', json=request_body(row)))
    assert [kind for kind, _ in result] == ['ready', 'delta', 'error']
    assert len(calls) == 1 and upstream.closed
    assert gw.traces()[0]['status'] in ('truncated', 'timeout')
    assert gw.traces()[0]['error_class'] == ('stream_error' if tail and isinstance(tail[0], bytes) else 'timeout' if tail else 'truncated')
    assert result[-1][1]['request_id'] and result[-1][1]['actual_key'] == 'Key1'
    assert 'private-1' not in json.dumps(result)


def test_images_and_text_attachments_keep_history_and_filter_scope(inventory, monkeypatch):
    d, _, keys, _ = inventory
    row = group()
    assert not chat.gateway_targets('multimodal')
    keys['2']['model_metadata'] = {'beta': {'input_modalities': ['text', 'image']}}
    assert chat.gateway_targets('multimodal')
    from test_chat_media import IMAGE
    payload = request_body(row)
    payload.update(mode='multimodal', vendor_id='evil', key_id='evil', model='evil', endpoint='evil', downstream_id='evil')
    payload['messages'] = [
        {'role': 'user', 'content': 'first', 'files': [{'name': 'a.py', 'text': 'print(123)'}], 'images': [IMAGE]},
        {'role': 'assistant', 'content': 'previous'}, {'role': 'user', 'content': 'continue'},
    ]
    calls = []
    def send(member, body, protocol, deadline, **kw):
        calls.append((member, body, protocol))
        return stream([wire({'choices': [{'delta': {'content': 'ok'}}]}), b'data: [DONE]\n\n'])
    monkeypatch.setattr(app_module, '_gateway_send', send)
    monkeypatch.setattr(app_module, '_gateway_usage', lambda *a: None)
    result = events(app.test_client().post('/api/chat/stream', json=payload))
    assert result[-1][0] == 'done' and len(calls) == 1
    member, upstream, protocol = calls[0]
    assert member['key_id'] == '2' and upstream['model'] == 'beta' and protocol == 'openai_chat'
    assert upstream['messages'][0]['content'][1]['image_url']['url'] == IMAGE
    assert 'print(123)' in upstream['messages'][0]['content'][0]['text']
    assert upstream['messages'][1:] == payload['messages'][1:]
    d['routes'] = [d['routes'][0]]  # revoke the only image-capable member
    assert not chat.gateway_targets('multimodal')
    calls.clear()
    result = events(app.test_client().post('/api/chat/stream', json=payload))
    assert result[-1][0] == 'error' and not calls


@pytest.mark.parametrize('change', ['disable_group', 'delete_group', 'disable_owner', 'revoke_routes', 'revoke_protocol'])
def test_revalidate_selection_before_lazy_stream_dispatch(inventory, change):
    d, _, _, _ = inventory
    row = group()
    prepared = chat.prepare(request_body(row))
    if change == 'disable_group':
        gw.save_group(dict(row, enabled=False), row['id'])
    elif change == 'delete_group':
        gw.delete_group(row['id'])
    elif change == 'disable_owner':
        d['enabled'] = False
    elif change == 'revoke_routes':
        d['routes'] = []
    else:
        d['endpoint_types'] = []
    calls = []
    result = ''.join(chat.stream_gateway(prepared, lambda *a: calls.append(a), lambda *a: None))
    assert 'event: error' in result and not calls


def test_sticky_chat_session_and_success_usage(inventory, monkeypatch):
    row = group()
    row = gw.save_group(dict(row, strategy='sticky'), row['id'])
    calls = []
    def send(member, *args, **kwargs):
        calls.append(member['key_id'])
        if len(calls) == 1:
            return ErrorUpstream(503, {'message': 'private-1'})
        return stream([wire({'choices': [{'delta': {'content': 'ok'}}]}), b'data: [DONE]\n\n'])
    monkeypatch.setattr(app_module, '_gateway_send', send)
    monkeypatch.setattr(app_module, '_gateway_usage', lambda *a: None)
    client = app.test_client()
    assert events(client.post('/api/chat/stream', json=request_body(row)))[-1][0] == 'done'
    gw.save_kv_payload('gateway_cooldowns', {})
    assert events(client.post('/api/chat/stream', json=request_body(row)))[-1][0] == 'done'
    assert calls == ['1', '2', '2']


def test_cross_protocol_chat_keeps_gateway_conversion(inventory, monkeypatch):
    row = group()
    monkeypatch.setattr(gw, 'effective_model_endpoints', lambda *a: ['anthropic_messages'])
    calls = []
    def send(member, body, protocol, deadline, **kw):
        calls.append((body, protocol))
        return Upstream(chunks=[json.dumps({'id': 'm', 'type': 'message', 'role': 'assistant',
            'content': [{'type': 'text', 'text': 'converted'}], 'model': member['model'],
            'stop_reason': 'end_turn', 'usage': {'input_tokens': 2, 'output_tokens': 1}}).encode()])
    monkeypatch.setattr(app_module, '_gateway_send', send)
    monkeypatch.setattr(app_module, '_gateway_usage', lambda *a: None)
    result = events(app.test_client().post('/api/chat/stream', json=request_body(row)))
    assert result[-1][0] == 'done'
    assert any(data.get('text') == 'converted' for _, data in result)
    assert calls[0][1] == 'anthropic_messages' and calls[0][0]['stream'] is False


def test_gateway_chat_auth_and_read_only_gate(inventory, monkeypatch):
    row = group()
    monkeypatch.setenv('AI_SWITCH_ACCESS_TOKEN', 'app-test-token')
    client = app.test_client()
    assert client.post('/api/chat/stream', json=request_body(row)).status_code == 401
    assert client.get('/api/chat/targets').status_code == 401
    monkeypatch.setattr(app_module, 'is_read_only', lambda: True)
    assert client.post('/api/chat/stream', json=request_body(row),
                       headers={'X-AI-Switch-Token': 'app-test-token'}).status_code == 403
