"""Line-based scheduled image batches; no real provider or live persistence."""
import base64
import copy

import pytest

from core import chat, chat_media, data, scheduled_tasks as tasks
from app import app
from test_scheduled_tasks import body, image_bytes, vendor  # noqa: F401


@pytest.mark.parametrize('raw,expected', [
    ('A picture', ['A picture']),
    ('  A picture \n\n B picture \n ', ['A picture', 'B picture']),
    ('A\r\nB\rC', ['A', 'B', 'C']),
    ('同一提示词\n同一提示词', ['同一提示词', '同一提示词']),
])
def test_lines_preserve_input_order_and_duplicates(raw, expected):
    assert tasks.prompt_lines(raw) == expected


@pytest.mark.parametrize('raw,error', [
    ('\n \t\n', 'invalid_prompt'),
    ('bad\x00prompt', 'invalid_prompt'),
])
def test_invalid_lines_rejected(vendor, tmp_path, raw, error):
    with pytest.raises(tasks.TaskError, match=error):
        tasks.save(body(tmp_path, prompt=raw))
    assert tasks.tasks() == []


def image_stream(prompt, calls):
    calls.append(prompt)
    yield chat.sse('media', assets=[{'kind': 'image', 'url': 'data:image/png;base64,' + base64.b64encode(image_bytes()).decode()}])
    yield chat.sse('done')


def test_every_line_is_separate_and_results_checkpointed(vendor, tmp_path, monkeypatch):
    calls = []
    def stream(prepared):
        prompt = prepared[2]['prompt']
        persisted = tasks.tasks()[0]['runs'][0]
        assert persisted['results'][len(calls)]['status'] == 'running'
        assert all(r['status'] == 'success' for r in persisted['results'][:len(calls)])
        yield from image_stream(prompt, calls)
    monkeypatch.setattr(chat_media, 'stream_media', stream)
    task = tasks.save(body(tmp_path, prompt=' A \r\n\r\n B \nA'))
    assert task['prompt'] == 'A\nB\nA'
    tasks.execute(tasks.claim(task['id'], manual=True, confirmed=True))
    run = tasks.tasks()[0]['runs'][0]
    assert calls == ['A', 'B', 'A']
    assert run['status'] == 'success'
    assert [r['prompt'] for r in run['results']] == calls
    assert [r['status'] for r in run['results']] == ['success'] * 3
    assert len(run['files']) == len(list(tmp_path.glob('*.png'))) == 3
    assert len({f['path'] for f in run['files']}) == 3


def test_failure_stops_later_lines_and_retains_success(vendor, tmp_path, monkeypatch):
    calls = []
    def stream(prepared):
        if prepared[2]['prompt'] == 'B':
            calls.append('B')
            yield chat.sse('error', message='private-upstream-error')
        else:
            yield from image_stream(prepared[2]['prompt'], calls)
    monkeypatch.setattr(chat_media, 'stream_media', stream)
    task = tasks.save(body(tmp_path, schedule='interval', enabled=True, cost_confirmed=True, prompt='A\nB\nC'))
    tasks.execute(tasks.claim(task['id'], manual=True, confirmed=True))
    current = tasks.tasks()[0]
    assert calls == ['A', 'B'] and current['enabled'] is False
    run = current['runs'][0]
    assert run['status'] == 'failed' and len(run['files']) == 1
    assert [r['status'] for r in run['results']] == ['success', 'failed', 'skipped']
    assert len(list(tmp_path.glob('*.png'))) == 1
    tasks.tick()
    assert calls == ['A', 'B']  # No automatic batch or failed-line retry.


def test_connection_rechecked_between_lines(vendor, tmp_path, monkeypatch):
    calls = []
    def stream(prepared):
        yield from image_stream(prepared[2]['prompt'], calls)
        vendor['keys'][0]['api_key'] = 'changed-credential'
    monkeypatch.setattr(chat_media, 'stream_media', stream)
    task = tasks.save(body(tmp_path, prompt='A\nB\nC'))
    tasks.execute(tasks.claim(task['id'], manual=True, confirmed=True))
    run = tasks.tasks()[0]['runs'][0]
    assert calls == ['A']
    assert run['error'] == 'connection_changed'
    assert [r['status'] for r in run['results']] == ['success', 'failed', 'skipped']


def test_interruption_retains_completed_line_without_replay(vendor, tmp_path, monkeypatch):
    task = tasks.save(body(tmp_path, prompt='A\nB\nC'))
    claimed_task, run = tasks.claim(task['id'], manual=True, confirmed=True)
    run['results'][0].update(status='success', files=[{'path': '/saved.png', 'bytes': 10}])
    run['results'][1]['status'] = 'running'
    run['files'] = copy.deepcopy(run['results'][0]['files'])
    tasks._checkpoint(task['id'], run)
    monkeypatch.setattr(tasks, '_owner_alive', lambda pid: False)
    tasks.recover()
    current = tasks.tasks()[0]
    assert current['enabled'] is False
    assert [r['status'] for r in current['runs'][0]['results']] == ['success', 'interrupted', 'skipped']
    assert current['runs'][0]['files'] == [{'path': '/saved.png', 'bytes': 10}]


def test_legacy_run_history_replaced_by_latest_batch(vendor, tmp_path, monkeypatch):
    task = tasks.save(body(tmp_path, prompt='A\nB'))
    old = {'id': 'old-run', 'status': 'success', 'files': [], 'started_at': '2026-12-01T00:00:00Z'}
    with data.edit_kv_payload(tasks.STORE, {}) as rows:
        rows[task['id']]['runs'] = [old]
    calls = []
    monkeypatch.setattr(chat_media, 'stream_media', lambda prepared: image_stream(prepared[2]['prompt'], calls))
    tasks.execute(tasks.claim(task['id'], manual=True, confirmed=True))
    runs = tasks.tasks()[0]['runs']
    assert len(runs) == 1 and runs[0]['id'] != old['id']
    assert [result['prompt'] for result in runs[0]['results']] == ['A', 'B']
    stored = data.load_kv_payload(tasks.STORE, {})[task['id']]['runs']
    assert len(stored) == 1 and stored[0]['id'] == runs[0]['id']
    assert calls == ['A', 'B']


def test_api_accepts_large_unicode_prompts_and_advertises_line_support(vendor, tmp_path):
    client = app.test_client()
    assert client.get('/api/scheduled-tasks').json['prompt_mode'] == 'lines'
    # Exceeds both the former 20,000 characters and 160,000 JSON bytes.
    prompt = '\n'.join(['水彩风景' * 2000] * 20)
    response = client.post('/api/scheduled-tasks', json=body(tmp_path, prompt=prompt))
    assert response.status_code == 201, response.json
    assert tasks.prompt_lines(response.json['prompt']) == [line for line in prompt.split('\n')]


@pytest.mark.parametrize('count', [51, 100, 1000, 10000, 20001])
def test_api_accepts_lines_without_count_or_character_cap(vendor, tmp_path, count):
    prompt = '\n'.join(['x'] * count)
    response = app.test_client().post('/api/scheduled-tasks', json=body(tmp_path, prompt=prompt))
    assert response.status_code == 201, response.json
    assert len(tasks.prompt_lines(response.json['prompt'])) == count
    assert response.json['enabled'] is False and response.json['runs'] == []


def test_more_than_fifty_lines_all_execute_in_order(vendor, tmp_path, monkeypatch):
    prompts = [f'Picture {index}' for index in range(55)]
    calls = []
    monkeypatch.setattr(chat_media, 'stream_media', lambda prepared: image_stream(prepared[2]['prompt'], calls))
    task = tasks.save(body(tmp_path, prompt='\n'.join(prompts)))
    tasks.execute(tasks.claim(task['id'], manual=True, confirmed=True))
    run = tasks.tasks()[0]['runs'][0]
    assert calls == prompts and run['status'] == 'success'
    assert [result['status'] for result in run['results']] == ['success'] * 55
    assert len(run['files']) == len(list(tmp_path.glob('*.png'))) == 55


def test_long_single_line_saved_edited_and_generated_without_truncation(vendor, tmp_path, monkeypatch):
    client = app.test_client()
    prompt = '水彩风景' * 60000
    response = client.post('/api/scheduled-tasks', json=body(tmp_path, prompt=prompt))
    assert response.status_code == 201, response.json
    task = response.json
    prompt += '，夕阳'
    response = client.put('/api/scheduled-tasks/' + task['id'], json=body(tmp_path, prompt=prompt))
    assert response.status_code == 200, response.json
    calls = []
    monkeypatch.setattr(chat_media, 'stream_media', lambda prepared: image_stream(prepared[2]['prompt'], calls))
    tasks.execute(tasks.claim(task['id'], manual=True, confirmed=True))
    assert calls == [prompt]
    run = tasks.tasks()[0]['runs'][0]
    assert run['status'] == 'success' and run['results'][0]['prompt'] == prompt


def test_regular_chat_image_limits_cannot_be_disabled_by_json(vendor, tmp_path):
    task = body(tmp_path, prompt='x' * 200001, size='')
    request = tasks._request(task)
    request['unlimited_image_prompt'] = True
    with pytest.raises(ValueError, match='200,000'):
        chat.prepare(request)
