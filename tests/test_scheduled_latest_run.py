"""Latest-only scheduled-task retention, isolated storage and local images."""
import copy

import pytest

from app import app
from core import chat_media, data, scheduled_tasks as tasks
from test_scheduled_prompt_lines import image_stream
from test_scheduled_tasks import body, vendor  # noqa: F401


def seed_history(task, tmp_path, status='success'):
    image = tmp_path / 'previous.png'
    image.write_bytes(b'previous image must stay')
    runs = [{'id': f'old-{index}', 'status': status, 'owner_pid': 123,
             'files': [{'path': str(image), 'bytes': image.stat().st_size}],
             'started_at': f'2026-12-{index + 1:02d}T00:00:00Z'} for index in range(3)]
    with data.edit_kv_payload(tasks.STORE, {}) as rows:
        rows[task['id']]['runs'] = copy.deepcopy(runs)
    return runs, image


@pytest.mark.parametrize('status', ['success', 'failed', 'interrupted'])
def test_legacy_api_returns_latest_without_writing_and_recovery_prunes(vendor, tmp_path, status):
    task = tasks.save(body(tmp_path))
    runs, image = seed_history(task, tmp_path, status)
    before = data.load_kv_payload(tasks.STORE, {})
    public = app.test_client().get('/api/scheduled-tasks').json['items'][0]
    expected = copy.deepcopy(runs[-1])
    expected.pop('owner_pid')
    assert public['runs'] == [expected]
    assert data.load_kv_payload(tasks.STORE, {}) == before
    tasks.recover()
    after = data.load_kv_payload(tasks.STORE, {})
    assert after[task['id']]['runs'] == runs[-1:]
    assert {k: v for k, v in after[task['id']].items() if k != 'runs'} == {
        k: v for k, v in before[task['id']].items() if k != 'runs'}
    assert image.read_bytes() == b'previous image must stay'
    tasks.recover()
    assert data.load_kv_payload(tasks.STORE, {}) == after


@pytest.mark.parametrize('operation', ['save', 'pause'])
def test_legacy_edit_and_pause_also_prune(vendor, tmp_path, operation):
    task = tasks.save(body(tmp_path))
    runs, image = seed_history(task, tmp_path)
    if operation == 'save':
        tasks.save({'name': 'Renamed'}, task['id'])
    else:
        tasks.pause(task['id'])
    assert data.load_kv_payload(tasks.STORE, {})[task['id']]['runs'] == runs[-1:]
    assert image.exists()


@pytest.mark.parametrize('alive', [True, False])
def test_recovery_keeps_active_lock_and_full_per_line_results(vendor, tmp_path, monkeypatch, alive):
    task = tasks.save(body(tmp_path, prompt='A\nB'))
    _, run = tasks.claim(task['id'], manual=True, confirmed=True)
    run['results'][0]['status'] = 'success'
    run['results'][1]['status'] = 'running'
    tasks._checkpoint(task['id'], run)
    with data.edit_kv_payload(tasks.STORE, {}) as rows:
        rows[task['id']]['runs'] = [{'id': 'earlier'}, copy.deepcopy(run), {'id': 'out-of-order'}]
    monkeypatch.setattr(tasks, '_owner_alive', lambda pid: alive)
    tasks.recover()
    current = data.load_kv_payload(tasks.STORE, {})[task['id']]
    assert len(current['runs']) == 1 and current['runs'][0]['id'] == run['id']
    assert len(current['runs'][0]['results']) == 2
    if alive:
        assert current['running_id'] == run['id']
        with pytest.raises(tasks.TaskError, match='task_running'):
            tasks.claim(task['id'], manual=True, confirmed=True)
        tasks._checkpoint(task['id'], run, final=True)
    else:
        assert 'running_id' not in current
        assert current['runs'][0]['status'] == 'interrupted'
        assert [r['status'] for r in current['runs'][0]['results']] == ['success', 'interrupted']


def test_second_failed_run_replaces_success_but_keeps_all_images(vendor, tmp_path, monkeypatch):
    task = tasks.save(body(tmp_path, prompt='A\nB'))
    calls = []
    monkeypatch.setattr(chat_media, 'stream_media', lambda prepared: image_stream(prepared[2]['prompt'], calls))
    tasks.execute(tasks.claim(task['id'], manual=True, confirmed=True))
    first = tasks.tasks()[0]['runs'][0]
    first_images = list(tmp_path.glob('*.png'))
    assert len(first_images) == 2
    claimed = tasks.claim(task['id'], manual=True, confirmed=True)
    current = tasks.tasks()[0]
    assert len(current['runs']) == 1 and current['runs'][0]['id'] != first['id']
    assert current['runs'][0]['status'] == 'running'
    monkeypatch.setattr(chat_media, 'stream_media', lambda prepared: iter(()))
    tasks.execute(claimed)
    current = data.load_kv_payload(tasks.STORE, {})[task['id']]
    assert len(current['runs']) == 1 and current['runs'][0]['status'] == 'failed'
    assert [r['status'] for r in current['runs'][0]['results']] == ['failed', 'skipped']
    assert all(image.exists() for image in first_images)
    assert calls == ['A', 'B']
