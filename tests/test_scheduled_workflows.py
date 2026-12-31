"""Workflow ordering, handoff integrity and UI against isolated storage."""
import base64
import json
from datetime import timedelta
from pathlib import Path
import threading

import pytest
from werkzeug.serving import make_server

from app import app
from core import chat, chat_media, data, scheduled_outputs, scheduled_tasks as tasks
from test_chat import vendor  # noqa: F401
from test_scheduled_tasks import body, image_bytes


def reports(*names):
    return [{'type': name + '_report'} for name in names]


@pytest.fixture
def steps(vendor):
    vendor['keys'][0].update(models=['gpt-image-1', 'tts-1-hd'], model_health={}, endpoint_capabilities={})
    return [dict(type='text', vendor_id='v', key_id='2', model='m', endpoint='openai_chat', prompt='Line A\nLine B'),
            dict(type='image', vendor_id='v', key_id='1', model='gpt-image-1'),
            dict(type='speak', vendor_id='v', key_id='1', model='tts-1-hd')]


def test_invalid_workflows_and_confirmation(tmp_path, steps):
    client = app.test_client()
    cfg = body(tmp_path, type='workflow')
    for invalid in [[], None, [None, {}], steps[:1], steps[::-1], steps[1:], reports('inventory', 'inventory'),
                    [steps[0], *reports('cost')], [steps[0], dict(steps[1], prompt='custom')],
                    [dict(steps[0], prompt=' '), steps[1]], reports('cost', 'no_such')]:
        assert client.post('/api/scheduled-tasks', json=dict(cfg, steps=invalid)).status_code == 400
    cfg['steps'] = steps
    assert client.post('/api/scheduled-tasks', json=dict(cfg, enabled=True)).json['error'] == 'cost_confirmation_required'
    task = tasks.save(cfg)
    path = '/api/scheduled-tasks/' + task['id'] + '/run'
    assert client.post(path, json={}).json['error'] == 'cost_confirmation_required'
    assert client.post(path, json={'cost_confirmed': True, 'revision': 'stale'}).json['error'] == 'task_changed'
    assert not tasks.task_detail(task['id'])['runs']


def test_workflow_cost_states_cap_and_resume(tmp_path, steps, monkeypatch):
    draft = dict(steps[0], prompt='Draft {{item}}', items=['one', 'two'])
    edit = dict(steps[0], type='transform', source=1, prompt='Edit {{content}}')
    task = tasks.save(body(tmp_path, type='workflow', steps=[draft, edit], budget_usd=0.000001))
    states = iter([('reported', 0.000001), ('estimated', 0.000001)])
    def fake_text(_prepared, on_usage=None):
        state, cost = next(states)
        on_usage(state, cost, {'prompt_tokens': 100, 'completion_tokens': 100})
        return 'A'
    monkeypatch.setattr(scheduled_outputs, 'text_result', fake_text)
    tasks.execute(tasks.claim(task['id'], manual=True, confirmed=True, revision=task['updated_at']))
    paused = tasks.task_detail(task['id'])['runs'][0]
    assert paused['status'] == 'paused' and paused['error'] == 'budget_exceeded'
    assert paused['results'][0]['cost_status'] == 'reported'
    assert paused['cost_summary']['reported'] == 1
    assert paused['cost_summary']['total_usd'] == 0.000001
    assert paused['results'][1]['status'] == 'pending'

    unknown = tasks.save(body(tmp_path, type='workflow', steps=[dict(draft, items=['one', 'two']), edit], budget_usd=1))
    monkeypatch.setattr(scheduled_outputs, 'text_result', lambda _: 'A')
    tasks.execute(tasks.claim(unknown['id'], manual=True, confirmed=True, revision=unknown['updated_at']))
    detail = tasks.task_detail(unknown['id'])['runs'][0]
    assert detail['status'] == 'paused' and detail['error'] == 'budget_cost_unknown'
    assert detail['cost_summary']['unknown'] == 1


@pytest.mark.parametrize('endpoint,frame,expected', [
    ('openai_chat', {'usage': {'prompt_tokens': 8, 'completion_tokens': 2, 'cost': 0.004}},
     {'prompt_tokens': 8, 'completion_tokens': 2, 'reported_cost_usd': 0.004}),
    ('openai_responses', {'response': {'usage': {'input_tokens': 8, 'output_tokens': 2}}},
     {'prompt_tokens': 8, 'completion_tokens': 2}),
    ('anthropic_messages', {'usage': {'input_tokens': 8, 'output_tokens': 2}},
     {'prompt_tokens': 8, 'completion_tokens': 2}),
    ('gemini_generate', {'usageMetadata': {'promptTokenCount': 8, 'candidatesTokenCount': 2, 'totalTokenCount': 10}},
     {'prompt_tokens': 8, 'completion_tokens': 2, 'total_tokens': 10}),
])
def test_scheduled_usage_normalization(endpoint, frame, expected):
    assert chat._scheduled_usage(endpoint, frame) == expected


def test_report_order_independent_baselines_and_resume(tmp_path, monkeypatch):
    monkeypatch.setattr(chat, 'prepare', lambda *a, **kw: pytest.fail('report upstream'))
    models = ['old']
    monkeypatch.setattr(data, 'get_vendors', lambda **kw: [{'id':'v','keys':[{'id':'k','models':models}]}])
    task = tasks.save(body(tmp_path, type='workflow', steps=reports('model','inspection'), schedule='interval',
                           interval_minutes=7, enabled=True, cost_confirmed=True))
    ident = task['id']
    with monkeypatch.context() as patch:
        patch.setitem(tasks.REPORTS, 'inspection_report', lambda t: 1/0)
        tasks.execute(tasks.claim(ident, now=tasks._now() + timedelta(minutes=8)))
    failed = tasks.task_detail(ident)
    assert not failed['enabled'] and failed['can_resume']
    assert [r['status'] for r in failed['runs'][0]['results']] == ['success', 'failed']
    first = failed['runs'][0]['files'][0]
    tasks.execute(tasks.claim_resume(ident, confirmed=True, revision=task['updated_at']))
    run = tasks.task_detail(ident)['runs'][0]
    assert run['status'] == 'success' and run['files'][0] == first
    assert all('首次建立基线' in Path(f['path']).read_text() for f in run['files'])
    models[:] = ['new']
    tasks.execute(tasks.claim(ident, manual=True, confirmed=True, revision=task['updated_at']))
    run = tasks.task_detail(ident)['runs'][0]
    assert len(run['files']) == 2 and all('新增：1' in Path(f['path']).read_text() for f in run['files'])


def test_draft_integrity_and_paid_resume(tmp_path, steps, monkeypatch):
    calls = []
    draft = 'Final draft\n第二行'
    def stream(prepared):
        calls.append('text')
        yield chat.sse('delta', text=draft)
        yield chat.sse('done')
    def image(prepared):
        calls.append('image')
        if calls.count('image') == 1:
            yield chat.sse('error', message='Upstream HTTP 503')
            return
        url = 'data:image/png;base64,' + base64.b64encode(image_bytes()).decode()
        yield chat.sse('media', assets=[{'kind': 'image', 'url': url}])
        yield chat.sse('done')
    monkeypatch.setattr(chat, 'stream_chat', stream)
    monkeypatch.setattr(chat_media, 'stream_media', image)
    monkeypatch.setattr(scheduled_outputs, 'speech_result', lambda prepared: calls.append('speech') or b'audio')
    task = tasks.save(body(tmp_path, type='workflow', steps=steps))
    ident = task['id']
    prepared = []
    original = chat.prepare
    def observe(request, **kwargs):
        prepared.append(request['messages'][0]['content'])
        return original(request, **kwargs)
    monkeypatch.setattr(chat, 'prepare', observe)
    tasks.execute(tasks.claim(ident, manual=True, confirmed=True, revision=task['updated_at']))
    run = tasks.task_detail(ident)['runs'][0]
    assert [r['status'] for r in run['results']] == ['success','failed','skipped']
    assert prepared == ['Line A\nLine B', draft]
    path = Path(run['files'][0]['path'])
    path.write_text('altered')
    tasks.execute(tasks.claim_resume(ident, confirmed=True, revision=task['updated_at']))
    failed = tasks.task_detail(ident)['runs'][0]
    assert failed['error'] == 'draft_unavailable' and not failed['results'][1]['request_started']
    assert calls == ['text','image']
    # Restore the exact bytes: text mode would translate LF to CRLF on Windows.
    path.write_bytes(draft.encode('utf-8'))
    changed = tasks.save({'steps':[steps[0],steps[2]]}, ident)
    with pytest.raises(tasks.TaskError, match='flow_changed'):
        tasks.claim_resume(ident, confirmed=True, revision=changed['updated_at'])
    restored = tasks.save({'steps':steps}, ident)
    tasks.execute(tasks.claim_resume(ident, confirmed=True, revision=restored['updated_at']))
    public = tasks.task_detail(ident)
    assert public['runs'][0]['status'] == 'success', public
    assert calls == ['text','image','image','speech'] and prepared[-2:] == [draft,draft]
    assert len(public['runs'][0]['files']) == 3
    assert '_bindings' not in public and 'private-' not in str(data.load_kv_payload(tasks.STORE, {}))


def test_invalid_transform_links_and_templates(steps, tmp_path):
    draft, image, speech = steps
    edit = dict(draft, type='transform', prompt='Rewrite: {{content}}')
    for source in (0, -1, True, '1', None, 2, 3, 4):
        with pytest.raises(tasks.TaskError, match='invalid_source'):
            tasks.save(body(tmp_path, type='workflow', steps=[draft, image, dict(edit, source=source)]))
    for template in ('no placeholder', '{{content}} + {{content}}'):
        with pytest.raises(tasks.TaskError, match='invalid_template'):
            tasks.save(body(tmp_path, type='workflow', steps=[draft, dict(edit, prompt=template)]))
    with pytest.raises(tasks.TaskError, match='invalid_steps'):
        tasks.save(body(tmp_path, type='workflow', steps=[draft] + [edit] * 11 + [speech]))


@pytest.fixture
def backup(steps, vendor, monkeypatch):
    other = dict(vendor, id='v2', name='Backup', api_url='https://backup.invalid/v1',
                 keys=[dict(k, api_key='private-backup') for k in vendor['keys']])
    monkeypatch.setattr(chat, 'get_vendor', {'v': vendor, 'v2': other}.get)
    monkeypatch.setattr(chat, 'get_vendors', lambda: [vendor, other])
    return other


def with_backup(step):
    return dict(step, fallback=dict(vendor_id='v2', key_id=step['key_id'], model=step['model']))


def test_transient_failure_uses_fallback_and_records_attempts(tmp_path, steps, backup, monkeypatch):
    flow = [steps[0], with_backup(steps[1])]
    calls = []
    def stream_chat(prepared):
        calls.append(prepared[2]['model'])
        yield chat.sse('delta', text='draft')
        yield chat.sse('done')
    def stream_media(prepared):
        calls.append(prepared[4]['vendor_id'])
        if calls[-1] == 'v':
            yield chat.sse('error', message='Upstream HTTP 503')
            return
        assert prepared[0].startswith('https://backup.invalid/') and prepared[2]['prompt'] == 'draft'
        log = tasks.task_detail(task['id'])['runs'][0]['results'][1]['attempts']
        assert log[0]['error'] == 'upstream_http_503' and 'finished_at' not in log[1]
        yield chat.sse('media', assets=[{'kind': 'image', 'url': 'data:image/png;base64,' + base64.b64encode(image_bytes()).decode()}])
        yield chat.sse('done')
    monkeypatch.setattr(chat, 'stream_chat', stream_chat)
    monkeypatch.setattr(chat_media, 'stream_media', stream_media)
    task = tasks.save(body(tmp_path, type='workflow', steps=flow,
                           retry_policy={'max_attempts': 2}, budget_usd=0))
    tasks.execute(tasks.claim(task['id'], manual=True, confirmed=True, revision=task['updated_at']))
    run = tasks.task_detail(task['id'])['runs'][0]
    assert run['status'] == 'success'
    result = run['results'][1]
    assert result['target'] == flow[1]['fallback']
    assert [attempt.get('error') for attempt in result['attempts']] == ['upstream_http_503', None]
    assert all(a['duration_ms'] >= 0 and a['started_at'] <= a['finished_at'] for a in result['attempts'])
    assert result['cost_status'] == 'unknown'
    assert calls == ['m', 'v', 'v2'] and len(result['files']) == 1
    assert '_fallback_bindings' not in task and 'private-' not in json.dumps(run)


def test_non_retryable_failure_does_not_use_fallback(tmp_path, steps, backup, monkeypatch):
    flow = [steps[0], with_backup(steps[1])]
    monkeypatch.setattr(scheduled_outputs, 'text_result', lambda _: 'draft')
    monkeypatch.setattr(chat_media, 'stream_media', lambda prepared: iter([chat.sse('error', message='Invalid media response')]))
    task = tasks.save(body(tmp_path, type='workflow', steps=flow,
                           retry_policy={'max_attempts': 2}))
    tasks.execute(tasks.claim(task['id'], manual=True, confirmed=True, revision=task['updated_at']))
    result = tasks.task_detail(task['id'])['runs'][0]['results'][1]
    assert result['error'] == 'invalid_media_response'
    assert len(result['attempts']) == 1


@pytest.mark.parametrize('message,partial,expected', [
    *[(f'Upstream HTTP {code}', False, 2) for code in (408, 429, 500, 502, 503, 504)],
    ('Upstream connection failed', False, 2), ('Upstream response timed out', False, 2),
    ('Upstream HTTP 401', False, 1), ('Upstream HTTP 501', False, 1), ('private-error', False, 1),
    ('Upstream response timed out', True, 1), ('Stream ended before completion', True, 1),
])
def test_workflow_retry_boundaries(tmp_path, steps, backup, monkeypatch, message, partial, expected):
    calls = []
    def stream(prepared):
        calls.append(prepared[3])
        if partial:
            yield chat.sse('delta', text='partial')
        yield chat.sse('error', message=message)
    monkeypatch.setattr(chat, 'stream_chat', stream)
    draft = with_backup(steps[0])
    draft['fallback']['endpoint'] = 'openai_responses'
    task = tasks.save(body(tmp_path, type='workflow', steps=[draft, steps[1]], retry_policy={'max_attempts': 2}))
    tasks.execute(tasks.claim(task['id'], manual=True, confirmed=True, revision=task['updated_at']))
    run = tasks.task_detail(task['id'])['runs'][0]
    assert calls == ['openai_chat', 'openai_responses'][:expected]
    assert run['status'] == 'failed' and run['results'][1]['status'] == 'skipped'
    assert run['cost_summary']['unknown'] == expected and 'private-error' not in json.dumps(run)


@pytest.mark.parametrize('node', [1, 2])
@pytest.mark.parametrize('partial', [True, False])
def test_media_retry_stops_on_broken_response(tmp_path, steps, backup, monkeypatch, node, partial):
    import requests
    calls = []
    class BrokenResponse:
        status_code = 200
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def iter_content(self, size):
            yield b'partial'
            raise requests.ConnectionError('private-transport-message')
    def post(session, url, **kwargs):
        calls.append(url)
        if partial:
            return BrokenResponse()
        raise requests.Timeout('private-transport-message')
    monkeypatch.setattr(requests.Session, 'post', post)
    monkeypatch.setattr(scheduled_outputs, 'text_result', lambda _: 'draft')
    task = tasks.save(body(tmp_path, type='workflow', steps=[steps[0], with_backup(steps[node])],
                           retry_policy={'max_attempts': 2}))
    tasks.execute(tasks.claim(task['id'], manual=True, confirmed=True, revision=task['updated_at']))
    run = tasks.task_detail(task['id'])['runs'][0]
    assert run['status'] == 'failed' and 'private-transport-message' not in json.dumps(run)
    assert len(calls) == (1 if partial else 2)
    if not partial:
        assert calls[1].startswith('https://backup.invalid/') and run['error'] == 'generation_timeout'


def test_retry_budget_and_resume(tmp_path, steps, backup, monkeypatch):
    calls = []
    def stream(prepared):
        calls.append(prepared[0])
        yield chat.sse('error', message='Upstream HTTP 503')
    monkeypatch.setattr(chat, 'stream_chat', stream)
    cfg = body(tmp_path, type='workflow', steps=[with_backup(steps[0]), steps[1]], retry_policy={'max_attempts': 2})
    task = tasks.save(dict(cfg, budget_usd=1))
    ident, revision = task['id'], task['updated_at']
    tasks.execute(tasks.claim(ident, manual=True, confirmed=True, revision=revision))
    run = tasks.task_detail(ident)['runs'][0]
    assert run['status'] == 'paused' and run['error'] == 'budget_cost_unknown'
    assert run['results'][0]['status'] == 'failed'
    with pytest.raises(tasks.TaskError, match='cost_confirmation_required'):
        tasks.claim_resume(ident, revision=revision)
    tasks.execute(tasks.claim_resume(ident, confirmed=True, revision=revision))
    resumed = tasks.task_detail(ident)['runs'][0]
    assert resumed['cost_summary']['unknown'] == 1 and resumed['status'] == 'paused' and len(calls) == 1
    uncapped = tasks.save({'budget_usd': 0}, ident)
    with pytest.raises(tasks.TaskError, match='task_changed'):
        tasks.claim_resume(ident, confirmed=True, revision=revision)
    tasks.execute(tasks.claim_resume(ident, confirmed=True, revision=uncapped['updated_at']))
    log = tasks.task_detail(ident)['runs'][0]['results'][0]['attempts']
    assert [a['number'] for a in log] == [1, 2, 3] and [a['fallback'] for a in log] == [False, False, True]
    calls.clear()
    task = tasks.save(cfg)
    backup['headers'] = {'X-Test': 'changed'}
    tasks.execute(tasks.claim(task['id'], manual=True, confirmed=True, revision=task['updated_at']))
    run = tasks.task_detail(task['id'])['runs'][0]
    assert run['error'] == 'connection_changed' and len(calls) == 1
    changed = tasks.save(cfg, task['id'])
    with pytest.raises(tasks.TaskError, match='flow_changed'):
        tasks.claim_resume(task['id'], confirmed=True, revision=changed['updated_at'])


def test_fallback_preserves_known_charges_and_interruption(tmp_path, steps, backup, monkeypatch):
    draft = with_backup(steps[0])
    edit = dict(steps[0], type='transform', source=1, prompt='Edit {{content}}')
    task = tasks.save(body(tmp_path, type='workflow', steps=[draft, edit], retry_policy={'max_attempts': 2}))
    ident = task['id']
    calls = []
    def stream(prepared):
        calls.append(prepared[0])
        if len(calls) == 1:
            yield chat.sse('error', message='Upstream HTTP 429')
            return
        yield chat.sse('delta', text='draft')
        yield chat.sse('done', cost_status='reported', cost_usd=0.015)
    monkeypatch.setattr(chat, 'stream_chat', stream)
    tasks.execute(tasks.claim(ident, manual=True, confirmed=True, revision=task['updated_at']))
    run = tasks.task_detail(ident)['runs'][0]
    assert run['status'] == 'success' and run['cost_summary']['unknown'] == 1
    assert run['cost_summary']['total_usd'] == 0.03 and run['cost_summary']['reported'] == 2
    assert run['results'][0]['cost_status'] == 'unknown' and 'cost_usd' not in run['results'][0]
    assert run['results'][0]['attempts'][1]['cost_usd'] == 0.015
    # Simulate a process dying at the durable boundary before receiving a response.
    tasks.claim(ident, manual=True, confirmed=True, revision=task['updated_at'])
    with data.edit_kv_payload(tasks.STORE, {}) as rows:
        running = rows[ident]['runs'][0]
        running.pop('owner_pid')
        running['results'][0].update(status='running', request_started=True,
                                     attempts=[dict(number=1, started_at=running['started_at'])])
    tasks.recover()
    interrupted = tasks.task_detail(ident)['runs'][0]
    assert interrupted['status'] == 'interrupted' and len(calls) == 3
    assert interrupted['results'][0]['attempts'][0]['error'] == 'process_interrupted'
    assert interrupted['cost_summary']['unknown'] == 1


def test_retry_api_validation_and_opt_in(tmp_path, steps, backup, monkeypatch):
    client = app.test_client()
    draft = with_backup(steps[0])
    cfg = body(tmp_path, type='workflow', steps=[draft, steps[1]])
    assert client.post('/api/scheduled-tasks', json=dict(cfg, budget_usd=0.0000001)).json['error'] == 'invalid_budget'
    for policy in [None, {'max_attempts': True}, {'max_attempts': 3}, {'backoff': 2}]:
        response = client.post('/api/scheduled-tasks', json=dict(cfg, retry_policy=policy))
        assert response.status_code == 400 and response.json['error'] == 'invalid_retry_policy'
    for target in [dict(draft['fallback'], endpoint=[]), dict(draft['fallback'], vendor_id='v'),
                   dict(draft['fallback'], api_key='forbidden')]:
        response = client.post('/api/scheduled-tasks', json=dict(cfg, steps=[dict(draft, fallback=target), steps[1]]))
        assert response.status_code == 400 and response.json['error'] == 'invalid_fallback'
    task = client.post('/api/scheduled-tasks', json=cfg).json
    assert task['retry_policy'] == {'max_attempts': 1}
    monkeypatch.setattr(chat, 'stream_chat', lambda _: iter([chat.sse('error', message='Upstream HTTP 429')]))
    tasks.execute(tasks.claim(task['id'], manual=True, confirmed=True, revision=task['updated_at']))
    assert len(tasks.task_detail(task['id'])['runs'][0]['results'][0]['attempts']) == 1


def test_linked_text_outputs_and_resume(tmp_path, steps, monkeypatch):
    draft, image, speech = steps
    edit = dict(draft, type='transform', prompt='Rewrite: {{content}}', source=1)
    extract = dict(edit, type='image_prompt', prompt='Illustrate: {{content}}', source=2)
    flow = [draft, edit, dict(edit, source=2), extract, dict(image, source=4), dict(speech, source=3)]
    task = tasks.save(body(tmp_path, type='workflow', steps=flow))
    ident = task['id']
    calls = []
    original = chat.prepare
    def observe(req, **kw):
        calls.append((req['mode'], req['messages'][0]['content']))
        return original(req, **kw)
    monkeypatch.setattr(chat, 'prepare', observe)
    outputs = iter(['Draft $& {{content}}', 'Revision', 'Narration', 'Sunrise'])
    monkeypatch.setattr(scheduled_outputs, 'text_result', lambda _: next(outputs))
    monkeypatch.setattr(scheduled_outputs, 'speech_result', lambda _: b'audio')
    def generate(_):
        if len(calls) == 5:
            yield chat.sse('error', message='Upstream HTTP 503')
            return
        url = 'data:image/png;base64,' + base64.b64encode(image_bytes()).decode()
        yield chat.sse('media', assets=[{'kind':'image', 'url':url}])
        yield chat.sse('done')
    monkeypatch.setattr(chat_media, 'stream_media', generate)
    tasks.execute(tasks.claim(ident, manual=True, confirmed=True, revision=task['updated_at']))
    failed = tasks.task_detail(ident)['runs'][0]
    assert failed['status'] == 'failed' and len(failed['files']) == 4
    assert calls == [('text', draft['prompt']), ('text', 'Rewrite: Draft $& {{content}}'),
                     ('text', 'Rewrite: Revision'), ('text', 'Illustrate: Revision'), ('image', 'Sunrise')]
    path = Path(failed['files'][3]['path'])
    path.write_text('replaced')
    tasks.execute(tasks.claim_resume(ident, confirmed=True, revision=task['updated_at']))
    assert tasks.task_detail(ident)['runs'][0]['error'] == 'draft_unavailable' and len(calls) == 5
    path.write_text('Sunrise')
    tasks.execute(tasks.claim_resume(ident, confirmed=True, revision=task['updated_at']))
    completed = tasks.task_detail(ident)['runs'][0]
    assert completed['status'] == 'success' and len(completed['files']) == 6
    assert calls[5:] == [('image', 'Sunrise'), ('speak', 'Narration')]


def test_batch_branches_resume_and_isolation(tmp_path, steps, monkeypatch):
    draft = steps[0]
    first = dict(draft, prompt='Write {{item}}', items=['one', 'two'])
    check = dict(draft, type='transform', source=1, prompt='Check {{content}}')
    yes = dict(source=2, op='equals', value='OK')
    edit = dict(check, when=yes, extra_source=2, prompt='{{content}} + {{extra}}')
    other = dict(edit, when=dict(yes, op='not_equals'), prompt='Fix {{content}} / {{extra}}')
    flow = [first, check, edit, dict(check, source=3), other]
    task = tasks.save(body(tmp_path, type='workflow', steps=flow))
    ident, rev = task['id'], task['updated_at']
    calls = []
    prepare = chat.prepare

    def capture(req, **kwargs):
        calls.append(req['messages'][0]['content'])
        return prepare(req, **kwargs)

    outputs = iter(['A {{extra}}', 'OK', 'Accepted', 'Done', 'B', 'NO', None, 'Fixed'])

    def generated(_):
        text = next(outputs)
        if text is None:
            raise tasks.TaskError('generation_timeout')
        return text

    monkeypatch.setattr(chat, 'prepare', capture)
    monkeypatch.setattr(scheduled_outputs, 'text_result', generated)
    tasks.execute(tasks.claim(ident, manual=True, confirmed=True, revision=rev))
    failed = tasks.task_detail(ident)['runs'][0]
    assert failed['error'] == 'generation_timeout'
    assert calls == ['Write one', 'Check A {{extra}}', 'A {{extra}} + OK', 'Check Accepted',
                     'Write two', 'Check B', 'Fix B / NO']
    assert [(r['batch_index'],r['step_index'],r['resolution']) for r in failed['results'] if not r['request_started']] == [
        (1,5,'condition_false'), (2,3,'condition_false'), (2,4,'source_skipped')]
    assert all(r['duration_ms'] >= 0 for r in failed['results'])
    summary = tasks.tasks(summary=True)[0]['runs'][0]
    assert summary['completed'] == 9 and summary['total'] == 10
    path = Path(failed['results'][6]['files'][0]['path'])
    path.write_text('OK')
    tasks.execute(tasks.claim_resume(ident, confirmed=True, revision=rev))
    assert tasks.task_detail(ident)['runs'][0]['error'] == 'draft_unavailable' and len(calls) == 7
    path.write_text('NO')
    tasks.execute(tasks.claim_resume(ident, confirmed=True, revision=rev))
    done = tasks.task_detail(ident)['runs'][0]
    assert done['status'] == 'success' and len(done['files']) == 7
    assert calls[7:] == ['Fix B / NO']


def test_batch_validation_and_debug(steps, tmp_path, monkeypatch):
    draft, image, _ = steps
    first = dict(draft, prompt='Topic: {{item}}', items=['a','b'])
    when = dict(source=1,op='contains',value='ready')
    edit = dict(draft, type='transform', source=1, extra_source=1, when=when, prompt='{{content}} / {{extra}}')
    for items in ([], [' '], 'a', ['a\nb'], ['x'] * 101, [1]):
        with pytest.raises(tasks.TaskError, match='invalid_batch'):
            tasks.save(body(tmp_path,type='workflow',steps=[dict(first,items=items),edit]))
    for bad, reason in [(dict(edit, extra_source=True),'invalid_source'), (dict(edit,extra_source=2),'invalid_source'),
                        (dict(edit,when=dict(when,source=2)),'invalid_source'),
                        (dict(edit,when=dict(when,op='other')),'invalid_condition'),
                        (dict(edit,prompt='{{content}}'),'invalid_extra')]:
        with pytest.raises(tasks.TaskError,match=reason):
            tasks.save(body(tmp_path,type='workflow',steps=[first,image,bad]))
    monkeypatch.setattr(chat,'prepare',lambda *a,**kw: pytest.fail('unexpected model request'))
    assert tasks.debug_step(dict(action='preview',step=first)) == {'preview':'Topic: a'}
    samples = dict(action='preview',step=edit,sample='{{extra}}',extra_sample='{{content}}',condition_sample='ready!')
    assert tasks.debug_step(samples) == {'preview':'{{extra}} / {{content}}'}
    edit['when']['op'] = 'not_contains'
    assert tasks.debug_step(dict(samples,action='run',cost_confirmed=True,output_dir=str(tmp_path)))['skipped'] == 'condition_false'
    assert not list(tmp_path.iterdir())


def test_debug_samples_and_confirmation(steps, tmp_path, monkeypatch):
    client = app.test_client()
    url = '/api/scheduled-tasks/debug-step'
    step = dict(steps[0], type='transform', prompt='Edit: {{content}}')
    payload = dict(action='preview', step=step, sample='Test $& {{content}}')
    before = data.load_kv_payload(tasks.STORE, {})
    with monkeypatch.context() as patch:
        patch.setattr(chat, 'prepare', lambda *a, **kw: pytest.fail('preview must not prepare a request'))
        response = client.post(url, json=payload)
        assert response.json == {'preview':'Edit: Test $& {{content}}'}
        assert 'no-store' in response.headers['Cache-Control']
        report = client.post(url, json=dict(action='preview',step={'type':'inventory_report'}))
        assert 'AI Switch' in report.json['preview']
        assert client.post(url, json=dict(payload, sample=' ')).json['error'] == 'invalid_prompt'
        assert client.post(url, json=dict(payload, step=steps[2], sample='a'*4097)).json['error'] == 'speech_too_long'
        payload.update(action='run', output_dir=str(tmp_path))
        assert client.post(url, json=payload).json['error'] == 'cost_confirmation_required'
        assert not list(tmp_path.iterdir())
    calls = []
    monkeypatch.setattr(scheduled_outputs, 'text_result', lambda p: calls.append(p) or 'Edited')
    response = client.post(url, json=dict(payload, cost_confirmed=True))
    assert len(calls) == 1 and len(response.json['files']) == 1
    path = Path(response.json['files'][0]['path'])
    assert path.parent == tmp_path and path.read_text() == 'Edited'
    assert data.load_kv_payload(tasks.STORE, {}) == before


@pytest.fixture
def workflow_page(steps):
    playwright = pytest.importorskip('playwright.sync_api')
    from test_browser_checkin import _chrome
    server = make_server('127.0.0.1', 0, app, threaded=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    origin = f'http://127.0.0.1:{server.server_port}/'
    try:
        with playwright.sync_playwright() as p:
            browser = _chrome(p)
            page = browser.new_page(locale='zh-CN', viewport={'width':1440, 'height':1000})
            page.set_default_timeout(10000)
            page.route('**/*', lambda r: r.continue_() if r.request.url.startswith(origin) else r.abort())
            page.add_init_script("localStorage.setItem('aiswitch_onboarding_skip','1')")
            errors = []
            page.on('pageerror', lambda e: errors.append(str(e)))
            page.goto(origin+'#workflows')
            page.locator('#flowMode').wait_for()
            yield page, origin, errors
            browser.close()
    finally:
        server.shutdown(); server.server_close()


def test_workflow_templates(workflow_page, tmp_path, steps):
    page, origin, errors = workflow_page
    library = page.locator('#scheduledLibrary')
    graph = page.locator('#flowGraph')
    assert library.locator('[data-preset]').count() == 7
    posts = []
    page.on('request', lambda req: posts.append(req.url) if req.method != 'GET' and '/scheduled-tasks' in req.url else None)
    for preset in ('Ops', 'Costs', 'Social', 'Voice', 'Product', 'Languages', 'Article'):
        if preset != 'Ops':
            page.once('dialog', lambda d: d.accept())
        library.locator(f'[data-preset={preset}]').click()
        assert graph.locator('path').count() == graph.locator('button').count() - 1
        assert not page.locator('#scheduledEnabled').is_checked()
        assert not page.locator('#scheduledOutput').input_value()
        with page.expect_download() as download:
            page.locator('#scheduledFlow').get_by_role('button',name='导出 JSON').click()
        doc = json.loads(download.value.path().read_text())
        assert len(doc['steps']) == graph.locator('button').count()
        if preset == 'Ops':
            graph.locator('[data-node="1"]').drag_to(graph.locator('[data-node="3"]'))
            assert page.evaluate("stEl('Flow').readSteps()") == reports('gateway','pricing','health')
    graph.locator('[data-node="3"]').click()
    assert page.locator('[data-step="3"] select').first.evaluate('el => el === document.activeElement')
    graph.locator('[data-node="3"]').drag_to(graph.locator('[data-node="2"]'))
    assert not page.locator('[data-step="2"] [data-flow-source]').evaluate('el => el.checkValidity()')
    assert page.locator('[data-step="4"] [data-flow-source]').input_value() == '2'
    assert graph.locator('[aria-invalid=true]').count() == 1
    page.locator('#scheduledName').fill('Keep edits')
    file_input = library.locator('input[type=file]')
    def upload(raw):
        file_input.set_input_files({'name':'example.json','mimeType':'application/json','buffer':raw})
    for invalid in [b'{', b'x' * (256*1024+1), *[json.dumps(obj).encode() for obj in (
            dict(doc, version=2), dict(doc, enabled=True), dict(doc, output_dir=str(tmp_path)),
            dict(doc, steps=steps), dict(doc, steps=reports('model','model')),
            dict(doc, steps=[doc['steps'][0],dict(doc['steps'][1],source=2)]),
            dict(doc, steps=[doc['steps'][0],dict(doc['steps'][1],prompt='missing')]))]]:
        upload(invalid)
        library.locator('[role=alert]').filter(has_text='模板').wait_for()
        assert page.locator('#scheduledName').input_value() == 'Keep edits'
    page.once('dialog', lambda d: d.dismiss())
    with page.expect_event('dialog'):
        upload(json.dumps(doc).encode())
    assert page.locator('#scheduledName').input_value() == 'Keep edits'
    page.once('dialog', lambda d: d.accept())
    upload(json.dumps(doc).encode())
    page.wait_for_function("name => stEl('Name').value === name",arg=doc['name'])
    assert page.locator('[data-step="4"] [data-flow-source]').input_value() == '3'
    assert not page.locator('[data-step="1"] select').first.input_value()
    assert not posts and not errors


def test_batch_template_browser(workflow_page, tmp_path, monkeypatch):
    page, origin, errors = workflow_page
    page.locator('[data-preset=Languages]').click()
    flow = page.locator('#scheduledFlow')
    first = flow.locator('[data-step="1"]')
    third = flow.locator('[data-step="3"]')
    first.locator('[data-control=batchMode]').check()
    first.locator('[data-control=items]').fill('Private A\n\nPrivate B')
    third.locator('[data-control=extraMode]').check()
    third.locator('[data-control=conditionMode]').check()
    third.locator('[data-control=conditionSource]').select_option('2')
    third.locator('input:not([type=checkbox])').fill('OK')
    assert '2 × 3 = 6' in page.evaluate("flowSummary(stEl('Flow').readSteps())")
    with page.expect_download() as download:
        flow.get_by_role('button',name='导出 JSON').click()
    path = download.value.path()
    doc = json.loads(path.read_text())
    assert doc['version'] == 2 and doc['steps'][0]['batch'] is True and 'Private' not in str(doc)
    assert doc['steps'][2]['extra_source'] == doc['steps'][2]['when']['source'] == 2
    page.once('dialog', lambda d: d.accept())
    page.locator('#scheduledLibrary input[type=file]').set_input_files(path)
    page.wait_for_function("stEl('Flow').readSteps()[0].items.length === 0")
    assert not first.locator('[data-control=items]').evaluate('el => el.checkValidity()')
    first.locator('[data-control=items]').fill('A\nB')
    graph = page.locator('#flowGraph')
    graph.locator('[data-node="2"]').drag_to(graph.locator('[data-node="3"]'))
    second = flow.locator('[data-step="2"]')
    for field in ('conditionSource','extraSource'):
        control = second.locator(f'[data-control={field}]')
        assert not control.evaluate('el => el.checkValidity()')
        control.select_option('1')
    for n in range(1,4):
        flow.locator(f'[data-step="{n}"] select').nth(0 if n == 1 else 1).select_option(label='Vendor / Key 2')
    page.locator('#scheduledOutput').fill(str(tmp_path))
    page.locator('#scheduledEnabled').check()
    dialogs = []
    page.once('dialog', lambda d: (dialogs.append(d.message), d.dismiss()))
    page.locator('#scheduledSave').click()
    assert '2 × 3 = 6' in dialogs[0] and not tasks.tasks()
    page.locator('#scheduledEnabled').uncheck()
    with page.expect_response(origin+'api/scheduled-tasks') as response:
        page.locator('#scheduledSave').click()
    saved = response.value.json()
    assert response.value.status == 201 and saved['steps'][0]['items'] == ['A','B']
    page.wait_for_function('!scheduledLoading')
    outputs = iter(['OK','combined','translation A','NO','translation B'])
    monkeypatch.setattr(scheduled_outputs, 'text_result', lambda _: next(outputs))
    tasks.execute(tasks.claim(saved['id'], manual=True, confirmed=True, revision=saved['updated_at']))
    page.evaluate('loadScheduledTasks(true)')
    card = page.locator(f'[data-task-id="{saved["id"]}"]')
    card.locator('summary').click()
    skipped = card.locator('.scheduled-run p').filter(has_text='行 2 · #2 · 条件不满足')
    skipped.wait_for()
    assert ' ms' in skipped.inner_text()
    assert '行 2 · #3' in card.locator('.scheduled-run').inner_text()
    assert not errors


def test_workflow_fallback_browser(backup, workflow_page, tmp_path, monkeypatch):
    page, origin, errors = workflow_page
    page.locator('#flowMode').select_option('generate')
    policy = page.locator('#scheduledRetryAttempts')
    assert policy.is_visible() and policy.input_value() == '1'
    policy.select_option('2')
    first = page.locator('#scheduledFlow [data-step="1"]')
    first.locator('textarea').fill('Draft')
    first.locator('select').first.select_option(label='Vendor / Key 2')
    first.locator('[data-control=fallbackMode]').check()
    controls = first.locator('[data-control=fallback] select')
    controls.first.select_option(label='Backup / Key 2')
    controls.last.select_option('openai_responses')
    page.locator('#scheduledFlow [data-step="2"] select').nth(1).select_option(label='Vendor / Key 1')
    page.locator('#scheduledName').fill('Fallback demo')
    page.locator('#scheduledOutput').fill(str(tmp_path))
    page.locator('#scheduledEnabled').check()
    dialogs = []
    page.once('dialog', lambda d: (dialogs.append(d.message), d.dismiss()))
    page.locator('#scheduledSave').click()
    assert 'Backup / Key 2' in dialogs[0] and 'openai_responses' in dialogs[0] and not tasks.tasks()
    page.locator('#scheduledEnabled').uncheck()
    with page.expect_response(origin+'api/scheduled-tasks') as response:
        page.locator('#scheduledSave').click()
    task = response.value.json()
    assert task['retry_policy'] == {'max_attempts': 2} and task['steps'][0]['fallback']['vendor_id'] == 'v2'
    page.wait_for_function('!scheduledLoading')
    monkeypatch.setattr(chat, 'stream_chat', lambda _: iter([chat.sse('error', message='Upstream HTTP 503')]))
    tasks.execute(tasks.claim(task['id'], manual=True, confirmed=True, revision=task['updated_at']))
    page.evaluate('loadScheduledTasks(true)')
    card = page.locator(f'[data-task-id="{task["id"]}"]')
    card.locator('summary').click()
    assert '503' in card.locator('[data-attempt="1"]').inner_text()
    assert 'Backup / Key 2' in card.locator('[data-attempt="2"]').inner_text()
    with page.expect_download() as download:
        card.locator('[data-action=flowExport]').click()
    path = download.value.path()
    doc = json.loads(path.read_text())
    assert doc['version'] == 2 and doc['retry_policy'] == task['retry_policy']
    assert doc['steps'][0] == {'type':'text', 'prompt':'Draft', 'fallback':True}
    assert 'vendor_id' not in str(doc) and 'key_id' not in str(doc)
    page.locator('#scheduledLibrary input[type=file]').set_input_files(path)
    controls.first.wait_for()
    assert policy.input_value() == '2' and not controls.first.input_value()
    assert not page.locator('#scheduledEnabled').is_checked() and not errors


def test_workflow_copy_and_export(workflow_page, tmp_path, steps):
    page, origin, errors = workflow_page
    original = tasks.save(body(tmp_path, type='workflow', steps=steps, notify=True, schedule='daily', daily_time='12:30'))
    page.evaluate('loadScheduledTasks()')
    card = page.locator(f'[data-task-id="{original["id"]}"]')
    card.locator('[data-action=flowCopy]').click()
    assert not page.evaluate('scheduledEditing')
    assert not page.locator('#scheduledEnabled').is_checked() and not page.locator('#scheduledNotify').is_checked()
    assert page.locator('#scheduledDailyTime').input_value() == '12:30'
    assert page.locator('#scheduledOutput').input_value() == str(tmp_path)
    with page.expect_download() as download:
        card.locator('[data-action=flowExport]').click()
    doc = json.loads(download.value.path().read_text())
    assert doc == dict(format='ai-switch.workflow',version=1,name=original['name'],steps=[
        dict(type='text',prompt=steps[0]['prompt']),dict(type='image',source=1),dict(type='speak',source=1)])
    page.locator('#scheduledFlow [data-step="1"] textarea').fill('Budgeted draft')
    page.locator('#scheduledBudgetUsd').fill('0.25')
    with page.expect_download() as budget_download:
        page.locator('#scheduledFlow').get_by_role('button',name='导出 JSON').click()
    budget_doc = json.loads(budget_download.value.path().read_text())
    assert budget_doc['budget_usd'] == 0.25
    card.locator('[data-action=edit]').click()
    page.locator('#scheduledFlow textarea').fill('Edited prompt')
    page.get_by_role('button',name='另存为新工作流').click()
    assert page.locator('#scheduledFlow textarea').input_value() == 'Edited prompt'
    with page.expect_response(lambda r: r.request.method == 'POST' and r.url == origin+'api/scheduled-tasks') as saved:
        page.locator('#scheduledSave').click()
    copy = saved.value.json()
    assert saved.value.status == 201 and copy['id'] != original['id'] and not copy['enabled']
    assert copy['steps'][0]['prompt'] == 'Edited prompt' and not copy['runs']
    assert tasks.task_detail(original['id'])['steps'] == steps
    assert not errors


def test_workflow_browser(workflow_page, tmp_path, monkeypatch):
    page, origin, errors = workflow_page
    page.locator('#scheduledFlow [data-step="2"] button').first.click()
    def save(name):
        page.locator('#scheduledName').fill(name)
        page.locator('#scheduledOutput').fill(str(tmp_path))
        with page.expect_response(lambda r: r.request.method == 'POST' and r.url.endswith('/scheduled-tasks')) as res:
            page.locator('#scheduledSave').click()
        assert res.value.status == 201, res.value.text()
        page.wait_for_function('!scheduledLoading && !scheduledEditing')
        return res.value.json()
    task = save('Daily reports')
    assert task['steps'] == reports('gateway', 'inventory')
    page.once('dialog', lambda d: d.accept())
    page.locator('#scheduledList [data-action=run]').click()
    page.wait_for_function("scheduledTasks[0]?.runs[0]?.status === 'success'")
    assert len(tasks.task_detail(task['id'])['runs'][0]['files']) == 2
    page.locator('#flowMode').select_option('generate')
    page.locator('#scheduledFlow textarea').fill('Write a short story')
    page.locator('[data-step="1"] select').first.select_option(label='Vendor / Key 2')
    page.locator('[data-step="2"] select').nth(1).select_option(label='Vendor / Key 1')
    generated = save('Illustrated draft')
    assert generated['steps'][0]['prompt'] == 'Write a short story' and not generated['enabled']
    assert generated['steps'][1]['model'] == 'gpt-image-1'
    page.locator('.nav-item[data-view=scheduled]').click()
    assert page.locator('#scheduledList article').count() == 0
    assert page.locator('#scheduledType option').count() == 10
    page.locator('.nav-item[data-view=workflows]').click()
    page.locator(f'[data-task-id="{generated["id"]}"] [data-action=edit]').click()
    assert page.locator('#scheduledFlow textarea').input_value() == 'Write a short story'
    flow = page.locator('#scheduledFlow')
    second = flow.locator('[data-step="2"]')
    second.get_by_role('button', name='+ 提取配图提示词').click()
    assert second.locator('select').first.input_value() == 'image_prompt'
    assert flow.locator('[data-step="3"] [data-flow-source]').input_value() == '2'
    second.locator('summary').click()
    debug = second.locator('details')
    debug.locator('textarea').fill('Sample only')
    debug.locator('button').first.click()
    debug.locator('[role=status]').filter(has_text='Sample only').wait_for()
    assert 'Sample only' in debug.locator('[role=status]').inner_text()
    calls = []
    monkeypatch.setattr(scheduled_outputs, 'text_result', lambda p: calls.append(p) or 'Single step')
    page.once('dialog', lambda d: d.dismiss())
    debug.locator('button').last.click()
    assert not calls
    page.once('dialog', lambda d: d.accept())
    with page.expect_response(origin+'api/scheduled-tasks/debug-step') as response:
        debug.locator('button').last.click()
    assert len(calls) == 1 and Path(response.value.json()['files'][0]['path']).read_text() == 'Single step'
    assert not tasks.task_detail(generated['id'])['runs']
    flow.get_by_role('button', name='+ 添加步骤').click()
    flow.locator('[data-step="4"] select').first.select_option('transform')
    flow.locator('[data-step="4"] [data-flow-source]').select_option('1')
    flow.locator('[data-step="4"] button').first.click()
    flow.locator('[data-step="3"] button').first.click()
    assert flow.locator('[data-step="4"] [data-flow-source]').input_value() == '3'
    flow.locator('[data-step="3"]').get_by_role('button',name='删除').click()
    link = flow.locator('[data-step="3"] [data-flow-source]')
    assert not link.evaluate('el => el.checkValidity()')
    link.select_option('2')
    with page.expect_response(origin+'api/scheduled-tasks/'+generated['id']) as updated:
        page.locator('#scheduledSave').click()
    assert updated.value.status == 200 and updated.value.json()['steps'][2]['source'] == 2
    assert 'Sample only' not in str(updated.value.json())
    assert not errors
