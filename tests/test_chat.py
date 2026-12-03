import json
import pytest
from core import chat
from app import app
from test_gateway import inventory as gateway_inventory, group as create_gateway_group


@pytest.fixture
def vendor(monkeypatch):
    stamp = '2026-11-01T00:00:00+00:00'
    def key(ident):
        return {'id': ident, 'name': 'Key ' + ident, 'api_key': 'private-' + ident,
                'models': ['m'], 'enabled': True, 'model_health': {'m': {'healthy': True, 'checked_at': stamp}},
                'endpoint_capabilities': {'m': {'checked_at': stamp, 'detected': list(chat.PROTOCOLS),
                    'checks': {ep: {'healthy': True, 'checked_at': stamp} for ep in chat.PROTOCOLS}}}}
    v = {'id': 'v', 'name': 'Vendor', 'api_url': 'https://example.invalid/v1',
         'headers': {'User-Agent': 'test-client', 'Authorization': 'wrong'}, 'keys': [key('1'), key('2')]}
    monkeypatch.setattr(chat, 'get_vendors', lambda: [v])
    monkeypatch.setattr(chat, 'get_vendor', lambda ident: v if ident == 'v' else None)
    return v


def body(endpoint='openai_chat'):
    return {'vendor_id': 'v', 'key_id': '2', 'model': 'm', 'endpoint': endpoint,
            'messages': [{'role': 'user', 'content': '你好'}, {'role': 'assistant', 'content': 'Hello'}, {'role': 'user', 'content': '继续'}]}


def test_all_keys_and_no_credentials(vendor):
    rows = app.test_client().get('/api/chat/targets').json['targets']
    assert [row['key_id'] for row in rows] == ['1', '2']
    assert all('target_id' not in row for row in rows)
    assert 'private' not in json.dumps(rows)
    vendor['keys'][1]['model_health']['m']['healthy'] = False
    assert len(chat.targets()) == 1
    assert app.test_client().post('/api/chat/stream', json=body()).status_code == 400


@pytest.mark.parametrize('template',[{}, {'user-agent':'local-fixture/1', 'Accept':'text/event-stream',
                                        'X-Deployment':'example', 'api-key':'stale', 'Authorization':'stale'}])
def test_responses_pin_matches_health_request_on_wire(vendor, monkeypatch, template):
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from core import health_checker, providers

    seen = []
    class Receiver(BaseHTTPRequestHandler):
        def do_POST(self):
            raw = self.rfile.read(int(self.headers['Content-Length']))
            seen.append((self.command, self.path, {k.lower():v for k,v in self.headers.items()}, json.loads(raw)))
            self.send_response(200); self.send_header('Content-Type','text/event-stream'); self.end_headers()
            self.wfile.write(b'data: {"type":"response.output_text.delta","delta":"OK"}\n\ndata: {"type":"response.completed"}\n\n')

    server=ThreadingHTTPServer(('127.0.0.1',0),Receiver)
    thread=threading.Thread(target=server.serve_forever,daemon=True); thread.start()
    try:
        vendor.update(name='ai-chatflowsai-com', endpoint_type='openai_responses', headers=template,
                      proxy_target=f'http://127.0.0.1:{server.server_port}/relay/v1/responses')
        key=vendor['keys'][1]; state=key['endpoint_capabilities']['m']
        state.update(detected=['openai_chat'], checks={'openai_chat':state['checks']['openai_chat']})
        client=app.test_client(); choice=next(t for t in client.get('/api/chat/targets').json['targets'] if t.get('key_id')=='2')['models'][0]
        assert choice['endpoints']==choice['configured_only']==['openai_responses']
        assert client.post('/api/chat/stream',json=body('openai_chat')).status_code==400 and not seen

        monkeypatch.setattr(health_checker,'get_vendor',lambda _:vendor)
        monkeypatch.setattr(providers,'_session_local',threading.local())
        monkeypatch.setattr(providers,'_extra_headers',threading.local())
        monkeypatch.setattr(providers,'probe_prompt',lambda:'你好')
        result=health_checker.check_model_endpoints('v','2','m',persist=False)
        assert result['detected']==['openai_responses']
        request=body('openai_responses'); request['messages']=request['messages'][:1]
        events=client.post('/api/chat/stream',json=request).get_data(as_text=True)
        assert 'event: done' in events and 'OK' in events
        assert len(seen)==2 and seen[0]==seen[1]
        method,path,headers,payload=seen[0]
        assert (method,path)==('POST','/relay/v1/responses') and headers['authorization']=='Bearer private-2'
        assert 'api-key' not in headers and headers['content-type']=='application/json'
        if template:
            assert headers['x-deployment']=='example' and headers['user-agent']=='local-fixture/1'
        assert payload=={'input':'你好','stream':True,'model':'m','store':False}
        state['checks']['openai_responses']={'healthy':False}; assert client.post('/api/chat/stream',json=request).status_code==400
        del state['checks']['openai_responses']; state.update(mode='manual',selected=['openai_chat'])
        assert client.post('/api/chat/stream',json=request).status_code==400 and len(seen)==2
    finally:
        server.shutdown(); server.server_close(); thread.join(timeout=2)


@pytest.mark.parametrize('endpoint', chat.PROTOCOLS)
def test_protocol_payload_and_selected_key_auth(vendor, endpoint):
    url, headers, payload, ep = chat.prepare(body(endpoint))
    assert ep == endpoint
    assert 'private-1' not in str(headers)
    assert 'private-2' in str(headers)
    assert 'wrong' not in str(headers)
    if endpoint == 'openai_responses':
        assert payload['input'] == body()['messages']
    elif endpoint == 'gemini_generate':
        assert payload['contents'][1]['role'] == 'model'
    else:
        assert payload['messages'] == body()['messages']


@pytest.mark.parametrize('endpoint,frames', [
    ('openai_chat', [{'choices': [{'delta': {'content': '你好'}}]}, {'choices': [{'delta': {}, 'finish_reason': 'stop'}]}]),
    ('openai_responses', [{'type': 'response.output_text.delta', 'delta': '你好'}, {'type': 'response.completed'}]),
    ('anthropic_messages', [{'type': 'content_block_delta', 'delta': {'text': '你好'}}, {'type': 'message_stop'}]),
    ('gemini_generate', [{'candidates': [{'content': {'parts': [{'text': '你好'}]}}]}, {'candidates': [{'finishReason': 'STOP'}]}]),
])
def test_streaming_and_cleanup(vendor, monkeypatch, endpoint, frames):
    closed = []
    class Response:
        status_code = 200
        def __enter__(self): return self
        def __exit__(self, *a): closed.append('response')
        def iter_lines(self, **kw):
            for frame in frames:
                yield 'data: ' + json.dumps(frame)
                yield ''
    class Session:
        def __enter__(self): return self
        def __exit__(self, *a): closed.append('session')
        def post(self, *a, **kw): return Response()
    monkeypatch.setattr(chat.requests, 'Session', Session)
    stream = chat.stream_chat(chat.prepare(body(endpoint)))
    assert 'ready' in next(stream)
    assert '你好' in next(stream)
    assert closed == []  # first text arrives before upstream completion
    assert 'done' in ''.join(stream)
    assert closed == ['response', 'session']
    closed.clear()
    stream = chat.stream_chat(chat.prepare(body(endpoint)))
    next(stream)
    stream.close()
    assert closed == ['response', 'session']


def test_validation(vendor):
    for messages in ([], [{'role': 'system', 'content': 'bad'}], [{'role': 'user', 'content': ''}]):
        with pytest.raises(ValueError): chat.prepare({**body(), 'messages': messages})


@pytest.mark.parametrize('status,lines,message', [
    (401, [], 'HTTP 401'),
    (200, ['data: {"choices":[{"delta":{"content":"partial"}}]}', ''], 'before completion'),
    (200, ['data: not-json', ''], 'Invalid'),
    (200, ['data: {"error":{"message":"private-2"}}', ''], 'could not complete'),
])
def test_stream_failures_are_visible_and_redacted(vendor, monkeypatch, status, lines, message):
    class Response:
        status_code = status
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def iter_lines(self, **kw): return iter(lines)
    class Session:
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def post(self, *a, **kw): return Response()
    monkeypatch.setattr(chat.requests, 'Session', Session)
    result = app.test_client().post('/api/chat/stream', json=body()).get_data(as_text=True)
    assert 'event: error' in result and message in result
    assert 'event: done' not in result and 'private-2' not in result


def test_routes_require_app_auth(vendor, monkeypatch):
    monkeypatch.setenv('AI_SWITCH_ACCESS_TOKEN', 'local-test-token')
    client = app.test_client()
    assert client.get('/api/chat/targets').status_code == 401
    assert client.post('/api/chat/stream', json=body()).status_code == 401
    assert client.get('/api/chat/targets', headers={'X-AI-Switch-Token': 'local-test-token'}).status_code == 200


def test_gateway_group_target_is_secret_free_and_mode_scoped(vendor, gateway_inventory):
    import copy
    d, _, keys, _ = gateway_inventory
    create_gateway_group()
    d['name'] = 'Chat gateway'
    d['api_key'] = 'downstream-secret-private'
    targets = app.test_client().get('/api/chat/targets').json['targets']
    group_target = next(t for t in targets if t['kind'] == 'gateway_group')
    assert group_target['target_id'].startswith('group:')
    assert group_target['models'][0]['id'] == 'coding-main'
    assert 'downstream-secret-private' not in json.dumps(targets)
    assert 'private-1' not in json.dumps(targets)
    assert app.test_client().get('/api/chat/targets?mode=image').json['targets'] == [
        t for t in chat.targets('image')
    ]
    disabled = copy.deepcopy(chat.gateway_targets('text'))
    assert disabled
    from core import gateway as gw
    row = gw.groups()[0]
    gw.save_group({**row, 'enabled': False}, row['id'])
    assert not chat.gateway_targets('text')


def test_chat_gateway_group_dispatches_fallback_and_persists_details(vendor, gateway_inventory, monkeypatch):
    import json
    import app as app_module
    d, _, _, _ = gateway_inventory
    create_gateway_group(client_model='coding-chat/v2')
    calls = []
    class Response:
        status_code = 200
        headers = {'Content-Type': 'text/event-stream'}
        def __init__(self, chunks): self.chunks = chunks; self.closed = False
        def iter_content(self, **kwargs): yield from self.chunks
        def close(self): self.closed = True
    first = Response([b'{"error":{"message":"temporary"}}'])
    second = Response([b'data: {"choices":[{"delta":{"content":"group answer"}}]}\n\n', b'data: [DONE]\n\n'])
    def send(member, payload, endpoint, deadline, **kwargs):
        calls.append((member['key_id'], payload['model'], endpoint))
        return first if member['key_id'] == '1' else second
    monkeypatch.setattr(app_module, '_gateway_send', send)
    monkeypatch.setattr(app_module, '_gateway_usage', lambda *args: None)
    body = {'target_type': 'gateway_group', 'group_id': 'ignored', 'model': 'coding-chat/v2', 'mode': 'text',
            'messages': [{'role': 'user', 'content': 'hello'}]}
    from core import gateway as gw
    body['group_id'] = gw.groups()[0]['id']
    response = app.test_client().post('/api/chat/stream', json=body)
    text = response.get_data(as_text=True)
    assert response.status_code == 200
    assert 'group answer' in text and 'event: done' in text
    done = next(json.loads(frame.split('data: ', 1)[1]) for frame in text.split('\n\n') if frame.startswith('event: done'))
    assert done['actual_model'] == 'beta'
    assert done['requested_model'] == 'coding-chat/v2'
    assert done['actual_vendor'] == 'Provider' and done['actual_key'] == 'Key2'
    assert done['request_id'] and done['detail_url'].endswith(done['request_id'])
    assert done['fallback'][0]['reason'] == 'empty_stream'
    assert calls == [('1', 'alpha', 'openai_chat'), ('2', 'beta', 'openai_chat')]
    assert first.closed and second.closed
    assert 'private-1' not in text and 'downstream-secret' not in text
    trace = gw.traces()[0]
    assert trace['status'] == 'success'
    assert [a['status'] for a in trace['attempts']] == ['empty_stream', 'success']
    assert trace['requested_model'] == 'coding-chat/v2' and trace['actual_model'] == 'beta'
    detail = app.test_client().get(done['detail_url'])
    assert detail.status_code == 200 and detail.json['id'] == done['request_id']


def test_gateway_chat_rejects_disabled_or_cross_scope_group(vendor, gateway_inventory):
    import copy
    from core import gateway as gw
    d, _, _, _ = gateway_inventory
    create_gateway_group()
    row = gw.groups()[0]
    request_body = {'target_type': 'gateway_group', 'group_id': row['id'], 'model': row['name'],
                    'mode': 'text', 'messages': [{'role': 'user', 'content': 'hello'}]}
    gw.save_group({**row, 'enabled': False}, row['id'])
    assert app.test_client().post('/api/chat/stream', json=request_body).status_code == 400
    gw.save_group(row, row['id'])
    d['routes'] = []
    assert app.test_client().post('/api/chat/stream', json=request_body).status_code == 400
