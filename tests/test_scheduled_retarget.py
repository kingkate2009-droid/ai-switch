"""Changing image supplier resumes only unfinished items, never successful ones."""
import copy
import json
from pathlib import Path

import pytest

from app import app
from core import chat, chat_media, data, scheduled_tasks as tasks
from test_scheduled_tasks import vendor  # noqa: F401
from test_scheduled_resume import failed_batch
from test_scheduled_prompt_lines import image_stream


def switch_target(vendor, tmp_path, monkeypatch, change):
    task, _ = failed_batch(tmp_path, monkeypatch)
    before = tasks.task_detail(task['id'])
    other = copy.deepcopy(vendor)
    other.update(id='v2', name='Second supplier', api_url='https://second.invalid/v1')
    other['keys'][0].update(id='k2', api_key='second-secret', models=['gpt-image-1', 'gpt-image-2'])
    vendor['keys'].append({**copy.deepcopy(vendor['keys'][0]), 'id': 'k2', 'api_key': 'other-secret', 'models': ['gpt-image-1', 'gpt-image-2']})
    vendor['keys'][0]['models'].append('gpt-image-2')
    monkeypatch.setattr(chat, 'get_vendor', lambda ident: {'v': vendor, 'v2': other}.get(ident))
    monkeypatch.setattr(chat, 'get_vendors', lambda: [vendor, other])
    tasks.save(change, task['id'])
    return task, before


@pytest.mark.parametrize('change', [
    {'vendor_id': 'v2', 'key_id': 'k2', 'model': 'gpt-image-2'},
    {'key_id': 'k2'}, {'model': 'gpt-image-2'},
])
@pytest.mark.parametrize('action,expected', [('retry', ['B', 'C']), ('skip', ['C'])])
def test_retarget_preserves_success_and_uses_current_binding(vendor, tmp_path, monkeypatch, change, action, expected):
    task, before = switch_target(vendor, tmp_path, monkeypatch, change)
    saved = Path(before['runs'][0]['files'][0]['path'])
    stat = saved.stat()
    sent = []
    def stream(prepared):
        sent.append(prepared)
        yield from image_stream(prepared[2]['prompt'], [])
    monkeypatch.setattr(chat_media, 'stream_media', stream)
    saved_schedule = tasks.task_detail(task['id'])['next_run_at']
    claimed = tasks.claim_resume(task['id'], confirmed=True, uncertain_action=action)
    tasks.execute(claimed)
    after = tasks.task_detail(task['id'])
    run = after['runs'][0]
    assert [p[2]['prompt'] for p in sent] == expected
    assert all(p[4]['vendor_id'] == after['vendor_id'] and p[4]['key_id'] == after['key_id'] for p in sent)
    assert all(p[2]['model'] == after['model'] for p in sent)
    assert all(p[1]['Authorization'] == 'Bearer ' + ('second-secret' if change.get('vendor_id') else 'other-secret' if change.get('key_id') else 'local-test-secret') for p in sent)
    assert run['id'] == before['runs'][0]['id'] and run['status'] == 'success'
    assert run['results'][0] == before['runs'][0]['results'][0]
    assert saved.stat().st_size == stat.st_size and saved.stat().st_mtime_ns == stat.st_mtime_ns
    assert after['next_run_at'] == saved_schedule and not after['enabled']
    assert run['target_changes'][0]['from'] == {'vendor_id': 'v', 'key_id': 'k', 'model': 'gpt-image-1'}
    assert run['target_changes'][0]['to'] == {k: after[k] for k in ('vendor_id', 'key_id', 'model')}
    assert run['results'][-1]['target'] == run['target_changes'][0]['to']
    assert 'secret' not in json.dumps(run) and 'connection_binding' not in json.dumps(run)


@pytest.mark.parametrize('field', ['prompt', 'size', 'output_dir'])
def test_non_target_changes_still_block_and_do_not_mutate(vendor, tmp_path, monkeypatch, field):
    task, _ = switch_target(vendor, tmp_path, monkeypatch, {'vendor_id': 'v2', 'key_id': 'k2'})
    new_dir = tmp_path / 'other'; new_dir.mkdir()
    tasks.save({field: {'prompt': 'A\nNEW\nC', 'size': '1024x1024', 'output_dir': str(new_dir)}[field]}, task['id'])
    before = data.load_kv_payload(tasks.STORE, {})
    with pytest.raises(tasks.TaskError, match='resume_task_changed'):
        tasks.claim_resume(task['id'], confirmed=True)
    assert before == data.load_kv_payload(tasks.STORE, {})


def test_confirmation_and_stale_ui_target_block_without_claim(vendor, tmp_path, monkeypatch):
    task, _ = switch_target(vendor, tmp_path, monkeypatch, {'vendor_id': 'v2', 'key_id': 'k2'})
    before = data.load_kv_payload(tasks.STORE, {})
    with pytest.raises(tasks.TaskError, match='cost_confirmation_required'):
        tasks.claim_resume(task['id'])
    client = app.test_client()
    response = client.post('/api/scheduled-tasks/' + task['id'] + '/resume', json={
        'cost_confirmed': True, 'expected_target': {'vendor_id': 'v', 'key_id': 'k', 'model': 'gpt-image-1'}})
    assert response.status_code == 409 and response.json['error'] == 'task_changed'
    assert before == data.load_kv_payload(tasks.STORE, {})


def test_target_change_during_validation_is_not_claimed(vendor, tmp_path, monkeypatch):
    task, _ = failed_batch(tmp_path, monkeypatch)
    prepare = chat.prepare
    def racing_prepare(*args, **kwargs):
        result = prepare(*args, **kwargs)
        with data.edit_kv_payload(tasks.STORE, {}) as rows:
            rows[task['id']]['model'] = 'different'
        return result
    monkeypatch.setattr(chat, 'prepare', racing_prepare)
    with pytest.raises(tasks.TaskError, match='task_changed'):
        tasks.claim_resume(task['id'], confirmed=True)
    assert not tasks.task_detail(task['id']).get('running_id')


def test_stale_inventory_binding_rejected_until_resaved(vendor, tmp_path, monkeypatch):
    task, _ = failed_batch(tmp_path, monkeypatch)
    vendor['keys'][0]['api_key'] = 'rotated-secret'
    with pytest.raises(tasks.TaskError, match='connection_changed'):
        tasks.claim_resume(task['id'], confirmed=True)
    tasks.save({}, task['id'])
    claimed = tasks.claim_resume(task['id'], confirmed=True)
    assert claimed[1]['target_changes'][0]['from'] == claimed[1]['target_changes'][0]['to']


def test_retarget_failed_again_then_resume_does_not_duplicate_change(vendor, tmp_path, monkeypatch):
    task, _ = switch_target(vendor, tmp_path, monkeypatch, {'vendor_id': 'v2', 'key_id': 'k2'})
    tasks.execute(tasks.claim_resume(task['id'], confirmed=True))
    assert tasks.task_detail(task['id'])['runs'][0]['status'] == 'failed'
    assert len(tasks.task_detail(task['id'])['runs'][0]['target_changes']) == 1
    called = []
    monkeypatch.setattr(chat_media, 'stream_media', lambda prepared: image_stream(prepared[2]['prompt'], called))
    tasks.execute(tasks.claim_resume(task['id'], confirmed=True))
    assert called == ['B', 'C']
    assert len(tasks.task_detail(task['id'])['runs'][0]['target_changes']) == 1


def test_legacy_retarget_api_accepts_current_target_without_exposing_secrets(vendor, tmp_path, monkeypatch):
    task, _ = switch_target(vendor, tmp_path, monkeypatch, {'vendor_id': 'v2', 'key_id': 'k2'})
    with data.edit_kv_payload(tasks.STORE, {}) as rows:
        rows[task['id']]['runs'][0].pop('resume_config')
        rows[task['id']]['runs'][0]['results'][0].pop('target', None)
    class NoThread:
        def __init__(self, **kwargs): pass
        def start(self): pass
    monkeypatch.setattr(tasks.threading, 'Thread', NoThread)
    response = app.test_client().post('/api/scheduled-tasks/' + task['id'] + '/resume', json={
        'cost_confirmed': True, 'expected_target': {'vendor_id': 'v2', 'key_id': 'k2', 'model': 'gpt-image-1'}})
    assert response.status_code == 202
    assert response.json['results'][0]['status'] == 'success'
    assert 'target' not in response.json['results'][0]  # Do not fabricate old provenance.
    assert 'secret' not in json.dumps(response.json) and 'resume_config' not in response.json


def test_retarget_disabled_target_and_post_claim_rotation_never_send(vendor, tmp_path, monkeypatch):
    task, _ = switch_target(vendor, tmp_path, monkeypatch, {'key_id': 'k2'})
    vendor['keys'][1]['enabled'] = False
    before = data.load_kv_payload(tasks.STORE, {})
    with pytest.raises(tasks.TaskError, match='target_unavailable'):
        tasks.claim_resume(task['id'], confirmed=True)
    assert data.load_kv_payload(tasks.STORE, {}) == before
    vendor['keys'][1]['enabled'] = True
    claimed = tasks.claim_resume(task['id'], confirmed=True)
    vendor['keys'][1]['api_key'] = 'rotated-after-claim'
    monkeypatch.setattr(chat_media, 'stream_media', lambda prepared: pytest.fail('must not send'))
    tasks.execute(claimed)
    after = tasks.task_detail(task['id'])
    assert after['runs'][0]['error'] == 'connection_changed'
    assert not after['runs'][0]['results'][1]['request_started']
