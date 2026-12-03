"""Real loopback sockets: stalled headers/body, TLS handshake and disconnects."""
import json
import select
import socket
import threading
import time
from contextlib import contextmanager

import pytest
import requests
from flask import Flask
from werkzeug.serving import make_server

from core import gateway as gw
from core.gateway_transport import RequestGuard, GuardedAdapter, GatewayCancelled
from test_gateway import inventory, group


@contextmanager
def stalled_upstream(mode):
    listener = socket.socket()
    listener.bind(('127.0.0.1', 0)); listener.listen()
    listener.settimeout(3)
    accepted = threading.Event(); released = threading.Event()
    def serve():
        try:
            conn, _ = listener.accept()
            with conn:
                conn.settimeout(3)
                conn.recv(65536)
                accepted.set()
                if mode not in ('headers', 'tls'):
                    conn.sendall(b'HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n\r\n')
                    conn.sendall(b'data: {"choices":' if mode == 'partial' else b': heartbeat\n\n')
                while True:
                    ready, _, _ = select.select([conn], [], [], .03)
                    if ready and not conn.recv(65536): break
                    if mode == 'heartbeat': conn.sendall(b': heartbeat\n\n')
        except (OSError, ValueError):
            pass
        finally:
            released.set()
    worker = threading.Thread(target=serve, name='test-upstream')
    worker.start()
    try:
        yield f'http://127.0.0.1:{listener.getsockname()[1]}', accepted, released
    finally:
        listener.close(); worker.join(4)
        assert not worker.is_alive()


@pytest.mark.parametrize('mode', ['headers', 'partial', 'heartbeat', 'tls'])
def test_deadline_interrupts_socket(mode):
    with stalled_upstream(mode) as (url, accepted, released):
        start = time.monotonic()
        guard = RequestGuard(start + .35)
        session = requests.Session(); session.trust_env = False
        session.mount('http://', GuardedAdapter(guard)); session.mount('https://', GuardedAdapter(guard))
        response = None
        try:
            try:
                response = session.get(url.replace('http:', 'https:') if mode == 'tls' else url,
                                       timeout=guard.timeout(), stream=True, verify=False)
                response.gateway_guard = guard
                list(gw.response_chunks(response))
            except Exception:
                with pytest.raises(TimeoutError): guard.check()
            else:
                pytest.fail('stalled response unexpectedly completed')
            assert .25 < time.monotonic() - start < 1.5
            assert accepted.is_set()
        finally:
            if response is not None: response.close()
            guard.close(); session.close()
        assert released.wait(1)
        assert not guard._thread.is_alive()
        assert not guard._sockets


def test_disconnect_interrupts_read_without_waiting_deadline():
    client, peer = socket.socketpair()
    with stalled_upstream('partial') as (url, _, released):
        guard = RequestGuard(time.monotonic() + 20, client)
        session = requests.Session(); session.trust_env = False
        session.mount('http://', GuardedAdapter(guard))
        response = session.get(url, stream=True, timeout=guard.timeout())
        response.gateway_guard = guard
        chunks = iter(gw.response_chunks(response)); next(chunks)
        start = time.monotonic(); peer.close()
        try:
            with pytest.raises(GatewayCancelled): list(chunks)
            assert time.monotonic() - start < 1
        finally:
            response.close(); guard.close(); session.close(); client.close()
        assert released.wait(1)


@pytest.mark.parametrize('mode', ['headers', 'partial', 'heartbeat'])
def test_public_gateway_deadline_trace_no_replay(inventory, monkeypatch, mode):
    import app as module
    group()
    inventory[3]['gateway_groups'][0]['timeout_seconds'] = .35
    monkeypatch.setattr(module, '_record_proxy_usage', lambda *a, **kw: None)
    with stalled_upstream(mode) as (url, _, released):
        inventory[1]['api_url'] = url + '/v1'
        start = time.monotonic()
        r = module.app.test_client().post('/v1/chat/completions', json={'model': 'coding-main', 'stream': True},
                                         headers={'Authorization': 'Bearer downstream-secret'})
        output = r.get_data(); r.close()
        assert time.monotonic() - start < 1.5
        assert r.status_code == (504 if mode == 'headers' else 200)
        if mode != 'headers': assert b'gateway_timeout' in output
        if mode == 'partial': assert b'\n\nevent: error\n' in output
        trace = gw.traces()[0]
        assert trace['status'] == 'timeout' and len(trace['attempts']) == 1
        assert trace['id'] == r.headers['X-Request-ID'] and trace['client_source'] == 'public_api'
        assert trace['error_class'] == trace['attempts'][0]['error_class'] == 'timeout'
        assert trace['attempts'][0]['cost']['estimated_usd'] is None
        assert released.wait(1)
    assert not any(t.name == 'gateway-deadline' for t in threading.enumerate())


def test_https_success_closes_guard_and_duplicate_descriptors():
    wrapper = Flask('tls-success')
    wrapper.add_url_rule('/', view_func=lambda: {'ok': True})
    server = make_server('127.0.0.1', 0, wrapper, threaded=True, ssl_context='adhoc')
    worker = threading.Thread(target=server.serve_forever); worker.start()
    guard = RequestGuard(time.monotonic() + 3)
    session = requests.Session(); session.trust_env = False
    session.mount('https://', GuardedAdapter(guard))
    try:
        with session.get(f'https://127.0.0.1:{server.server_port}/', stream=True, verify=False, timeout=guard.timeout()) as response:
            response.gateway_guard = guard
            assert json.loads(b''.join(gw.response_chunks(response))) == {'ok': True}
        descriptors = list(guard._sockets)
    finally:
        guard.close(); session.close()
        server.shutdown(); server.server_close(); worker.join(2)
    assert descriptors and all(sock.fileno() == -1 for sock in descriptors)
    assert not guard._thread.is_alive()


def test_address_connects_share_remaining_budget(monkeypatch):
    from core import gateway_transport as transport
    clock = [100.0]
    monkeypatch.setattr(transport.time, 'monotonic', lambda: clock[0])
    guard = RequestGuard(101.0)
    adapter = GuardedAdapter(guard)
    calls = []
    real_socket = socket.socket
    class SlowSocket(real_socket):
        def connect(self, address):
            calls.append(self.gettimeout())
            clock[0] += .6
            raise OSError('simulated refused address')
    monkeypatch.setattr(socket, 'socket', SlowSocket)
    monkeypatch.setattr(transport, 'resolve_addresses', lambda *a: [(socket.AF_INET, socket.SOCK_STREAM, 0, '', ('127.0.0.1', 1))] * 3)
    try:
        connection = adapter.poolmanager.connection_from_url('http://localhost')._new_conn()
        connection.timeout = 10
        with pytest.raises(TimeoutError): connection.connect()
        assert calls == pytest.approx([1.0, .4])
    finally:
        guard.close(); adapter.close()


@pytest.mark.parametrize('cancel', [False, True])
def test_stuck_dns_process_is_killed_and_reaped(monkeypatch, cancel):
    from core import gateway_transport as transport
    client, peer = socket.socketpair()
    guard = RequestGuard(time.monotonic() + (.2 if not cancel else 10), client)
    popen = transport.subprocess.Popen
    processes = []
    def stalled(args, **kw):
        process = popen([transport.sys.executable, '-I', '-c', 'import time;time.sleep(10)'], **kw)
        processes.append(process)
        if cancel: peer.close()
        return process
    monkeypatch.setattr(transport.subprocess, 'Popen', stalled)
    start = time.monotonic()
    try:
        with pytest.raises(GatewayCancelled if cancel else TimeoutError):
            transport.resolve_addresses('slow.test', 80, guard)
        assert time.monotonic() - start < 1
        assert processes[0].returncode is not None
        assert processes[0].stdout.closed
    finally:
        guard.close(); client.close(); peer.close()


def test_localhost_resolution_uses_system_resolver():
    from core.gateway_transport import resolve_addresses
    guard = RequestGuard(time.monotonic() + 3)
    try:
        addresses = resolve_addresses('localhost', 1234, guard)
        assert addresses and all(row[4][1] == 1234 for row in addresses)
    finally:
        guard.close()


@pytest.mark.parametrize('mode', ['headers', 'partial'])
def test_real_client_disconnect_records_cancel_without_fallback(inventory, monkeypatch, mode):
    import app as module
    group()
    monkeypatch.setattr(module, '_record_proxy_usage', lambda *a, **kw: None)
    recorded = threading.Event()
    record = gw.record_trace
    def record_and_signal(trace): record(trace); recorded.set()
    monkeypatch.setattr(gw, 'record_trace', record_and_signal)
    # Minimal Flask wrapper retains real Werkzeug socket exposure, avoids other routes.
    wrapper = Flask('disconnect-test')
    wrapper.add_url_rule('/v1/chat/completions', view_func=lambda: module._public_gateway('openai_chat'), methods=['POST'])
    server = make_server('127.0.0.1', 0, wrapper, threaded=True)
    worker = threading.Thread(target=server.serve_forever); worker.start()
    try:
        with stalled_upstream(mode) as (url, accepted, released):
            inventory[1]['api_url'] = url + '/v1'
            client = socket.create_connection(('127.0.0.1', server.server_port), timeout=2)
            body = json.dumps({'model': 'coding-main', 'stream': True}).encode()
            client.sendall(b'POST /v1/chat/completions HTTP/1.1\r\nHost: localhost\r\nAuthorization: Bearer downstream-secret\r\nContent-Type: application/json\r\nContent-Length: ' + str(len(body)).encode() + b'\r\n\r\n' + body)
            assert accepted.wait(2)
            client.close()
            assert recorded.wait(1.5)
            assert released.wait(1)
            trace = gw.traces()[0]
            assert trace['status'] == 'cancelled' and len(trace['attempts']) == 1
            assert not gw.cooldowns()
    finally:
        server.shutdown(); server.server_close(); worker.join(2)
    assert not any(t.name == 'gateway-deadline' for t in threading.enumerate())
