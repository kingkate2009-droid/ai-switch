import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import requests

from core import quality_jobs as jobs
from core import model_quality as quality
from app import app


@pytest.mark.parametrize('mode,expected', [
    ('headers', 'timeout'), ('body', 'timeout'), ('disconnect', 'transport_error'),
])
def test_real_http_wait_and_disconnect_classification(monkeypatch, mode, expected):
    release = threading.Event()
    calls = []
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            self.rfile.read(int(self.headers['Content-Length']))
            calls.append(self.path)
            if mode == 'headers':
                release.wait(3)
                return
            self.send_response(200)
            self.send_header('Content-Length', '100')
            self.end_headers()
            self.wfile.write(b'{')
            self.wfile.flush()
            if mode == 'body':
                release.wait(3)
            # A short body followed by EOF must remain a transport error.

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    session = requests.Session()
    session.trust_env = False
    monkeypatch.setattr(quality, '_new_session', lambda: session)
    monkeypatch.setattr(quality, 'QUALITY_REQUEST_TIMEOUT_SECONDS', .25)
    try:
        with pytest.raises(quality.QualityRequestError) as error:
            quality._request_text('openai_chat', f'http://127.0.0.1:{server.server_port}',
                                  'synthetic-key', 'local-model', 'local-prompt')
        assert error.value.kind == expected
        assert error.value.attempts == 1
        assert str(error.value) == expected
        assert calls == ['/v1/chat/completions']
    finally:
        release.set()
        session.close()
        server.shutdown()
        server.server_close()
        worker.join(2)


def wait_for(predicate):
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        if predicate():
            return
        threading.Event().wait(.01)
    raise AssertionError('worker did not finish')


@pytest.fixture
def registry(monkeypatch):
    monkeypatch.setattr(jobs, '_jobs', {})
    return jobs


def test_async_api_reports_progress_deduplicates_and_cancels(registry, monkeypatch):
    release, entered = threading.Event(), threading.Event()
    calls = []
    def evaluate(*args, progress, cancelled, **kwargs):
        calls.append(args)
        progress({'completed': 1, 'total': 12, 'case_id': 'literal', 'phase': 'requesting'})
        entered.set()
        release.wait(2)
        return {'status': 'cancelled' if cancelled() else 'completed', 'results': []}
    monkeypatch.setattr(jobs, 'evaluate_model_quality', evaluate)
    client = app.test_client()
    path = '/api/vendors/v/keys/k/models/m/quality?async=1'
    try:
        first = client.post(path, json={})
        assert first.status_code == 202
        ident = first.json['id']
        assert entered.wait(1)
        assert client.post(path, json={}).json['id'] == ident
        assert len(calls) == 1
        status = client.get('/api/quality/jobs/' + ident).json
        assert status['progress']['completed'] == 1
        assert status['status'] == 'running'
        assert client.post('/api/quality/jobs/' + ident + '/cancel').json['status'] == 'cancelled'
    finally:
        release.set()
        wait_for(lambda: all(j['_exited'] for j in jobs._jobs.values()))
    assert jobs.get_job(ident)['status'] == 'cancelled'
    assert client.get('/api/quality/jobs/missing').status_code == 404


def test_stalled_workers_are_terminal_and_still_bounded(registry, monkeypatch):
    release = threading.Event()
    monkeypatch.setattr(jobs, 'evaluate_model_quality', lambda *a, **kw: release.wait(2) or {})
    try:
        first = jobs.start_job('v', 'k', 'm')
        second = jobs.start_job('v', 'k', 'n')
        jobs._jobs[first['id']]['_activity'] -= jobs.STALL_SECONDS + 1
        assert jobs.get_job(first['id'])['status'] == 'failed'
        assert jobs._jobs[first['id']]['_cancel'].is_set()
        with pytest.raises(ValueError):
            jobs.start_job('v', 'k', 'third')
    finally:
        release.set()
        wait_for(lambda: all(j['_exited'] for j in jobs._jobs.values()))


def test_worker_exception_always_finishes_without_secret(registry, monkeypatch):
    def broken(*a, **kw):
        raise RuntimeError('secret-token')
    monkeypatch.setattr(jobs, 'evaluate_model_quality', broken)
    job = jobs.start_job('v', 'k', 'm')
    wait_for(lambda: jobs._jobs[job['id']]['_exited'])
    result = jobs.get_job(job['id'])
    assert result['status'] == 'failed'
    assert 'secret-token' not in str(result)


def test_closed_tab_lease_stops_future_samples(registry, monkeypatch):
    release = threading.Event()
    def evaluate(*a, **kw):
        release.wait(2)
        return {'status': 'completed'}
    monkeypatch.setattr(jobs, 'evaluate_model_quality', evaluate)
    try:
        job = jobs.start_job('v', 'k', 'm')
        jobs._jobs[job['id']]['_polled'] -= jobs.CLIENT_LEASE_SECONDS + 1
        with jobs._lock:
            jobs._expire()
        assert jobs._jobs[job['id']]['_cancel'].is_set()
        assert jobs.get_job(job['id'])['status'] == 'failed'
    finally:
        release.set()
        wait_for(lambda: all(j['_exited'] for j in jobs._jobs.values()))


def test_body_reader_enforces_deadline_size_and_closes(monkeypatch):
    class Response:
        closed = False
        def iter_content(self, chunk_size):
            yield b'a'
            yield b'b'
        def close(self):
            self.closed = True
    response = Response()
    with pytest.raises(quality.QualityRequestError, match='timeout'):
        quality._read_quality_response(response, time.monotonic() - 1)
    assert response.closed
    monkeypatch.setattr(quality, 'QUALITY_MAX_RESPONSE_BYTES', 1)
    response = Response()
    with pytest.raises(quality.QualityRequestError, match='response_too_large'):
        quality._read_quality_response(response, time.monotonic() + 10)
    assert response.closed


def test_cancel_preserves_old_report_and_auth_failure_stops(monkeypatch):
    key = {'id': 'k', 'api_key': 'secret'}
    monkeypatch.setattr(quality, 'get_vendor', lambda _: {'keys': [key], 'api_url': 'https://example.invalid'})
    monkeypatch.setattr(quality, 'model_is_verified_usable', lambda *a: True)
    monkeypatch.setattr(quality, 'effective_model_endpoints', lambda *a: ['openai_chat'])
    monkeypatch.setattr(quality, 'get_model_price', lambda _: {'known': False})
    saved, called = [], []
    monkeypatch.setattr(quality, 'update_model_quality_score', lambda *a: saved.append(a))
    def rejected(*a):
        called.append(1)
        raise quality.QualityRequestError('http_error', 403)
    monkeypatch.setattr(quality, '_request_text', rejected)
    result = quality.evaluate_model_quality('v', 'k', 'm', cancelled=lambda: True)
    assert result['status'] == 'cancelled'
    assert saved == called == []
    events = []
    result = quality.evaluate_model_quality('v', 'k', 'm', progress=events.append)
    assert len(called) == 1
    assert result['request_count'] == 1
    assert result['skipped_count'] == 11
    assert result['reliability'] == 0
    assert events[0]['phase'] == 'requesting'
    assert events[-1]['phase'] == 'saving'
