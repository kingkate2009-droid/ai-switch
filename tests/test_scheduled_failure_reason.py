"""Failure categories survive execution, persistence and both API views safely."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import requests

from app import app
from core import chat, chat_media, scheduled_tasks as tasks
from test_scheduled_tasks import body, vendor  # noqa: F401


@pytest.mark.parametrize('status,response,expected', [
    (401, b'private raw upstream error', 'upstream_http_401'),
    (429, b'private raw upstream error', 'upstream_http_429'),
    (503, b'private raw upstream error', 'upstream_http_503'),
    (200, b'not json: private raw upstream error', 'invalid_media_response'),
    (200, b'{"error":{"message":"private raw upstream error"}}', 'upstream_generation_failed'),
    (200, b'{"data":[]}', 'no_image_result'),
])
def test_local_upstream_failure_persisted_and_visible(vendor, tmp_path, status, response, expected):
    calls = []
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args): pass
        def do_POST(self):
            calls.append(self.path)
            self.rfile.read(int(self.headers['Content-Length']))
            self.send_response(status)
            self.end_headers()
            self.wfile.write(response)
    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    vendor['api_url'] = f'http://127.0.0.1:{server.server_port}/v1'
    try:
        task = tasks.save(body(tmp_path, prompt='A\nB'))
        tasks.execute(tasks.claim(task['id'], manual=True, confirmed=True))
    finally:
        server.shutdown()
        server.server_close()
    assert calls == ['/v1/images/generations']  # No retry or alternate endpoint.
    client = app.test_client()
    for path in ('', '?view=summary', '/' + task['id']):
        value = client.get('/api/scheduled-tasks' + path).json
        current = value if path.startswith('/') else value['items'][0]
        assert not current['enabled'] and current['can_resume']
        run = current['runs'][0]
        assert run['error'] == expected and run['status'] == 'failed'
        if 'results' in run:
            assert run['results'][0]['error'] == expected
            assert run['results'][0]['request_started']
            assert run['results'][1]['status'] == 'skipped'
            assert not run['results'][1].get('request_started')
        assert 'private raw' not in json.dumps(value)


@pytest.mark.parametrize('exc,expected', [
    (requests.Timeout('secret-url'), 'generation_timeout'),
    (requests.ConnectionError('secret-url'), 'upstream_connection_failed'),
])
def test_transport_failure_category(vendor, tmp_path, monkeypatch, exc, expected):
    def post(*args, **kwargs): raise exc
    monkeypatch.setattr(chat_media.requests.Session, 'post', post)
    task = tasks.save(body(tmp_path))
    tasks.execute(tasks.claim(task['id'], manual=True, confirmed=True))
    run = tasks.tasks()[0]['runs'][0]
    assert run['error'] == expected
    assert 'secret-url' not in json.dumps(run)


@pytest.mark.parametrize('payload,expected', [
    ({'message': 'Media response too large'}, 'media_response_too_large'),
    ({'message': 'Upstream HTTP 500\nBearer private'}, 'generation_failed'),
    ({'message': 'Upstream HTTP 999'}, 'generation_failed'),
    ({'message': 'Upstream HTTP ４０１'}, 'generation_failed'),
    ({'message': {'api_key': 'private'}}, 'generation_failed'),
    (['private'], 'generation_failed'),
    ({'message': '<script>private</script>'}, 'generation_failed'),
])
def test_only_allowlisted_messages_survive(payload, expected):
    assert tasks._media_failure(payload) == expected


def test_legacy_error_not_fabricated(vendor, tmp_path, monkeypatch):
    def stream(prepared): yield chat.sse('error', message='unknown private error')
    monkeypatch.setattr(chat_media, 'stream_media', stream)
    task = tasks.save(body(tmp_path))
    tasks.execute(tasks.claim(task['id'], manual=True, confirmed=True))
    before = tasks.tasks()[0]
    assert before['runs'][0]['error'] == 'generation_failed'
    assert app.test_client().get('/api/scheduled-tasks/' + task['id']).json == before
