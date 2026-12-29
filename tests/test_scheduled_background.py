"""Slow generation must not occupy the request handler or a SQLite write lock."""
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from app import app
from core import chat_media, data, scheduled_tasks as tasks
from test_scheduled_tasks import body, vendor  # noqa: F401
from test_scheduled_prompt_lines import image_stream


def test_slow_background_run_allows_reads_writes_and_summary(vendor, tmp_path, monkeypatch):
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()
    calls = []
    def stream(prepared):
        entered.set()
        assert release.wait(15)
        yield from image_stream(prepared[2]['prompt'], calls)
    monkeypatch.setattr(chat_media, 'stream_media', stream)
    original = tasks.execute
    def execute(claimed):
        try:
            original(claimed)
        finally:
            finished.set()
    monkeypatch.setattr(tasks, 'execute', execute)
    task = tasks.save(body(tmp_path, prompt='Long prompt ' * 10000))
    client = app.test_client()
    try:
        response = client.post('/api/scheduled-tasks/' + task['id'] + '/run', json={'cost_confirmed': True})
        assert response.status_code == 202
        assert entered.wait(3) and not finished.is_set()
        def frontend_requests():
            with app.test_client() as front:
                assert front.get('/api/version').status_code == 200
                summary = front.get('/api/scheduled-tasks?view=summary')
                full = front.get('/api/scheduled-tasks/' + task['id'])
                assert summary.status_code == full.status_code == 200
                assert len(summary.data) < len(full.data) / 10
                item = summary.json['items'][0]
                assert item['running_id'] and 'prompt' not in item
                assert item['runs'][0]['summary_only'] is True
                assert 'results' not in item['runs'][0]
                assert front.post('/api/scheduled-tasks/' + task['id'] + '/pause', json={}).status_code == 200
                # An unrelated write must not wait for the upstream stream.
                data.save_kv_payload('background-ui-test', {'responsive': True})
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(frontend_requests).result(timeout=3)
        assert not finished.is_set()
        assert client.get('/api/scheduled-tasks/missing').status_code == 404
    finally:
        release.set()
        assert finished.wait(5)
    assert len(calls) == 1 and tasks.tasks()[0]['runs'][0]['status'] == 'success'


def test_summary_is_read_only_and_detail_keeps_resume_safety(vendor, tmp_path, monkeypatch):
    calls = []
    def stream(prepared):
        calls.append(prepared[2]['prompt'])
        from core.chat import sse
        yield sse('error', message='local fixture failure')
    monkeypatch.setattr(chat_media, 'stream_media', stream)
    task = tasks.save(body(tmp_path, prompt='A\nB'))
    tasks.execute(tasks.claim(task['id'], manual=True, confirmed=True))
    before = data.load_kv_payload(tasks.STORE)
    client = app.test_client()
    summary = client.get('/api/scheduled-tasks?view=summary')
    detail = client.get('/api/scheduled-tasks/' + task['id'])
    assert summary.status_code == detail.status_code == 200
    assert summary.json['items'][0]['can_resume']
    assert detail.json['runs'][0]['results'][0]['request_started'] is True
    assert 'connection_binding' not in detail.json
    assert 'resume_config' not in detail.json['runs'][0] and 'owner_pid' not in detail.json['runs'][0]
    assert summary.headers['Cache-Control'] == detail.headers['Cache-Control'] == 'private, no-store'
    assert data.load_kv_payload(tasks.STORE) == before
    class ImmediateThread:
        def __init__(self, target, args, **kwargs): self.target, self.args = target, args
        def start(self): self.target(*self.args)
    monkeypatch.setattr(tasks.threading, 'Thread', ImmediateThread)
    response = client.post('/api/scheduled-tasks/' + task['id'] + '/resume', json={'cost_confirmed': True})
    assert response.status_code == 202
    assert calls == ['A', 'A']
    assert tasks.tasks()[0]['runs'][0]['results'][0]['resolution'] == 'user_verified_retry'
