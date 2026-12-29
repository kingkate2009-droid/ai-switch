"""Resume the same image batch without repeating successful prompts."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from app import app
from core import chat, chat_media, data, scheduled_tasks as tasks
from test_scheduled_tasks import body, vendor  # noqa: F401
from test_scheduled_prompt_lines import image_stream


def failed_batch(tmp_path, monkeypatch, *, submitted=True):
    calls = []
    def stream(prepared):
        if prepared[2]['prompt'] == 'B':
            calls.append('B')
            yield chat.sse('error', message='uncertain upstream error')
        else:
            yield from image_stream(prepared[2]['prompt'], calls)
    monkeypatch.setattr(chat_media, 'stream_media', stream)
    task = tasks.save(body(tmp_path, prompt='A\nB\nC', schedule='interval'))
    if not submitted:
        prepare = chat.prepare
        def fail_before_send(body, **kwargs):
            if body['messages'][0]['content'] == 'B':
                raise ValueError('local validation failure')
            return prepare(body, **kwargs)
        monkeypatch.setattr(chat, 'prepare', fail_before_send)
    tasks.execute(tasks.claim(task['id'], manual=True, confirmed=True))
    return task, calls


@pytest.mark.parametrize('action,expected', [('retry', ['B', 'C']), ('skip', ['C'])])
def test_resume_same_run_preserves_success_and_schedule(vendor, tmp_path, monkeypatch, action, expected):
    task, calls = failed_batch(tmp_path, monkeypatch)
    current = tasks.tasks()[0]
    run = current['runs'][0]
    first_file = Path(run['files'][0]['path'])
    first_bytes = first_file.read_bytes()
    assert current['can_resume'] and not current['enabled']
    with pytest.raises(tasks.TaskError, match='resume_required'):
        tasks.claim(task['id'], manual=True, confirmed=True)
    resumed_calls = []
    monkeypatch.setattr(chat_media, 'stream_media', lambda prepared: image_stream(prepared[2]['prompt'], resumed_calls))
    claimed = tasks.claim_resume(task['id'], confirmed=True, uncertain_action=action)
    assert claimed[1]['id'] == run['id']
    tasks.execute(claimed)
    result = tasks.tasks()[0]
    assert resumed_calls == expected
    assert len(result['runs']) == 1 and result['runs'][0]['id'] == run['id']
    assert result['runs'][0]['status'] == 'success' and not result['can_resume']
    assert result['next_run_at'] == current['next_run_at'] and not result['enabled']
    assert first_file.read_bytes() == first_bytes
    assert result['runs'][0]['results'][0] == run['results'][0]
    assert 'resume_config' not in result['runs'][0]


def test_pre_submission_failure_resumes_without_uncertainty(vendor, tmp_path, monkeypatch):
    task, calls = failed_batch(tmp_path, monkeypatch, submitted=False)
    assert calls == ['A']
    run = tasks.tasks()[0]['runs'][0]
    assert run['results'][1]['request_started'] is False
    claimed = tasks.claim_resume(task['id'], confirmed=True)
    assert claimed[1]['results'][0]['status'] == 'success'
    assert [r['status'] for r in claimed[1]['results'][1:]] == ['pending', 'pending']


def test_resume_defaults_to_retry_for_uncertain_submitted_item(vendor, tmp_path, monkeypatch):
    task, _ = failed_batch(tmp_path, monkeypatch)
    calls = []
    monkeypatch.setattr(chat_media, 'stream_media', lambda prepared: image_stream(prepared[2]['prompt'], calls))
    claimed = tasks.claim_resume(task['id'], confirmed=True)
    assert claimed[1]['results'][1]['resolution'] == 'user_verified_retry'
    tasks.execute(claimed)
    assert calls == ['B', 'C']
    assert tasks.tasks()[0]['runs'][0]['status'] == 'success'


def test_resume_atomic_and_fee_gated(vendor, tmp_path, monkeypatch):
    task, _ = failed_batch(tmp_path, monkeypatch)
    with pytest.raises(tasks.TaskError, match='cost_confirmation_required'):
        tasks.claim_resume(task['id'])
    def attempt(_):
        try:
            return tasks.claim_resume(task['id'], confirmed=True, uncertain_action='retry')
        except tasks.TaskError as exc:
            assert str(exc) == 'task_running'
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(attempt, range(4)))
    assert sum(r is not None for r in results) == 1


def test_changed_config_blocks_resume_and_enabling(vendor, tmp_path, monkeypatch):
    task, _ = failed_batch(tmp_path, monkeypatch)
    with pytest.raises(tasks.TaskError, match='resume_required'):
        tasks.save({'enabled': True, 'cost_confirmed': True}, task['id'])
    tasks.save({'prompt': 'A\nNEW\nC'}, task['id'])
    with pytest.raises(tasks.TaskError, match='resume_task_changed'):
        tasks.claim_resume(task['id'], confirmed=True, uncertain_action='retry')


def test_interrupted_run_is_not_auto_replayed_but_resume_retries(vendor, tmp_path, monkeypatch):
    task, _ = failed_batch(tmp_path, monkeypatch)
    claimed = tasks.claim_resume(task['id'], confirmed=True, uncertain_action='retry')
    run = claimed[1]
    run['results'][1].update(status='running', request_started=True)
    tasks._checkpoint(task['id'], run)
    monkeypatch.setattr(tasks, '_owner_alive', lambda pid: False)
    tasks.recover()
    tasks.tick()
    assert tasks.tasks()[0]['runs'][0]['id'] == run['id']
    assert 'running_id' not in tasks.tasks()[0]
    claimed = tasks.claim_resume(task['id'], confirmed=True)
    assert claimed[1]['results'][1]['resolution'] == 'user_verified_retry'
    assert claimed[1]['id'] == run['id']


def test_resume_api_validation_and_same_run(vendor, tmp_path, monkeypatch):
    task, _ = failed_batch(tmp_path, monkeypatch)
    client = app.test_client()
    url = '/api/scheduled-tasks/' + task['id'] + '/resume'
    assert client.post(url, json={}).json['error'] == 'cost_confirmation_required'
    assert client.post(url, json={'cost_confirmed': True, 'uncertain_action': 'bad'}).json['error'] == 'invalid_resume_action'
    class NoThread:
        def __init__(self, **kwargs): pass
        def start(self): pass
    monkeypatch.setattr(tasks.threading, 'Thread', NoThread)
    response = client.post(url, json={'cost_confirmed': True})
    assert response.status_code == 202
    assert response.json['id'] == tasks.tasks()[0]['running_id']
    assert 'resume_config' not in response.json and 'owner_pid' not in response.json


def test_resume_api_auth_origin_and_readonly(vendor, tmp_path, monkeypatch):
    task, _ = failed_batch(tmp_path, monkeypatch)
    client = app.test_client()
    payload = {'cost_confirmed': True, 'uncertain_action': 'retry'}
    before = data.load_kv_payload(tasks.STORE, {})
    monkeypatch.setenv('AI_SWITCH_ACCESS_TOKEN', 'resume-test-token')
    for action in ('resume', 'restart'):
        url = '/api/scheduled-tasks/' + task['id'] + '/' + action
        token_header = {'X-AI-Switch-Token': 'resume-test-token'}
        assert client.post(url, json=payload, headers={'Origin': 'https://evil.invalid', **token_header}).status_code == 403
        assert client.post(url, json=payload).status_code == 401
    monkeypatch.setattr(data, 'is_read_only', lambda: True)
    for action in ('resume', 'restart'):
        url = '/api/scheduled-tasks/' + task['id'] + '/' + action
        token_header = {'X-AI-Switch-Token': 'resume-test-token'}
        assert client.post(url, json=payload, headers=token_header).status_code == 403
    assert data.load_kv_payload(tasks.STORE, {}) == before


def test_legacy_uncertain_failure_resumes_with_explicit_action(vendor, tmp_path, monkeypatch):
    task, _ = failed_batch(tmp_path, monkeypatch)
    with data.edit_kv_payload(tasks.STORE, {}) as rows:
        run = rows[task['id']]['runs'][0]
        run.pop('resume_config')
        for result in run['results']:
            result.pop('request_started', None)
    claimed = tasks.claim_resume(task['id'], confirmed=True)
    assert claimed[1]['results'][1]['resolution'] == 'user_verified_retry'
    assert [r['status'] for r in claimed[1]['results']] == ['success', 'pending', 'pending']


def test_restart_creates_new_run_from_first_prompt_and_preserves_images(vendor, tmp_path, monkeypatch):
    task, calls = failed_batch(tmp_path, monkeypatch)
    previous = tasks.tasks()[0]['runs'][0]
    previous_id = previous['id']
    old_file = Path(previous['files'][0]['path'])
    old_bytes = old_file.read_bytes()
    restart_calls = []
    monkeypatch.setattr(chat_media, 'stream_media', lambda prepared: image_stream(prepared[2]['prompt'], restart_calls))
    claimed = tasks.claim(task['id'], manual=True, confirmed=True, restart=True)
    assert claimed[1]['id'] != previous_id
    assert claimed[1]['source'] == 'manual_restart'
    tasks.execute(claimed)
    result = tasks.tasks()[0]
    assert restart_calls == ['A', 'B', 'C']
    assert result['runs'][0]['id'] != previous_id and result['runs'][0]['status'] == 'success'
    assert len(result['runs']) == 1 and old_file.exists() and old_file.read_bytes() == old_bytes


def test_restart_api_requires_confirmation_and_returns_accepted(vendor, tmp_path, monkeypatch):
    task, _ = failed_batch(tmp_path, monkeypatch)
    client = app.test_client()
    url = '/api/scheduled-tasks/' + task['id'] + '/restart'
    assert client.post(url, json={}).json['error'] == 'cost_confirmation_required'
    old_id = tasks.tasks()[0]['runs'][0]['id']
    old_file = Path(tasks.tasks()[0]['runs'][0]['files'][0]['path'])
    class NoThread:
        def __init__(self, **kwargs): self.kwargs = kwargs
        def start(self): pass
    monkeypatch.setattr(tasks.threading, 'Thread', NoThread)
    response = client.post(url, json={'cost_confirmed': True})
    assert response.status_code == 202 and response.json['source'] == 'manual_restart'
    current = tasks.tasks()[0]
    assert current['runs'][0]['id'] != old_id and current['running_id'] == current['runs'][0]['id']
    assert old_file.exists()
    assert client.post(url, json={'cost_confirmed': True}).status_code == 409


def test_partial_image_save_retry_never_overwrites_existing_file(vendor, tmp_path, monkeypatch):
    task = tasks.save(body(tmp_path, prompt='A\nB'))
    calls = []
    def two_assets(prepared):
        calls.append(prepared[2]['prompt'])
        frame = list(image_stream('ignored', []))[0]
        import json
        assets = json.loads(frame.split('data: ', 1)[1])['assets']
        yield chat.sse('media', assets=assets * 2)
        yield chat.sse('done')
    monkeypatch.setattr(chat_media, 'stream_media', two_assets)
    save_image = tasks._save_image
    count = [0]
    def fail_second(*args):
        count[0] += 1
        if count[0] == 2:
            raise OSError('simulated disk failure')
        return save_image(*args)
    monkeypatch.setattr(tasks, '_save_image', fail_second)
    tasks.execute(tasks.claim(task['id'], manual=True, confirmed=True))
    old_file = Path(tasks.tasks()[0]['runs'][0]['files'][0]['path'])
    contents = old_file.read_bytes()
    monkeypatch.setattr(tasks, '_save_image', save_image)
    tasks.execute(tasks.claim_resume(task['id'], confirmed=True, uncertain_action='retry'))
    run = tasks.tasks()[0]['runs'][0]
    assert calls == ['A', 'A', 'B'] and run['status'] == 'success'
    assert len(run['files']) == len({f['path'] for f in run['files']}) == 5
    assert old_file.read_bytes() == contents
