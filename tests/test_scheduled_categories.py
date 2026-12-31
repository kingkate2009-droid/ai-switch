"""Text/report execution and edit delay, using isolated persistence only."""
from isolation import assert_output_file
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from app import app
from core import chat, data, scheduled_tasks as tasks
from test_chat import vendor  # noqa: F401
from test_scheduled_tasks import body


def test_local_daily_reports_and_model_delta(tmp_path, monkeypatch):
    from core import health_history
    monkeypatch.setattr(chat, 'prepare', lambda *a, **kw: pytest.fail('unexpected upstream'))
    monkeypatch.setattr(tasks, '_now', lambda: datetime(2026, 12, 13, 17, tzinfo=timezone.utc))
    stamp = '2026-12-12T16:00:00Z'
    data.save_kv_payload('usage', {'records': [{'timestamp':stamp,'cost':1.25}, {'timestamp':stamp},
        {'timestamp':stamp,'_sample':True,'cost':8}, {'timestamp':'2026-12-13T16:00:00Z','cost':3}]})
    monkeypatch.setattr(health_history, '_read_all', lambda: [{'finished_at':stamp,'ok':7,'fail':2}])
    def create(kind):
        return tasks.save(body(tmp_path, type=kind, timezone='Asia/Shanghai', run_at='2099-01-01T00:00:00Z'))['id']
    def run(ident):
        tasks.execute(tasks.claim(ident, manual=True, confirmed=True))
        public = tasks.task_detail(ident)
        assert '_baseline' not in public
        latest = public['runs'][0]
        assert latest['status'] == 'success' and not latest['results'][0]['request_started']
        return Path(latest['files'][0]['path']).read_text()
    cost = run(create('cost_report'))
    assert '2026-12-13' in cost and '1.250000' in cost and '未知费用记录：1' in cost
    assert 'ok: 7' in run(create('health_report'))
    models = ['private-old']
    monkeypatch.setattr(data, 'get_vendors', lambda **kw: [{'id':'v','keys':[{'id':'k','models':models}]}])
    ident = create('model_report')
    assert '首次建立基线' in run(ident)
    models[:] = ['private-new']
    delta = run(ident)
    assert '新增：1' in delta and '移除：1' in delta and 'private' not in delta


def test_inspection_report_resume_preserves_last_written_baseline(tmp_path, monkeypatch):
    from core import health_history, notify, scheduled_outputs
    monkeypatch.setattr(tasks, '_now', lambda: datetime(2026, 12, 13, 17, tzinfo=timezone.utc))
    monkeypatch.setattr(chat, 'prepare', lambda *a, **kw: pytest.fail('unexpected upstream'))
    yesterday, previous = '2026-12-12T16:00:00Z', '2026-12-12T15:59:59Z'
    usage = [{'timestamp': yesterday, 'cost': 2.5}, {'timestamp': previous, 'cost': 1},
             {'timestamp': yesterday, '_synthetic': True, 'cost': 70}]
    data.save_kv_payload('usage', usage)
    monkeypatch.setattr(health_history, '_read_all', lambda: [
        {'finished_at': yesterday, 'fail': 2}, {'finished_at': previous, 'fail': 9}])
    models = ['private-old']
    monkeypatch.setattr(data, 'get_vendors', lambda **kw: [{'id':'v','keys':[{'id':'k','models':models}]}])
    events = []
    monkeypatch.setattr(notify, 'notify', lambda *a, **kw: events.append((a, kw)))
    cfg = body(tmp_path, type='inspection_report', run_at='2099-01-01T00:00:00Z', notify=True)
    with pytest.raises(tasks.TaskError, match='invalid_timezone'):
        tasks.save(dict(cfg, timezone='nonexistent'))
    ident = tasks.save(dict(cfg, timezone='Asia/Shanghai'))['id']

    def read_report():
        detail = tasks.task_detail(ident)
        assert '_baseline' not in detail
        run = detail['runs'][0]
        assert run['status'] == 'success' and len(run['files']) == 1
        assert not run['results'][0]['request_started']
        return Path(run['files'][0]['path']).read_text()

    tasks.execute(tasks.claim(ident, manual=True, confirmed=True))
    report = read_report()
    assert 'fail: 2' in report and '首次建立基线' in report and '+1.500000 USD' in report
    models[:] = ['private-new']
    with monkeypatch.context() as patch:
        def disk_full(*args):
            raise OSError('private disk error')
        patch.setattr(scheduled_outputs, 'save_markdown', disk_full)
        tasks.execute(tasks.claim(ident, manual=True, confirmed=True))
    assert tasks.task_detail(ident)['can_resume']
    data.save_kv_payload('usage', usage + [{'timestamp': yesterday, 'cost': None}])
    tasks.execute(tasks.claim_resume(ident, confirmed=True))
    report = read_report()
    assert '新增：1' in report and '移除：1' in report and '暂不计算差额' in report
    assert [kw['level'] for _, kw in events] == ['info', 'warning', 'info']
    assert 'private' not in report + str(events) and str(tmp_path) not in str(events)


def test_gateway_report_counts_only_sends_in_local_day(monkeypatch, tmp_path):
    from core import gateway
    monkeypatch.setattr(tasks, '_now', lambda: datetime(2026, 12, 15, 1, tzinfo=timezone.utc))
    monkeypatch.setattr(chat, 'prepare', lambda *a, **kw: pytest.fail('unexpected upstream'))
    stamp = '2026-12-13T16:00:00Z'
    gateway.record_trace(dict(at='2026-12-14T16:00:00Z', status='failed', elapsed_ms=999))
    gateway.record_trace(dict(at=stamp, status='success', elapsed_ms=15, attempts=[
        {'status':'cooldown'}, {'usage':{}, 'model':'private'}, {'usage':{}}]))
    gateway.record_trace(dict(at=stamp, status='timeout', elapsed_ms=250, attempts=[
        {'status':'member_busy'}, {'usage':{}}]))
    cfg = body(tmp_path, type='gateway_report', timezone='Asia/Shanghai', run_at='2099-01-01T00:00:00Z')
    with pytest.raises(tasks.TaskError, match='invalid_timezone'):
        tasks.save(dict(cfg, timezone='invalid'))
    ident = tasks.save(cfg)['id']
    tasks.execute(tasks.claim(ident, manual=True, confirmed=True))
    run = tasks.task_detail(ident)['runs'][0]
    text = Path(run['files'][0]['path']).read_text()
    assert '留存请求：2' in text and '成功：1' in text and '超时：1' in text
    assert '成员发送尝试：3' in text and '多次尝试的请求：1' in text
    assert 'P95：250 ms' in text and 'private' not in text and '500' in text
    assert not run['results'][0]['request_started']


def test_pricing_report_distinguishes_exact_family_and_fallback(monkeypatch, tmp_path):
    from core import pricing
    monkeypatch.setattr(pricing, 'get_pricing_table', lambda: {'local/model': {}, 'model': {}, 'family': {}})
    monkeypatch.setattr(data, 'get_vendors', lambda: [{'keys': [
        {'models':['LOCAL/model','other/model','family-v2','unpriced-private']},
        {'models':['local/model']}, {'enabled':False,'models':['ignored']}]}])
    ident = tasks.save(body(tmp_path, type='pricing_report'))['id']
    tasks.execute(tasks.claim(ident, manual=True, confirmed=True))
    run = tasks.task_detail(ident)['runs'][0]
    text = Path(run['files'][0]['path']).read_text()
    assert '去重模型：4' in text and '完整 ID 匹配：1' in text and '去前缀后匹配：1' in text
    assert '仅系列前缀匹配：1' in text and '无匹配：1' in text and 'private' not in text
    assert not run['results'][0]['request_started']


def text_body(path, **extra):
    return body(path, **{'type': 'text', 'vendor_id': 'v', 'key_id': '2', 'model': 'm', 'endpoint': 'openai_chat', **extra})


def test_template_literal_substitution_and_resume_guard(vendor, tmp_path):
    template = 'Topic: {{content}}\nWrite in Chinese.'
    task = tasks.save(text_body(tmp_path, prompt='A $& {{content}}\nB', template=template))
    assert tasks._request(task)['messages'][0]['content'] == 'Topic: A $& {{content}}\nWrite in Chinese.'
    _, run = tasks.claim(task['id'], manual=True, confirmed=True)
    run.update(status='failed')
    run['results'][0].update(status='failed', request_started=True)
    tasks._checkpoint(task['id'], run, final=True)
    tasks.save({'template':'New: {{content}}'}, task['id'])
    with pytest.raises(tasks.TaskError, match='resume_task_changed'):
        tasks.claim_resume(task['id'], confirmed=True)
    for invalid in (False, 'no variable', 'bad\x00{{content}}', '{{content}}{{content}}'):
        with pytest.raises(tasks.TaskError, match='invalid_template'):
            tasks.save(text_body(tmp_path, template=invalid))


def test_speech_loopback_and_private_notifications(vendor, tmp_path, monkeypatch):
    import io
    import wave
    from core import notify
    audio = io.BytesIO()
    with wave.open(audio, 'wb') as wav:
        wav.setparams((1, 2, 8000, 0, 'NONE', 'not compressed'))
        wav.writeframes(bytes(1600))
    calls, notices = [], []
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args): pass
        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            calls.append((self.path, payload))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'bad' if len(calls) == 2 else audio.getvalue())
    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    vendor['api_url'] = f'http://127.0.0.1:{server.server_port}/v1'
    vendor['keys'][1].update(models=['tts-1-hd'], model_health={}, endpoint_capabilities={})
    monkeypatch.setattr(notify, 'notify', lambda *args, **kw: notices.append((args, kw)))
    try:
        cfg = text_body(tmp_path, type='speak', model='tts-1-hd', name='private name', prompt='secret-A\nsecret-B', notify=True)
        cfg.pop('endpoint')
        with pytest.raises(tasks.TaskError, match='speech_too_long'):
            tasks.save(dict(cfg, prompt='A\n' + 'X' * 4097))
        ident = tasks.save(cfg)['id']
        with pytest.raises(tasks.TaskError, match='cost_confirmation_required'):
            tasks.claim(ident, manual=True)
        assert not calls
        tasks.execute(tasks.claim(ident, manual=True, confirmed=True))
        failed = tasks.task_detail(ident)
        assert failed['can_resume'] and not failed['enabled']
        assert failed['runs'][0]['results'][1]['request_started']
        assert not tasks.claim(ident)
        tasks.execute(tasks.claim_resume(ident, confirmed=True))
        run = tasks.task_detail(ident)['runs'][0]
        assert run['status'] == 'success' and len(run['files']) == 2
        assert all(Path(f['path']).suffix == '.wav' and Path(f['path']).read_bytes() == audio.getvalue() for f in run['files'])
        assert [row['input'] for _, row in calls] == ['secret-A', 'secret-B', 'secret-B']
        assert all(path == '/v1/audio/speech' and row['voice'] == 'alloy' for path, row in calls)
        assert [opts['level'] for args, opts in notices] == ['warning', 'info']
        assert all(args[0] == 'scheduled_finished' and not opts.get('force') for args, opts in notices)
        assert not any(t in str(notices) for t in ('private', 'secret', str(tmp_path)))
    finally:
        server.shutdown(); server.server_close()


def test_task_notification_opt_in_and_failed_queue(tmp_path, monkeypatch):
    from core import notify, scheduled_outputs
    monkeypatch.setattr(scheduled_outputs, 'inventory_report', lambda: 'local')
    events = []
    def broken(*args, **kw):
        events.append(args)
        raise RuntimeError('offline')
    monkeypatch.setattr(notify, 'notify', broken)
    for opt in ({}, {'notify': True}):
        ident = tasks.save(body(tmp_path, type='inventory_report', **opt))['id']
        tasks.execute(tasks.claim(ident, manual=True, confirmed=True))
        assert tasks.task_detail(ident)['runs'][0]['status'] == 'success'
        assert len(events) == int(bool(opt))


def test_text_real_http_failure_resume_skip_success_and_headers(vendor, tmp_path):
    calls, fail = [], [True]
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args): pass
        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            calls.append((self.path, dict(self.headers), payload))
            if payload['messages'][0]['content'] == 'B' and fail[0]:
                fail[0] = False
                self.send_response(400); self.end_headers(); return
            self.send_response(200); self.send_header('Content-Type', 'text/event-stream'); self.end_headers()
            self.wfile.write(('data: ' + json.dumps({'choices': [{'delta': {'content': '# 中文 result ' + payload['messages'][0]['content']}}]}) + '\n\ndata: [DONE]\n\n').encode())
    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    vendor['api_url'] = f'http://127.0.0.1:{server.server_port}/v1'
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        task = tasks.save(text_body(tmp_path, prompt='A\nB\nC'))
        assert calls == []
        tasks.execute(tasks.claim(task['id'], manual=True, confirmed=True))
        before = tasks.task_detail(task['id'])
        run = before['runs'][0]
        assert run['error'] == 'upstream_http_400' and not before['enabled']
        saved = Path(run['results'][0]['files'][0]['path']); stat = saved.stat()
        assert saved.read_text() == '# 中文 result A'
        assert_output_file(saved)
        tasks.execute(tasks.claim_resume(task['id'], confirmed=True))
        after = tasks.task_detail(task['id'])['runs'][0]
        assert after['status'] == 'success' and after['id'] == run['id']
        assert after['results'][0] == run['results'][0] and saved.stat() == stat
        assert [c[2]['messages'][0]['content'] for c in calls] == ['A', 'B', 'B', 'C']
        assert all(c[0] == '/v1/chat/completions' and c[1]['Authorization'] == 'Bearer private-2' and c[1]['User-Agent'] == 'test-client' for c in calls)
        assert len(list(tmp_path.glob('*.md'))) == 3
        assert 'private-2' not in json.dumps(after)
    finally:
        server.shutdown(); server.server_close()


@pytest.mark.parametrize('endpoint', chat.PROTOCOLS)
def test_text_protocol_selected_and_binding_checked(vendor, tmp_path, monkeypatch, endpoint):
    task = tasks.save(text_body(tmp_path, endpoint=endpoint))
    prepared = tasks._prepare(data.load_kv_payload(tasks.STORE, {})[task['id']])
    assert prepared[3] == endpoint
    claimed = tasks.claim(task['id'], manual=True, confirmed=True)
    vendor['keys'][1]['api_key'] = 'rotated'
    monkeypatch.setattr(chat, 'stream_chat', lambda _: pytest.fail('must not send'))
    tasks.execute(claimed)
    assert tasks.task_detail(task['id'])['runs'][0]['error'] == 'connection_changed'
    assert not list(tmp_path.glob('*.md'))


@pytest.mark.parametrize('events,error', [
    ([chat.sse('delta', text='partial')], 'incomplete_text_result'),
    ([chat.sse('done')], 'incomplete_text_result'),
    ([chat.sse('tool', value='dangerous shell'), chat.sse('done')], 'text_tools_unsupported'),
    ([chat.sse('error', message='Upstream response timed out')], 'generation_timeout'),
    ([chat.sse('error', message='private-2 hidden')], 'generation_failed'),
])
def test_text_incomplete_or_tool_result_not_saved(vendor, tmp_path, monkeypatch, events, error):
    task = tasks.save(text_body(tmp_path))
    monkeypatch.setattr(chat, 'stream_chat', lambda _: iter(events))
    tasks.execute(tasks.claim(task['id'], manual=True, confirmed=True))
    run = tasks.task_detail(task['id'])['runs'][0]
    assert run['error'] == error and not list(tmp_path.iterdir())
    assert 'private-2' not in json.dumps(run)


def test_report_local_only_no_inventory_mutation_or_secrets(tmp_path, monkeypatch):
    snapshot = [{'id': 'v', 'name': 'DO NOT EXPORT', 'api_url': 'https://secret.invalid',
                 'keys': [{'id': '1', 'api_key': 'NEVER EXPORT', 'models': ['m'], 'skip_health_monitoring': True}]}]
    monkeypatch.setattr(data, 'get_vendors', lambda **_: snapshot)
    monkeypatch.setattr(chat, 'prepare', lambda *a, **k: pytest.fail('report must not prepare upstream'))
    monkeypatch.setattr(chat, 'stream_chat', lambda *a, **k: pytest.fail('report must not send'))
    original = json.dumps(snapshot)
    task = tasks.save(body(tmp_path, type='inventory_report', prompt='', vendor_id='', key_id='', model=''))
    assert task['prompt'] == 'inventory_report' and not task.get('connection_binding')
    with pytest.raises(tasks.TaskError, match='cost_confirmation_required'):
        tasks.claim(task['id'], manual=True)
    tasks.execute(tasks.claim(task['id'], manual=True, confirmed=True))
    run = tasks.task_detail(task['id'])['runs'][0]
    text = Path(run['files'][0]['path']).read_text()
    assert run['status'] == 'success' and len(run['results']) == 1
    assert 'suppliers: 1' in text and 'health_monitor_opt_outs: 1' in text
    assert 'NEVER EXPORT' not in text and 'DO NOT EXPORT' not in text and 'secret.invalid' not in text
    assert json.dumps(snapshot) == original


@pytest.mark.parametrize('schedule', ['once', 'daily', 'interval'])
def test_edit_defaults_hour_and_keeps_recurrence(vendor, tmp_path, monkeypatch, schedule):
    now = datetime(2026, 12, 14, 0, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(tasks, '_now', lambda: now)
    task = tasks.save(text_body(tmp_path, schedule=schedule, run_at=(now + timedelta(minutes=5)).isoformat(),
                                daily_time='09:30', timezone='Asia/Shanghai', interval_minutes=7))
    now += timedelta(days=1)
    saved = tasks.save({'name': 'Edited'}, task['id'])
    assert tasks._date(saved['next_run_at']) == now + timedelta(hours=1)
    assert saved['schedule'] == schedule
    assert tasks._next(saved, now + timedelta(hours=1)) == (
        None if schedule == 'once' else (now + timedelta(hours=1, minutes=7)).isoformat() if schedule == 'interval'
        else (now + timedelta(hours=1, minutes=30)).isoformat())
    if schedule == 'once':
        custom = now + timedelta(hours=3)
        assert tasks.save({'run_at': custom.isoformat()}, task['id'])['next_run_at'] == custom.isoformat()


def test_api_types_and_no_cross_type_or_protocol_resume(vendor, tmp_path, monkeypatch):
    client = app.test_client()
    assert client.get('/api/scheduled-tasks').json['task_types'] == list(tasks.TYPES)
    task = tasks.save(text_body(tmp_path))
    with pytest.raises(tasks.TaskError, match='task_type_changed'):
        tasks.save({'type': 'inventory_report'}, task['id'])
    monkeypatch.setattr(chat, 'stream_chat', lambda _: iter([chat.sse('error', message='Upstream HTTP 400')]))
    tasks.execute(tasks.claim(task['id'], manual=True, confirmed=True))
    tasks.save({'endpoint': 'openai_responses'}, task['id'])
    with pytest.raises(tasks.TaskError, match='resume_task_changed'):
        tasks.claim_resume(task['id'], confirmed=True)


def test_text_unlimited_prompts_only_for_trusted_schedule(vendor, tmp_path, monkeypatch):
    prompt = '中' * 200001
    task = tasks.save(text_body(tmp_path, prompt=prompt + '\n' + 'A\n' * 1001))
    assert len(tasks.prompt_lines(task['prompt'])) == 1002
    sent = []
    def stream(prepared):
        sent.append(prepared[2]['messages'][0]['content'])
        yield chat.sse('delta', text='OK')
        yield chat.sse('done')
    monkeypatch.setattr(chat, 'stream_chat', stream)
    task = tasks.save({'prompt': prompt}, task['id'])
    tasks.execute(tasks.claim(task['id'], manual=True, confirmed=True))
    assert sent == [prompt]
    request = tasks._request(task)
    request['unlimited_scheduled_text'] = True
    with pytest.raises(ValueError, match='200,000'):
        chat.prepare(request)


def test_report_due_schedule_failure_resume_and_restart(tmp_path, monkeypatch):
    from core import scheduled_outputs
    task = tasks.save(body(tmp_path, type='inventory_report', enabled=True, cost_confirmed=True))
    next_at = tasks._date(task['next_run_at'])
    assert tasks.claim(task['id'], now=next_at - timedelta(seconds=1)) is None
    claimed = tasks.claim(task['id'], now=next_at)
    with pytest.raises(tasks.TaskError, match='task_running'):
        tasks.claim(task['id'], now=next_at)
    monkeypatch.setattr(scheduled_outputs, 'inventory_report', lambda: (_ for _ in ()).throw(OSError('disk test')))
    tasks.execute(claimed)
    run = tasks.task_detail(task['id'])['runs'][0]
    assert run['error'] == 'execution_failed' and not run['results'][0]['request_started']
    monkeypatch.setattr(scheduled_outputs, 'inventory_report', lambda: '# Local counts')
    tasks.execute(tasks.claim_resume(task['id'], confirmed=True))
    after = tasks.task_detail(task['id'])['runs'][0]
    assert after['id'] == run['id'] and after['status'] == 'success'
    old_path = Path(after['files'][0]['path'])
    tasks.execute(tasks.claim(task['id'], manual=True, confirmed=True, restart=True))
    new_run = tasks.task_detail(task['id'])['runs'][0]
    assert new_run['id'] != run['id'] and old_path.exists() and len(list(tmp_path.glob('*.md'))) == 2
