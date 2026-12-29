import json
import copy
import subprocess
import sys
import pytest
from core import chat, chat_media
from app import app

IMAGE = 'data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a2ioAAAAASUVORK5CYII='


@pytest.fixture
def vendor(monkeypatch):
    stamp = '2026-11-17T00:00:00+00:00'
    models = {'text-only': ['openai_chat'], 'gpt-4o': list(chat.PROTOCOLS),
              'gpt-image-1': ['openai_images'], 'sora-2': ['openai_videos']}
    key = {'id': '1', 'api_key': 'secret-one', 'enabled': True, 'models': list(models),
           'model_health': {m: {'healthy': True, 'checked_at': stamp} for m in models},
           'endpoint_capabilities': {m: {'checked_at': stamp, 'detected': eps, 'checks': {ep: {'healthy': True, 'checked_at': stamp} for ep in eps}} for m, eps in models.items()}}
    key2 = copy.deepcopy(key); key2.update(id='2', api_key='secret-two')
    key2['model_health']['gpt-4o']['healthy'] = False
    v = {'id': 'v', 'name': 'Mock', 'api_url': 'https://example.invalid/v1', 'keys': [key, key2]}
    monkeypatch.setattr(chat, 'get_vendor', lambda _: v)
    monkeypatch.setattr(chat, 'get_vendors', lambda: [v])
    monkeypatch.setattr(chat_media, 'get_vendor', lambda _: v)
    return v


def body(mode='image', model='gpt-image-1', endpoint='openai_images'):
    return {'vendor_id': 'v', 'key_id': '1', 'mode': mode, 'model': model, 'endpoint': endpoint,
            'messages': [{'role': 'user', 'content': 'describe this'}]}


def test_modes_filter_each_key_and_reject_wrong_mode(vendor):
    assert len(chat.targets('text')) == 2
    rows = chat.targets('multimodal')
    assert len(rows) == 1 and [m['id'] for m in rows[0]['models']] == ['gpt-4o']
    assert rows[0]['models'][0]['vision_source'] == 'family'
    for mode, mid in [('image', 'gpt-image-1'), ('video', 'sora-2')]:
        assert [m['id'] for m in chat.targets(mode)[0]['models']] == [mid]
    assert app.test_client().post('/api/chat/stream', json=body(mode='text')).status_code == 400
    assert app.test_client().get('/api/chat/targets?mode=unknown').status_code == 400
    vendor['keys'][0]['models'] = [{'id': 'gpt-4o', 'input_modalities': ['text']}]
    assert chat.targets('multimodal') == []


@pytest.mark.parametrize('endpoint', chat.PROTOCOLS)
def test_multimodal_wire_formats(vendor, endpoint):
    req = body('multimodal', 'gpt-4o', endpoint)
    req['messages'][0]['images'] = [IMAGE]
    _, _, payload, _ = chat.prepare(req)
    if endpoint == 'openai_chat':
        assert payload['messages'][0]['content'][1]['image_url']['url'] == IMAGE
    elif endpoint == 'openai_responses':
        assert payload['input'][0]['content'][1] == {'type': 'input_image', 'image_url': IMAGE}
    elif endpoint == 'anthropic_messages':
        assert payload['messages'][0]['content'][1]['source']['data'] == IMAGE.split(',')[1]
    else:
        assert payload['contents'][0]['parts'][1]['inlineData']['data'] == IMAGE.split(',')[1]
    req['mode'] = 'text'
    with pytest.raises(ValueError, match='multimodal'): chat.prepare(req)


def mock_session(monkeypatch, responses):
    calls, closed = [], []
    class Response:
        status_code = 200
        def __init__(self, data): self.data = data
        def __enter__(self): return self
        def __exit__(self, *a): closed.append('response')
        def iter_content(self, *a): yield json.dumps(self.data).encode()
    class Session:
        def __enter__(self): return self
        def __exit__(self, *a): closed.append('session')
        def post(self, url, **kw):
            calls.append(('POST', url, kw)); return Response(responses.pop(0))
        def get(self, url, **kw):
            calls.append(('GET', url, kw)); return Response(responses.pop(0))
    monkeypatch.setattr(chat_media.requests, 'Session', Session)
    monkeypatch.setattr(chat_media.time, 'sleep', lambda _: None)
    return calls, closed


def test_image_generation_and_auth(vendor, monkeypatch):
    calls, closed = mock_session(monkeypatch, [{'data': [{'b64_json': IMAGE.split(',')[1]}]}])
    result = app.test_client().post('/api/chat/stream', json=body()).get_data(as_text=True)
    assert 'event: media' in result and IMAGE in result and 'event: done' in result
    assert calls[0][1].endswith('/v1/images/generations')
    assert calls[0][2]['headers']['Authorization'] == 'Bearer secret-one'
    assert calls[0][2]['json']['model'] == 'gpt-image-1'
    assert closed == ['response', 'session']


@pytest.mark.parametrize(('mode', 'model', 'ep'), [
    ('image', 'gpt-image-1', 'openai_images'), ('video', 'sora-2', 'openai_videos'),
])
def test_unprobed_media_inventory_is_selectable_without_paid_health_check(vendor, monkeypatch, mode, model, ep):
    key = vendor['keys'][0]
    key['model_health'] = {}
    key['endpoint_capabilities'] = {}
    key['fetch_models'] = False
    key['model_aliases'] = {model: 'My media model'}
    original = copy.deepcopy(vendor)
    client = app.test_client()
    rows = client.get('/api/chat/targets?mode=' + mode).json['targets']
    selected = next(t for t in rows if t['key_id'] == '1')['models']
    assert [m['id'] for m in selected] == [model]
    assert selected[0]['name'] == 'My media model'
    assert selected[0]['configured_only'] == [ep]
    assert selected[0]['capabilities']['evidence']['status'] != 'verified'
    assert all(t['key_id'] != '1' for t in chat.targets('text'))
    calls, _ = mock_session(monkeypatch, [{'data': [{'url': 'https://example.invalid/asset'}]}])
    result = client.post('/api/chat/stream', json=body(mode, model, ep)).get_data(as_text=True)
    assert 'event: media' in result and 'event: done' in result
    assert len(calls) == 1 and calls[0][0] == 'POST'
    assert calls[0][2]['json']['model'] == model
    assert vendor == original  # Do not invent health evidence or change inventory.


@pytest.mark.parametrize('exclusion', ['key_disabled', 'key_archived', 'vendor_archived',
    'no_credential', 'model_disabled', 'model_failed', 'endpoint_failed', 'manual_excluded'])
def test_media_inventory_send_cannot_bypass_exclusions(vendor, exclusion):
    key = vendor['keys'][0]
    key['model_health'] = {}
    key['endpoint_capabilities'] = {}
    if exclusion == 'key_disabled': key['enabled'] = False
    if exclusion == 'key_archived': key['archived'] = True
    if exclusion == 'vendor_archived': vendor['archived'] = True
    if exclusion == 'no_credential': key['api_key'] = ''
    if exclusion == 'model_disabled': key['disabled_models'] = ['gpt-image-1']
    if exclusion == 'model_failed': key['model_health'] = {'gpt-image-1': {'healthy': False}}
    if exclusion == 'endpoint_failed': key['endpoint_capabilities'] = {'gpt-image-1': {'checks': {'openai_images': {'healthy': False}}}}
    if exclusion == 'manual_excluded': key['endpoint_capabilities'] = {'gpt-image-1': {'mode': 'manual', 'selected': []}}
    assert chat.chat_endpoints(key, 'gpt-image-1', 'image', vendor) == []
    assert all(t['key_id'] != '1' for t in chat.targets('image'))
    assert app.test_client().post('/api/chat/stream', json=body()).status_code == 400


def test_media_endpoint_evidence_does_not_need_separate_model_health(vendor):
    key = vendor['keys'][0]
    key['model_health'] = {}
    row = chat.targets('image')[0]['models'][0]
    assert row['endpoints'] == ['openai_images'] and row['configured_only'] == []
    assert chat.prepare(body())[3] == 'openai_images'


def test_media_metadata_and_manual_endpoint_selection(vendor):
    key = vendor['keys'][0]
    key['models'] = [{'id': 'custom-art', 'output_modalities': ['image']}]
    key['model_health'] = {}; key['endpoint_capabilities'] = {}
    assert chat.targets('image')[0]['models'][0]['id'] == 'custom-art'
    key['endpoint_capabilities']['custom-art'] = {'mode': 'manual', 'selected': ['openai_images']}
    assert chat.chat_endpoints(key, 'custom-art', 'image', vendor) == ['openai_images']
    key['models'] = [{'id': 'gpt-image-1', 'output_modalities': ['text']}]
    assert all(t['key_id'] != '1' for t in chat.targets('image'))


def test_free_ai_native_image_contract_and_url_normalization(vendor, monkeypatch):
    vendor['api_url'] = 'https://api.free.ai/v1'
    key = vendor['keys'][0]; key['model_health'] = {}; key['endpoint_capabilities'] = {}
    vendor['headers'] = {'X-Custom': 'retained', 'Authorization': 'not-the-selected-key'}
    req = body(); req['size'] = '1792x1024'
    calls, _ = mock_session(monkeypatch, [{'image_url': 'https://example.invalid/image.png'}])
    result = app.test_client().post('/api/chat/stream', json=req).get_data(as_text=True)
    assert 'event: media' in result and 'event: done' in result
    assert len(calls) == 1 and calls[0][1] == 'https://api.free.ai/v1/image/generate/'
    assert calls[0][2]['json'] == {'model': 'gpt-image-1', 'prompt': 'describe this', 'aspect_ratio': '16:9'}
    assert calls[0][2]['headers']['X-Custom'] == 'retained'
    assert calls[0][2]['headers']['Authorization'] == 'Bearer secret-one'
    vendor['api_url'] = 'https://api.free.ai.example.invalid/v1'
    assert chat.prepare(body())[0] == 'https://api.free.ai.example.invalid/v1/images/generations'


@pytest.mark.parametrize('asynchronous', [False, True])
def test_free_ai_native_video_contract_and_bound_status(vendor, monkeypatch, asynchronous):
    vendor['api_url'] = 'https://api.free.ai/v1'
    result = {'video_url': 'https://example.invalid/clip.mp4'}
    replies = [{'job_id': 'free-job', 'status': 'queued'}, result] if asynchronous else [result]
    calls, _ = mock_session(monkeypatch, replies)
    stream = ''.join(chat_media.stream_media(chat.prepare(body('video', 'sora-2', 'openai_videos'))))
    assert 'event: done' in stream and 'clip.mp4' in stream
    assert calls[0][1] == 'https://api.free.ai/v1/video/generate/'
    if asynchronous:
        assert calls[1][1] == 'https://api.free.ai/v1/status/free-job/'
        frame = next(f for f in stream.split('\n\n') if f.startswith('event: progress'))
        token = json.loads(frame.split('data: ')[1])['task_ref']
        ref = chat_media.chat_video_refs.lookup(token)
        assert ref['adapter'] == 'free_ai' and ref['task_url'].endswith('/v1/status/free-job/')
        assert ref['url'] == ref['task_url']
    assert len([c for c in calls if c[0] == 'POST']) == 1
    req = body('video', 'sora-2', 'openai_videos'); req['seconds'] = '4'
    with pytest.raises(ValueError, match='default'):
        chat.prepare(req)


def test_free_ai_task_identity_and_missing_output_fail_closed(vendor, monkeypatch):
    from core import video_adapters
    with pytest.raises(ValueError, match='ID mismatch'):
        video_adapters.normalize({'job_id': 'different', 'video_url': 'https://example.invalid/x'}, 'free_ai', 'original')
    vendor['api_url'] = 'https://api.free.ai/v1'
    calls, _ = mock_session(monkeypatch, [{'job_id': 'free-job', 'status': 'completed'}])
    stream = ''.join(chat_media.stream_media(chat.prepare(body('video', 'sora-2', 'openai_videos'))))
    assert 'event: error' in stream and 'event: done' not in stream
    assert len(calls) == 1


def test_unknown_video_state_stops_polling_but_preserves_original_task(vendor, monkeypatch):
    vendor['api_url'] = 'https://api.free.ai/v1'
    calls, _ = mock_session(monkeypatch, [{'job_id': 'free-job', 'status': 'queued'}, {'status': 'unknown'}])
    stream = ''.join(chat_media.stream_media(chat.prepare(body('video', 'sora-2', 'openai_videos'))))
    assert 'event: error' in stream and 'event: done' not in stream
    assert 'query the original task' in stream
    assert [c[0] for c in calls] == ['POST', 'GET']
    frame = next(f for f in stream.split('\n\n') if f.startswith('event: progress'))
    token = json.loads(frame.split('data: ')[1])['task_ref']
    assert chat_media.chat_video_refs.lookup(token)['task_id'] == 'free-job'


@pytest.mark.parametrize(('model', 'expected'), [
    ('thinkingmachines/inkling-2-mini', 'chat'), ('inkling', 'chat'),
    ('kling-3.0', 'video'), ('provider/kling-v1', 'video'),
])
def test_video_name_classification_does_not_match_inkling(model, expected):
    from core.endpoints import model_modality
    assert model_modality(model) == expected


def test_video_task_polling_and_signed_content(vendor, monkeypatch):
    calls, closed = mock_session(monkeypatch, [{'id': 'vid-1', 'status': 'queued'}, {'id': 'vid-1', 'status': 'in_progress', 'progress': 50}, {'id': 'vid-1', 'status': 'completed'}])
    result = app.test_client().post('/api/chat/stream', json=body('video', 'sora-2', 'openai_videos')).get_data(as_text=True)
    assert 'event: progress' in result and '"progress": 50' in result
    assert 'event: media' in result and 'event: done' in result
    assert [c[0] for c in calls] == ['POST', 'GET', 'GET']
    assert calls[1][1].endswith('/videos/vid-1')
    assert 'secret-one' not in result
    frame = next(f for f in result.split('\n\n') if f.startswith('event: media'))
    link = json.loads(frame.split('data: ')[1])['assets'][0]['url']
    decoded = chat_media.chat_video_refs.lookup(link.rsplit('/', 1)[1])
    assert decoded['key_id'] == '1' and decoded['url'].endswith('/videos/vid-1/content')
    assert app.test_client().get('/api/chat/media/content/tampered').status_code == 410
    assert closed[-1] == 'session'


@pytest.mark.parametrize('response', [{'id': 'vid', 'status': 'failed'}, {'error': {'message': 'secret-one'}}, {'unexpected': True}])
def test_video_errors(vendor, monkeypatch, response):
    mock_session(monkeypatch, [response])
    result = ''.join(chat_media.stream_media(chat.prepare(body('video', 'sora-2', 'openai_videos'))))
    assert 'event: error' in result and 'event: done' not in result and 'secret-one' not in result


def test_video_stop_closes_session_without_poll(vendor, monkeypatch):
    calls, closed = mock_session(monkeypatch, [{'id': 'vid', 'status': 'queued'}])
    stream = chat_media.stream_media(chat.prepare(body('video', 'sora-2', 'openai_videos')))
    next(stream); assert 'progress' in next(stream)
    stream.close()
    assert len(calls) == 1 and closed == ['response', 'session']


def test_stopped_video_can_query_original_task_without_creation(vendor, monkeypatch):
    calls, _ = mock_session(monkeypatch, [{'id':'vid-original', 'status':'queued'}])
    stream=chat_media.stream_media(chat.prepare(body('video','sora-2','openai_videos')))
    next(stream)
    event=next(stream)
    token=json.loads(event.split('data: ')[1])['task_ref']
    stream.close()
    assert chat_media.chat_video_refs.lookup(token)['task_id']=='vid-original'
    reads=[]
    result={'id':'vid-original','status':'in_progress'}
    class Response:
        status_code=200
        def __enter__(self): return self
        def __exit__(self,*args): pass
        def iter_content(self,*args): yield json.dumps(result).encode()
    def get(url,**kwargs):
        reads.append((url,kwargs)); return Response()
    monkeypatch.setattr(chat_media.requests,'get',get)
    client=app.test_client(); path='/api/chat/media/tasks/'+token+'/status'
    assert client.post(path).json['status']=='in_progress'
    result['status']='completed'
    assert client.post(path).json['assets']==[{'kind':'video','url':'/api/chat/media/content/'+token}]
    for status in ('failed','cancelled'):
        result['status']=status
        response=client.post(path)
        assert response.json['status']==status and response.json['assets']==[]
    result['id']='other-task'
    assert client.post(path).status_code==502
    vendor['keys'][0]['enabled']=False
    assert client.post(path).status_code==404
    assert len(reads)==5 and len(calls)==1
    assert all(url.endswith('/videos/vid-original') and kw['allow_redirects'] is False for url,kw in reads)
    assert client.post('/api/chat/media/tasks/v1-'+'0'*32+'/status').status_code==410


def test_durable_video_reference_survives_process_and_enforces_binding(vendor, monkeypatch):
    from core import chat_video_refs as refs, data
    identity = {'vendor_id': 'v', 'key_id': '1'}
    token = refs.save(identity, vendor['api_url']+'/videos/vid/content', vendor, vendor['keys'][0], task_id='vid')
    # A fresh interpreter loads only the isolated SQLite store, with no signer state.
    script = '''import sys,json
from pathlib import Path
from core import data,chat_video_refs
data.SQLITE_PATH=Path(sys.argv[1]); data.DATA_DIR=data.SQLITE_PATH.parent
print(json.dumps(chat_video_refs.lookup(sys.argv[2])))
'''
    loaded = json.loads(subprocess.check_output([sys.executable, '-c', script, str(data.SQLITE_PATH), token], text=True))
    assert loaded['url'].endswith('/videos/vid/content') and loaded['key_id']=='1'
    assert loaded['task_id']=='vid' and loaded['task_url'].endswith('/videos/vid')
    assert 'secret-one' not in json.dumps(loaded)
    calls, closed = [], []
    class Upstream:
        status_code = 206
        headers = {'Content-Range': 'bytes 0-3/4', 'Content-Length': '4', 'Accept-Ranges': 'bytes'}
        def iter_content(self, *_): yield b'clip'
        def close(self): closed.append(True)
    def get(url, **kwargs):
        calls.append((url,kwargs)); return Upstream()
    monkeypatch.setattr(chat_media.requests, 'get', get)
    client = app.test_client()
    result = client.get('/api/chat/media/content/'+token, headers={'Range':'bytes=0-3'})
    assert result.status_code==206 and result.data==b'clip' and closed
    assert result.headers['Content-Range']=='bytes 0-3/4'
    assert calls[0][1]['headers']['Range']=='bytes=0-3'
    assert calls[0][1]['headers']['Authorization']=='Bearer secret-one'
    assert calls[0][1]['allow_redirects'] is False
    for field, value in [('api_key','rotated'), ('enabled',False)]:
        old=vendor['keys'][0].get(field)
        vendor['keys'][0][field]=value
        assert client.get('/api/chat/media/content/'+token).status_code in (404,409)
        vendor['keys'][0][field]=old
    vendor['api_url']='https://changed.invalid/v1'
    assert client.get('/api/chat/media/content/'+token).status_code==409
    assert len(calls)==1
    with data.edit_kv_payload(refs.STORE,{}) as records:
        records[token[3:]]['expires_at']=0
    assert client.get('/api/chat/media/content/'+token).status_code==410


def test_video_reference_capacity_and_destination(vendor, monkeypatch):
    from core import chat_video_refs as refs, data
    monkeypatch.setattr(refs,'MAX_REFS',1)
    args=({'vendor_id':'v','key_id':'1'},vendor['api_url']+'/videos/a/content',vendor,vendor['keys'][0])
    token=refs.save(*args)
    with pytest.raises(ValueError, match='storage full'): refs.save(*args)
    with pytest.raises(ValueError, match='destination'):
        refs.save(args[0],'https://other.invalid/videos/a/content',vendor,vendor['keys'][0])
    with data.edit_kv_payload(refs.STORE,{}) as records: records[token[3:]]['expires_at']=0
    assert refs.save(*args)!=token


def test_task_recovery_inventory_is_local_filtered_and_authenticated(vendor, monkeypatch):
    from core import chat_video_refs as refs, data
    import app as module
    monkeypatch.setattr(data,'get_vendors',lambda:[vendor])
    def no_network(*args,**kwargs): raise AssertionError('Inventory must not call upstream')
    monkeypatch.setattr(chat_media.requests,'get',no_network)
    token=refs.save({'vendor_id':'v','key_id':'1'},vendor['api_url']+'/videos/orphan/content',
                    vendor,vendor['keys'][0],task_id='orphan',model='sora-2')
    refs.save({'vendor_id':'v','key_id':'1'},vendor['api_url']+'/videos/legacy/content',vendor,vendor['keys'][0])
    client=app.test_client()
    monkeypatch.setattr(module,'_get_access_token',lambda:'management-secret')
    assert client.get('/api/chat/media/tasks').status_code==401
    headers={'X-AI-Switch-Token':'management-secret'}
    monkeypatch.setattr(module,'is_read_only',lambda:True)
    response=client.get('/api/chat/media/tasks',headers=headers)
    assert response.status_code==200 and response.headers['Cache-Control']=='private, no-store'
    items=response.json['items']
    assert len(items)==1 and items[0]['task_ref']==token and items[0]['model']=='sora-2'
    assert set(items[0])=={'task_ref','job_id','vendor_name','model','created_at','expires_at'}
    assert 'secret-one' not in response.get_data(as_text=True) and 'example.invalid' not in response.get_data(as_text=True)
    assert client.post('/api/chat/media/tasks/'+token+'/status',headers=headers).status_code==403
    for field,value in [('enabled',False),('archived',True),('api_key','rotated')]:
        previous=vendor['keys'][0].get(field)
        vendor['keys'][0][field]=value
        assert client.get('/api/chat/media/tasks',headers=headers).json['items']==[]
        if previous is None: vendor['keys'][0].pop(field,None)
        else: vendor['keys'][0][field]=previous
    with data.edit_kv_payload(refs.STORE,{}) as records: records[token[3:]]['expires_at']=0
    assert client.get('/api/chat/media/tasks',headers=headers).json['items']==[]


@pytest.mark.parametrize('endpoint', chat.PROTOCOLS)
def test_text_attachments_reach_each_protocol(vendor, endpoint):
    req = body('text', 'gpt-4o', endpoint)
    req['messages'][0]['files'] = [{'name': 'notes.md', 'text': 'attachment evidence 123'}]
    payload = chat.prepare(req)[2]
    assert 'attachment evidence 123' in json.dumps(payload)
    assert 'notes.md' in json.dumps(payload)
    req['messages'][0]['files'][0]['text'] = 'x' * 100001
    with pytest.raises(ValueError, match='100,000'): chat.prepare(req)


def test_attachment_budget_and_roles(vendor):
    req = body('text', 'gpt-4o', 'openai_chat')
    req['messages'][0]['files'] = [{'name': 'a.txt', 'text': 'x' * 100000}] * 2
    with pytest.raises(ValueError, match='200,000'): chat.prepare(req)
    req['messages'].insert(0, {'role': 'assistant', 'content': 'hello', 'files': [{'name': 'a.txt', 'text': 'data'}]})
    with pytest.raises(ValueError, match='user chat'): chat.prepare(req)
