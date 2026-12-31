"""Schedules, image persistence and safety with isolated SQLite/local upstreams."""
from isolation import assert_output_file
import base64
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from app import app
from core import chat, chat_media, data, scheduled_tasks as tasks


def image_bytes():
    from PIL import Image
    stream = io.BytesIO()
    Image.new('RGB', (8, 8), (20, 80, 180)).save(stream, format='PNG')
    return stream.getvalue()


@pytest.fixture
def vendor(monkeypatch):
    key = {'id': 'k', 'name': 'Selected Key', 'enabled': True, 'api_key': 'local-test-secret',
           'models': ['gpt-image-1'], 'model_aliases': {'gpt-image-1': 'Picture alias'}}
    vendor = {'id': 'v', 'name': 'Local images', 'api_url': 'https://example.invalid/v1',
              'headers': {'X-Test': 'retained', 'Authorization': 'wrong'}, 'keys': [key]}
    monkeypatch.setattr(chat, 'get_vendor', lambda ident: vendor if ident == 'v' else None)
    monkeypatch.setattr(chat, 'get_vendors', lambda: [vendor])
    return vendor


def body(path, **extra):
    return {'name': 'Morning picture', 'type': 'image', 'vendor_id': 'v', 'key_id': 'k',
            'model': 'gpt-image-1', 'prompt': 'Blue ceramic teapot', 'output_dir': str(path),
            'schedule': 'once', 'run_at': (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(), **extra}


def test_crud_defaults_and_no_secrets_or_network(vendor, tmp_path, monkeypatch):
    monkeypatch.setattr(chat_media.requests, 'Session', lambda: pytest.fail('save must not send'))
    client = app.test_client()
    response = client.post('/api/scheduled-tasks', json=body(tmp_path))
    assert response.status_code == 201, response.json
    task = response.json
    assert task['enabled'] is False and task['runs'] == []
    assert 'connection_binding' not in task and 'api_key' not in task
    assert client.get('/api/scheduled-tasks').json['items'] == [task]
    task_body = body(tmp_path, name='Updated')
    assert client.put('/api/scheduled-tasks/' + task['id'], json=task_body).json['name'] == 'Updated'
    assert client.post('/api/scheduled-tasks/' + task['id'] + '/run', json={}).status_code == 409
    assert client.post('/api/scheduled-tasks/' + task['id'] + '/pause', json={}).json['enabled'] is False
    assert client.delete('/api/scheduled-tasks/' + task['id']).status_code == 200
    assert client.get('/api/scheduled-tasks').json['items'] == []
    assert client.delete('/api/scheduled-tasks/missing').status_code == 404


@pytest.mark.parametrize('change,error', [
    ({'name': ''}, 'invalid_name'), ({'type': 'video'}, 'unsupported_type'),
    ({'enabled': True}, 'cost_confirmation_required'), ({'enabled': 'yes'}, 'invalid_enabled'),
    ({'size': 'bad'}, 'invalid_size'), ({'output_dir': 'relative'}, 'absolute_directory_required'),
    ({'schedule': 'cron'}, 'invalid_schedule'),
    ({'run_at': '2026-01-01T10:00'}, 'invalid_time'),
    ({'run_at': '2000-01-01T00:00:00Z'}, 'future_time_required'),
    ({'schedule': 'interval', 'interval_minutes': 0}, 'invalid_interval'),
    ({'schedule': 'interval', 'interval_minutes': True}, 'invalid_interval'),
    ({'schedule': 'daily', 'daily_time': '25:00'}, 'invalid_daily_time'),
    ({'schedule': 'daily', 'daily_time': '09:00', 'timezone': 'not/a/zone'}, 'invalid_timezone'),
    ({'api_key': 'must not accept'}, 'invalid_fields'),
])
def test_invalid_tasks_fail_before_submission(vendor, tmp_path, change, error):
    with pytest.raises(tasks.TaskError, match=error):
        tasks.save(body(tmp_path, **change))
    assert tasks.tasks() == []


def test_target_revalidation_and_fee_consent(vendor, tmp_path):
    task = tasks.save(body(tmp_path, schedule='interval', interval_minutes=5, enabled=True, cost_confirmed=True))
    assert task['enabled'] is True
    with pytest.raises(tasks.TaskError, match='cost_confirmation_required'):
        tasks.save({'name': 'Revised'}, task['id'])
    vendor['keys'][0]['enabled'] = False
    with pytest.raises(tasks.TaskError, match='target_unavailable'):
        tasks.save(body(tmp_path))


def test_schedule_timezones_and_skip_backlog(vendor, tmp_path, monkeypatch):
    now = datetime(2026, 12, 11, 0, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(tasks, '_now', lambda: now)
    task = tasks.save(body(tmp_path, schedule='daily', daily_time='09:00', timezone='Asia/Shanghai'))
    assert task['next_run_at'] == '2026-12-11T01:00:00+00:00'
    assert tasks._next(task, datetime(2026, 12, 13, 2, tzinfo=timezone.utc)) == '2026-12-14T01:00:00+00:00'
    interval = tasks.save(body(tmp_path, schedule='interval', interval_minutes=60, enabled=True, cost_confirmed=True))
    later = now + timedelta(days=3)
    claimed = tasks.claim(interval['id'], now=later)
    assert claimed is not None
    current = next(t for t in tasks.tasks() if t['id'] == interval['id'])
    assert current['next_run_at'] == (later + timedelta(hours=1)).isoformat()
    assert len(current['runs']) == 1


def test_atomic_claim_only_one_concurrent_submission(vendor, tmp_path):
    task = tasks.save(body(tmp_path))
    def claim(_):
        try:
            return tasks.claim(task['id'], manual=True, confirmed=True)
        except tasks.TaskError as exc:
            assert str(exc) == 'task_running'
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(claim, range(4)))
    assert len([r for r in results if r]) == 1
    for action in (lambda: tasks.delete(task['id']), lambda: tasks.save(body(tmp_path), task['id'])):
        with pytest.raises(tasks.TaskError, match='task_running'):
            action()
    assert tasks.pause(task['id'])['enabled'] is False


def test_restart_marks_dead_owner_interrupted_without_retry(vendor, tmp_path, monkeypatch):
    task = tasks.save(body(tmp_path, schedule='interval', enabled=True, cost_confirmed=True))
    tasks.claim(task['id'], manual=True, confirmed=True)
    tasks.recover()  # our process is still alive; don't steal from another worker
    assert tasks.tasks()[0]['running_id']
    monkeypatch.setattr(tasks, '_owner_alive', lambda pid: False)
    tasks.recover()
    recovered = tasks.tasks()[0]
    assert 'running_id' not in recovered and recovered['enabled'] is False
    assert recovered['runs'][0]['status'] == 'interrupted'
    tasks.tick()
    assert len(tasks.tasks()[0]['runs']) == 1


def test_local_http_generation_selected_key_headers_and_image_save(vendor, tmp_path):
    calls = []
    raw = image_bytes()
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args): pass
        def do_POST(self):
            calls.append((self.path, dict(self.headers), json.loads(self.rfile.read(int(self.headers['Content-Length'])))))
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.end_headers()
            self.wfile.write(json.dumps({'data': [{'b64_json': base64.b64encode(raw).decode()}]}).encode())
    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    vendor['api_url'] = f'http://127.0.0.1:{server.server_port}/v1'
    try:
        task = tasks.save(body(tmp_path, enabled=True, cost_confirmed=True))
        claimed = tasks.claim(task['id'], now=datetime.now(timezone.utc) + timedelta(hours=2))
        tasks.execute(claimed)
        result = tasks.tasks()[0]
        assert result['enabled'] is False and result['next_run_at'] is None
        run = result['runs'][0]
        assert run['status'] == 'success', run
        assert len(calls) == 1
        assert calls[0][0] == '/v1/images/generations'
        assert calls[0][1]['Authorization'] == 'Bearer local-test-secret'
        assert calls[0][1]['X-Test'] == 'retained'
        assert calls[0][2] == {'model': 'gpt-image-1', 'prompt': 'Blue ceramic teapot', 'n': 1}
        path = Path(run['files'][0]['path'])
        assert path.parent == tmp_path and path.read_bytes() == raw
        if os.name != 'nt':
            assert_output_file(path)
        persisted = json.dumps(data.load_kv_payload(tasks.STORE, {}))
        assert 'local-test-secret' not in persisted and 'b64_json' not in persisted
        tasks.tick()
        assert len(calls) == 1
    finally:
        server.shutdown(); server.server_close()


@pytest.mark.parametrize('failure', ['error', 'invalid-image', 'changed-credential', 'disabled', 'missing-directory'])
def test_failure_pauses_without_retry(vendor, tmp_path, monkeypatch, failure):
    task = tasks.save(body(tmp_path, schedule='interval', enabled=True, cost_confirmed=True))
    calls = []
    def stream(prepared):
        calls.append(prepared)
        if failure == 'error':
            yield chat.sse('error', message='private upstream content')
        else:
            yield chat.sse('media', assets=[{'kind': 'image', 'url': 'data:image/png;base64,YmFk'}])
            yield chat.sse('done')
    monkeypatch.setattr(chat_media, 'stream_media', stream)
    if failure == 'changed-credential': vendor['keys'][0]['api_key'] = 'new-secret'
    if failure == 'disabled': vendor['keys'][0]['disabled_models'] = ['gpt-image-1']
    if failure == 'missing-directory': tmp_path.rmdir()
    tasks.execute(tasks.claim(task['id'], manual=True, confirmed=True))
    current = tasks.tasks()[0]
    assert current['runs'][0]['status'] == 'failed'
    assert current['enabled'] is False
    assert len(calls) == (1 if failure in ('error', 'invalid-image') else 0)
    tasks.tick()
    assert len(current['runs']) == 1
    assert 'private upstream content' not in json.dumps(current)


def test_directory_picker_and_exclusive_file_creation(vendor, tmp_path):
    child = tmp_path / 'images'; child.mkdir()
    (tmp_path / 'private.txt').write_text('private')
    (tmp_path / '.hidden').mkdir()
    assert tasks.directories(str(tmp_path))['directories'] == [{'name': 'images', 'path': str(child)}]
    first = tasks._save_image(image_bytes(), str(child), 'task', 'run', 0)
    with pytest.raises(FileExistsError):
        tasks._save_image(image_bytes(), str(child), 'task', 'run', 0)
    assert Path(first['path']).read_bytes() == image_bytes()
    client = app.test_client()
    response = client.post('/api/scheduled-tasks/directories', json={'path': str(tmp_path)})
    assert response.status_code == 200 and 'private.txt' not in response.get_data(as_text=True)


@pytest.mark.parametrize('url', ['http://127.0.0.1/x', 'http://[::1]/x', 'http://169.254.169.254/x', 'file:///etc/passwd', 'http://u:p@example.com/x'])
def test_private_image_download_blocked(url):
    with pytest.raises(tasks.TaskError, match='unsafe_image_url'):
        tasks._download(url)


def test_read_only_and_origin_protection(vendor, tmp_path, monkeypatch):
    client = app.test_client()
    assert client.post('/api/scheduled-tasks', json=body(tmp_path), headers={'Origin': 'https://evil.invalid'}).status_code == 403
    assert client.post('/api/scheduled-tasks/directories', data='path=/').status_code == 415
    monkeypatch.setattr(data, 'is_read_only', lambda: True)
    with pytest.raises(tasks.TaskError, match='read_only'):
        tasks.save(body(tmp_path))
    assert client.post('/api/scheduled-tasks', json=body(tmp_path)).status_code == 403
    tasks.tick()
    assert tasks.tasks() == []


def test_image_redirect_cannot_reach_private_network(monkeypatch):
    calls = []
    monkeypatch.setattr(tasks.socket, 'getaddrinfo', lambda *a, **k: [(2, 1, 6, '', ('93.184.216.34', 443))])
    class Connection:
        def __init__(self, *a, **k): pass
        def request(self, method, path, headers):
            calls.append((method, path, headers))
        def getresponse(self):
            class Response:
                status = 302
                def getheader(self, _): return 'http://127.0.0.1/private'
            return Response()
        def close(self): pass
    monkeypatch.setattr(tasks.http.client, 'HTTPSConnection', Connection)
    with pytest.raises(tasks.TaskError, match='unsafe_image_url'):
        tasks._download('https://images.example.test/picture')
    assert len(calls) == 1
    assert not any(k.lower() in ('authorization', 'cookie', 'x-test') for k in calls[0][2])


def test_dns_mixed_public_private_is_blocked(monkeypatch):
    monkeypatch.setattr(tasks.socket, 'getaddrinfo', lambda *a, **k: [
        (2, 1, 6, '', ('93.184.216.34', 443)), (2, 1, 6, '', ('10.0.0.1', 443))])
    with pytest.raises(tasks.TaskError, match='unsafe_image_url'):
        tasks._download('https://images.example.test/x')


def test_auth_required_for_task_and_directory_apis(monkeypatch):
    monkeypatch.setenv('AI_SWITCH_ACCESS_TOKEN', 'local-auth-secret')
    client = app.test_client()
    assert client.get('/api/scheduled-tasks').status_code == 401
    assert client.post('/api/scheduled-tasks/directories', json={}).status_code == 401
    assert client.get('/api/scheduled-tasks', headers={'X-AI-Switch-Token': 'local-auth-secret'}).status_code == 200


def test_manual_run_endpoint_preserves_next_schedule(vendor, tmp_path, monkeypatch):
    task = tasks.save(body(tmp_path, schedule='interval', interval_minutes=60))
    class ImmediateThread:
        def __init__(self, target, args, **kwargs): self.target, self.args = target, args
        def start(self): self.target(*self.args)
    monkeypatch.setattr(tasks.threading, 'Thread', ImmediateThread)
    raw = image_bytes()
    calls = []
    def stream(prepared):
        calls.append(prepared)
        yield chat.sse('media', assets=[{'kind': 'image', 'url': 'data:image/png;base64,' + base64.b64encode(raw).decode()}])
        yield chat.sse('done')
    monkeypatch.setattr(chat_media, 'stream_media', stream)
    response = app.test_client().post('/api/scheduled-tasks/' + task['id'] + '/run', json={'cost_confirmed': True})
    assert response.status_code == 202 and 'owner_pid' not in response.json
    current = tasks.tasks()[0]
    assert len(calls) == 1 and current['runs'][0]['status'] == 'success'
    assert current['next_run_at'] == task['next_run_at'] and not current['enabled']
    assert 'owner_pid' not in current['runs'][0]


def test_public_download_pins_validated_address_without_credentials(monkeypatch):
    connected, requests = [], []
    monkeypatch.setattr(tasks.socket, 'getaddrinfo', lambda *a, **k: [(2, 1, 6, '', ('93.184.216.34', 443))])
    monkeypatch.setattr(tasks.socket, 'create_connection', lambda address, *a: connected.append(address))
    raw = image_bytes()
    class Connection:
        def __init__(self, host, port, **kwargs):
            assert host == 'images.example.test' and port == 443 and 'context' in kwargs
        def request(self, method, path, headers):
            self._create_connection(('images.example.test', 443), 30)
            requests.append((method, path, headers))
        def getresponse(self):
            class Response:
                status = 200
                def read(self, limit): return raw
            return Response()
        def close(self): pass
    monkeypatch.setattr(tasks.http.client, 'HTTPSConnection', Connection)
    assert tasks._download('https://images.example.test?signature=private') == raw
    assert connected == [('93.184.216.34', 443)]
    assert requests[0][1] == '/?signature=private'
    assert set(requests[0][2]) == {'Accept', 'User-Agent'}


def test_task_with_actual_sqlite_inventory_survives_cache_reload(tmp_path):
    vendor = data.add_vendor('Persisted supplier', 'openai', 'https://example.invalid/v1')
    key = data.add_key(vendor['id'], 'Persisted Key', 'fake-local-persistence-secret')
    data.update_key_data(vendor['id'], key['id'], models=['gpt-image-1'],
                         model_aliases={'gpt-image-1': 'Saved alias'}, skip_health_monitoring=True)
    task = tasks.save(body(tmp_path, vendor_id=vendor['id'], key_id=key['id']))
    data._invalidate_doc_cache()
    listed = app.test_client().get('/api/scheduled-tasks').json['items']
    assert listed == [task]
    targets = app.test_client().get('/api/chat/targets?mode=image').json['targets']
    selected = next(t for t in targets if t['vendor_id'] == vendor['id'])
    assert selected['models'][0]['name'] == 'Saved alias'
    assert data.get_vendor(vendor['id'])['keys'][0]['skip_health_monitoring'] is True
    assert 'fake-local-persistence-secret' not in json.dumps(data.load_kv_payload(tasks.STORE, {}))


def test_free_ai_task_uses_existing_native_image_contract(vendor, tmp_path):
    vendor['api_url'] = 'https://api.free.ai/v1'
    task = tasks.save(body(tmp_path, size='1536x1024'))
    url, headers, payload, endpoint, _ = chat.prepare(tasks._request(task))
    assert url == 'https://api.free.ai/v1/image/generate/'
    assert payload == {'model': 'gpt-image-1', 'prompt': 'Blue ceramic teapot', 'aspect_ratio': '3:2'}
    assert headers['Authorization'] == 'Bearer local-test-secret' and endpoint == 'openai_images'


def test_inventory_validation_does_not_hold_sqlite_write_lock(vendor, tmp_path, monkeypatch):
    prepare = chat.prepare
    def validate(body, **kwargs):
        conn = data._sqlite_connection()
        try:
            conn.execute('PRAGMA busy_timeout=100')
            conn.execute('BEGIN IMMEDIATE')  # Another writer must not be blocked by validation.
        finally:
            conn.rollback()
            conn.close()
        return prepare(body, **kwargs)
    monkeypatch.setattr(chat, 'prepare', validate)
    assert tasks.save(body(tmp_path))['name'] == 'Morning picture'


def test_concurrent_task_change_is_not_overwritten(vendor, tmp_path, monkeypatch):
    task = tasks.save(body(tmp_path, schedule='interval', enabled=True, cost_confirmed=True))
    validate = tasks._validate
    def validate_then_pause(body, previous):
        result = validate(body, previous)
        tasks.pause(task['id'])
        return result
    monkeypatch.setattr(tasks, '_validate', validate_then_pause)
    with pytest.raises(tasks.TaskError, match='task_changed'):
        tasks.save({'name': 'Stale edit', 'cost_confirmed': True}, task['id'])
    current = tasks.tasks()[0]
    assert current['name'] == 'Morning picture' and current['enabled'] is False
