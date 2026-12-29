import copy
import json
import time
import concurrent.futures

import pytest

from app import app
from core import gateway as gw, downstream, providers


@pytest.fixture
def inventory(monkeypatch):
    store = {}
    monkeypatch.setattr(gw, 'load_kv_payload', lambda k, d=None: copy.deepcopy(store.get(k, d)))
    monkeypatch.setattr(gw, 'save_kv_payload', lambda k, v: store.update({k: copy.deepcopy(v)}))
    from gateway_store_fixture import attach_transactions
    attach_transactions(monkeypatch, gw)
    vendor = {'id': 'v', 'name': 'Provider', 'api_url': 'https://example.invalid/v1', 'headers': {}}
    keys = {str(i): {'id': str(i), 'name': 'Key' + str(i), 'api_key': 'private-' + str(i), 'enabled': True, 'models': ['alpha', 'beta']} for i in (1, 2)}
    d = {'id': 'd', 'name': 'Downstream', 'enabled': True, 'endpoint_types': ['openai', 'anthropic'], 'routes': [
        {'vendor_id': 'v', 'key_id': str(i), 'models': ['alpha', 'beta']} for i in (1, 2)]}
    monkeypatch.setattr(gw, 'get_vendor', lambda vid: vendor if vid == 'v' else None)
    monkeypatch.setattr(gw, 'get_key', lambda vid, kid: keys.get(kid))
    monkeypatch.setattr(gw, 'effective_model_endpoints', lambda v, k, m: list(gw.PROTOCOLS))
    monkeypatch.setattr(downstream, 'get_downstream_key', lambda kid, **kw: d if kid == 'd' else None)
    monkeypatch.setattr(downstream, 'list_downstream_keys', lambda **kw: [d])
    monkeypatch.setattr(downstream, 'find_downstream_by_secret', lambda secret: d if secret == 'downstream-secret' else None)
    return d, vendor, keys, store


def group(**kw):
    return gw.save_group(dict(name='coding-main', downstream_id='d', protocol='openai_chat', strategy='priority',
        members=[{'vendor_id': 'v', 'key_id': '1', 'model': 'alpha'}, {'vendor_id': 'v', 'key_id': '2', 'model': 'beta'}], **kw))


class Upstream:
    def __init__(self, status=200, chunks=None, headers=None):
        self.status_code = status
        self.headers = headers or {'Content-Type': 'application/json'}
        self.chunks = chunks if chunks is not None else [b'{"choices":[{"message":{"content":"ok"}}],"usage":{"prompt_tokens":10,"completion_tokens":5}}']
        self.closed = False

    def iter_content(self, **kw):
        for chunk in self.chunks:
            if isinstance(chunk, Exception):
                raise chunk
            yield chunk

    def close(self):
        self.closed = True


class ErrorUpstream(Upstream):
    def __init__(self, status, error, headers=None):
        super().__init__(status, [json.dumps({"error": error}).encode()], headers or {"Content-Type": "application/json"})


def run(d, send, model='coding-main', stream=False, session='', body=None):
    with app.test_request_context():
        payload = body or {'model': model, 'messages': [{'role': 'user', 'content': 'private prompt'}], 'stream': stream}
        response = gw.dispatch(d, payload, 'openai_chat', session, send, lambda *a: None)
        return response


def test_429_fallback_payload_cooldown_trace(inventory):
    d, _, _, store = inventory
    group()
    calls = []
    first = Upstream(429, headers={'Retry-After': '90'})
    second = Upstream()
    def send(m, payload, protocol, deadline):
        calls.append((m['key_id'], payload['model']))
        return first if len(calls) == 1 else second
    r = run(d, send)
    assert r.status_code == 200 and b'ok' in r.get_data()
    assert calls == [('1', 'alpha'), ('2', 'beta')]
    assert first.closed and second.closed
    trace = gw.traces()[0]
    assert r.headers['X-Request-ID'] == trace['id']
    assert [a['status'] for a in trace['attempts']] == ['rate_limit', 'success']
    assert trace['actual_model'] == 'beta' and trace['usage']['prompt_tokens'] == 10
    assert 'private' not in json.dumps(store)
    calls.clear()
    run(d, lambda m, *a: calls.append(m['key_id']) or Upstream())
    assert calls == ['2']
    assert gw.traces()[0]['attempts'][0]['status'] == 'cooldown'


def test_fallback_keeps_each_reported_usage_and_skips_unreported_fields(inventory):
    d = inventory[0]; group()
    sources = iter([
        Upstream(429, [json.dumps({'error': {'message': 'private'}, 'usage': {
            'prompt_tokens': 16, 'completion_tokens': False, 'total_tokens': -2,
            'prompt_tokens_details': {'cached_tokens': 0, 'note': 'private'},
            'completion_tokens_details': {'reasoning_tokens': 'private'}}}).encode()]), Upstream(),
    ])
    assert run(d, lambda *args: next(sources)).status_code == 200
    trace = gw.traces()[0]
    assert [a['usage'] for a in trace['attempts']] == [
        {'input_tokens': 16, 'cache_read_tokens': 0}, {'input_tokens': 10, 'output_tokens': 5}]
    assert trace['usage'] == {'prompt_tokens': 10, 'completion_tokens': 5}
    assert 'private' not in json.dumps(trace)
    assert run(d, lambda *args: Upstream(chunks=[b'{"choices":[{}]}'])).status_code == 200
    skipped, sent = gw.traces()[0]['attempts']
    assert 'usage' not in skipped and sent['usage'] == {}


@pytest.mark.parametrize('stream', [True, False])
def test_converted_gemini_keeps_native_usage_in_attempt(inventory, monkeypatch, stream):
    d = inventory[0]; group()
    monkeypatch.setattr(gw, 'effective_model_endpoints', lambda *args: ['gemini_generate'])
    obj = {'candidates': [{'finishReason': 'STOP', 'content': {'parts': [{'text': 'ok'}]}}],
           'usageMetadata': {'promptTokenCount': 12, 'candidatesTokenCount': 4, 'totalTokenCount': 18,
                             'thoughtsTokenCount': 2, 'cachedContentTokenCount': 3}}
    r = run(d, lambda *args: Upstream(chunks=[json.dumps(obj).encode()]), stream=stream)
    assert r.status_code == 200 and b'ok' in r.get_data()
    assert gw.traces()[0]['attempts'][0]['usage'] == {
        'input_tokens': 12, 'output_tokens': 4, 'total_tokens': 18, 'cache_read_tokens': 3, 'reasoning_tokens': 2}


@pytest.mark.parametrize('protocol,events,expected', [
    ('anthropic_messages', [
        {'type': 'message_start', 'message': {'usage': {'input_tokens': 1, 'output_tokens': 1,
         'cache_read_input_tokens': 20, 'cache_creation_input_tokens': 3}}},
        {'type': 'content_block_delta', 'delta': {'text': 'ok'}},
        {'type': 'message_delta', 'usage': {'output_tokens': 5}}, {'type': 'message_stop'}],
     {'input_tokens': 1, 'output_tokens': 5, 'cache_read_tokens': 20, 'cache_write_tokens': 3}),
    ('openai_responses', [{'type': 'response.output_text.delta', 'delta': 'ok'},
        {'type': 'response.completed', 'response': {'usage': {'input_tokens_details': {'cached_tokens': 4},
          'output_tokens_details': {'reasoning_tokens': 2}}}}], {'reasoning_tokens': 2, 'cache_read_tokens': 4}),
])
def test_native_stream_attempt_keeps_latest_reported_counts(inventory, protocol, events, expected):
    d = inventory[0]
    gw.save_group(dict(name='native', downstream_id='d', protocol=protocol,
                       members=[{'vendor_id': 'v', 'key_id': '1', 'model': 'alpha'}]))
    wire = b''.join(b'data: ' + json.dumps(event).encode() + b'\n\n' for event in events)
    source = Upstream(chunks=[wire[:20], wire[20:]], headers={'Content-Type': 'text/event-stream'})
    with app.test_request_context():
        r = gw.dispatch(d, {'model': 'native', 'stream': True}, protocol, '', lambda *a: source, lambda *a: None)
        assert r.get_data() == wire
    assert gw.traces()[0]['attempts'][0]['usage'] == expected


def test_attempt_cost_snapshots_survive_fallback_and_config_change(inventory, monkeypatch):
    from core import pricing
    d = inventory[0]; group()
    prices = {'alpha': {'input': 2, 'output': 6}, 'beta': {'input': 1, 'output': 4}}
    monkeypatch.setattr(pricing, 'get_user_pricing', lambda: prices)
    pricing.clear_pricing_cache()
    try:
        failed = Upstream(429, [b'{"usage":{"prompt_tokens":100,"completion_tokens":10},"error":{}}'])
        sources = iter([failed, Upstream()])
        assert run(d, lambda *a: next(sources)).status_code == 200
        trace = gw.traces()[0]
        failed_cost, final_cost = [a['cost'] for a in trace['attempts']]
        assert failed_cost == {'estimated_usd': 0.00026, 'source': 'local_rate_table', 'missing_reason': None,
                               'input_usd_per_million': 2, 'output_usd_per_million': 6}
        assert trace['estimated_cost'] == final_cost['estimated_usd'] == 0.00003
        prices['beta'] = {'input': 0, 'output': 0}
        monkeypatch.setattr(pricing, '_RATES_CACHE_TS', 0)
        assert run(d, lambda *a: Upstream()).status_code == 200
        latest, previous = gw.traces()[:2]
        assert 'cost' not in latest['attempts'][0]  # Skipped while cooling down.
        assert latest['estimated_cost'] == latest['attempts'][-1]['cost']['estimated_usd'] == 0
        assert previous == trace
    finally:
        pricing.clear_pricing_cache()


@pytest.mark.parametrize('usage,price,reason', [
    ({}, None, 'missing_usage'), ({'total_tokens': 1}, None, 'incomplete_usage'),
    ({'prompt_tokens': 0, 'completion_tokens': 0}, {'known': False}, 'unknown_price'),
    ({'prompt_tokens': 1, 'completion_tokens': 2}, {'known': True, 'input': -1, 'output': 1}, 'invalid_price'),
    ({'prompt_tokens': 1, 'completion_tokens': 2}, None, 'price_unavailable'),
])
def test_attempt_cost_missing_is_not_zero_or_a_reason_to_retry(inventory, monkeypatch, usage, price, reason):
    from core import pricing
    calls = []
    def lookup(model):
        calls.append(model)
        if price is None:
            raise RuntimeError('private diagnostic')
        return price
    monkeypatch.setattr(pricing, 'get_model_price', lookup)
    group()
    source = Upstream(chunks=[json.dumps({'choices': [{}], 'usage': usage}).encode()])
    assert run(inventory[0], lambda *args: source).status_code == 200
    trace = gw.traces()[0]
    assert len(trace['attempts']) == 1 and trace['estimated_cost'] is None
    assert trace['attempts'][0]['cost'] == {'estimated_usd': None, 'source': None, 'missing_reason': reason}
    assert calls == ([] if reason in ('missing_usage', 'incomplete_usage') else ['alpha'])
    assert 'private diagnostic' not in json.dumps(trace)


def test_active_snapshot_follows_blocked_fallback_without_writing_history(inventory):
    from threading import Event
    d = inventory[0]; group()
    reached = [Event(), Event()]; release = [Event(), Event()]

    def send(member, *args):
        i = int(member['key_id']) - 1
        reached[i].set()
        assert release[i].wait(5)
        return Upstream(429 if i == 0 else 200)

    client = app.test_client()
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(run, d, send)
        snapshots = []
        try:
            for i in range(2):
                assert reached[i].wait(5)
                res = client.get('/api/gateway/requests/active')
                assert res.status_code == 200 and res.cache_control.no_store
                data = res.get_json()
                assert data['scope'] == 'process' and data['total'] == 1
                row, = data['items']
                assert row['attempt_number'] == i + 1 and row['member']['key_id'] == str(i + 1)
                assert row['elapsed_ms'] >= row['attempt_elapsed_ms'] >= 0
                assert 'private' not in json.dumps(row) and not gw.traces()
                snapshots.append(row)
                release[i].set()
        finally:
            for event in release:
                event.set()
        assert future.result().headers['X-Request-ID'] == snapshots[0]['id'] == snapshots[1]['id']
    assert gw.active_requests()['total'] == 0
    assert [r['id'] for r in gw.traces()] == [snapshots[0]['id']]


@pytest.mark.parametrize('consume,expected', [(False, 'cancelled'), (True, 'success')])
def test_live_stream_visible_until_closed(inventory, consume, expected):
    group()
    source = Upstream(chunks=[b'data: {"choices":[{"delta":{"content":"ok"}}]}\n\n', b'data: [DONE]\n\n'],
                      headers={'Content-Type': 'text/event-stream'})
    response = run(inventory[0], lambda *a: source, stream=True)
    assert gw.active_requests()['items'][0]['id'] == response.headers['X-Request-ID']
    if consume:
        response.get_data()
    response.close()
    assert gw.active_requests()['total'] == 0 and [r['status'] for r in gw.traces()] == [expected]


def test_gateway_metrics_count_fallback_once_and_exclude_cooldown(inventory):
    d = inventory[0]; g = group()
    responses = iter([Upstream(429), Upstream(), Upstream()])
    for _ in range(2):
        assert run(d, lambda *a: next(responses)).status_code == 200
    response = app.test_client().get('/api/gateway/metrics')
    assert response.status_code == 200
    data = response.get_json()
    by_group, = data['groups']; vendor, = data['vendors']
    assert by_group['id'] == g['id'] and by_group['samples'] == data['requests'] == 2
    assert by_group['success_pct'] == 100 and by_group['fallback_pct'] == 50
    assert vendor['samples'] == 3 and vendor['success_pct'] == 66.7 and vendor['fallback_pct'] == 33.3
    assert 'private' not in json.dumps(data)


def test_bad_request_does_not_poison_key_or_retry(inventory):
    d = inventory[0]; group(); calls = []
    r = run(d, lambda m, *a: calls.append(m) or Upstream(400))
    assert r.status_code == 400 and len(calls) == 1
    assert not gw.cooldowns()
    trace, = gw.traces()
    assert trace['attempts'][0]['error_class'] == trace['error_class'] == 'invalid_request'


def test_route_rejection_has_safe_diagnostic_and_no_billable_attempt(inventory):
    response = run(inventory[0], lambda *args: pytest.fail('unexpected upstream call'), model='unrouted')
    trace, = gw.traces()
    assert trace['id'] == response.headers['X-Request-ID']
    assert trace['error_class'] == 'no_eligible_route' and trace['attempts'] == []
    assert trace.get('estimated_cost') is None


def test_context_error_uses_only_explicitly_larger_context_candidate(inventory):
    d, _, keys, _ = inventory
    group()
    keys["1"]["model_metadata"] = {"alpha": {"context_window": 1024}}
    keys["2"]["model_metadata"] = {"beta": {"context_window": 4096}}
    calls = []

    def send(member, payload, protocol, deadline):
        calls.append(member["key_id"])
        if member["key_id"] == "1":
            return ErrorUpstream(400, {"type": "invalid_request_error", "message": "maximum context length exceeded"})
        return Upstream()

    response = run(d, send, body={"model": "coding-main", "messages": [{"role": "user", "content": "hello"}]})
    assert response.status_code == 200 and calls == ["1", "2"]
    trace = gw.traces()[0]
    assert trace["attempts"][0]["status"] == "context_length"
    assert not gw.cooldowns()


def test_context_error_does_not_fallback_without_larger_declared_limit(inventory):
    d, _, keys, _ = inventory
    group()
    keys["1"]["model_metadata"] = {"alpha": {"context_window": 1024}}
    keys["2"]["model_metadata"] = {"beta": {"context_window": 1024}}
    calls = []
    response = run(
        d,
        lambda member, *args: calls.append(member["key_id"]) or ErrorUpstream(400, {"message": "maximum context length exceeded"}),
        body={"model": "coding-main", "messages": [{"role": "user", "content": "hello"}]},
    )
    assert response.status_code == 400 and calls == ["1"]
    assert gw.traces()[0]["attempts"][0]["status"] == "context_length"


@pytest.mark.parametrize("error", [
    {"type": "invalid_request_error", "message": "unknown parameter"},
    {"type": "invalid_request_error", "message": "model does not support this feature"},
    {"type": "invalid_request_error", "message": "max_tokens exceeds output token limit"},
])
def test_request_errors_do_not_retry_or_cooldown(inventory, error):
    d = inventory[0]
    group()
    calls = []
    response = run(d, lambda member, *args: calls.append(member["key_id"]) or ErrorUpstream(400, error))
    assert response.status_code == 400 and calls == ["1"]
    assert gw.traces()[0]["attempts"][0]["status"] == "invalid_request"
    assert not gw.cooldowns()


def test_quota_error_retries_and_cools_only_failed_member(inventory):
    d = inventory[0]
    group()
    calls = []
    response = run(
        d,
        lambda member, *args: calls.append(member["key_id"]) or (
            ErrorUpstream(429, {"code": "insufficient_quota", "message": "quota exceeded"})
            if member["key_id"] == "1" else Upstream()
        ),
    )
    assert response.status_code == 200 and calls == ["1", "2"]
    assert gw.traces()[0]["attempts"][0]["status"] == "quota_exhausted"
    assert len(gw.cooldowns()) == 1


@pytest.mark.parametrize(("status", "error", "expected"), [
    (401, {"message": "invalid API key"}, "credential"),
    (403, {"code": "model_not_found", "message": "model permission denied"}, "model_permission"),
])
def test_credential_and_model_permission_failures_retry_member_only(inventory, status, error, expected):
    d = inventory[0]
    group()
    calls = []
    response = run(
        d,
        lambda member, *args: calls.append(member["key_id"]) or (
            ErrorUpstream(status, error) if member["key_id"] == "1" else Upstream()
        ),
    )
    assert response.status_code == 200 and calls == ["1", "2"]
    attempts = gw.traces()[0]["attempts"]
    assert attempts[0]["status"] == expected
    assert len(gw.cooldowns()) == 1


def test_rate_limit_remains_distinct_from_quota_and_obeys_retry_after(inventory):
    d = inventory[0]
    group()
    calls = []
    response = run(
        d,
        lambda member, *args: calls.append(member["key_id"]) or (
            ErrorUpstream(429, {"status": "RESOURCE_EXHAUSTED", "message": "too many requests"}, {"Retry-After": "75"})
            if member["key_id"] == "1" else Upstream()
        ),
    )
    assert response.status_code == 200 and calls == ["1", "2"]
    attempt = gw.traces()[0]["attempts"][0]
    assert attempt["status"] == "rate_limit"
    assert attempt["cooldown_until"] >= time.time() + 70


@pytest.mark.parametrize("first_limit, middle_limit", [(1024, 512), (1024, 1024), (1024, None), (None, 2048)])
def test_context_fallback_skips_ineligible_middle_member(inventory, first_limit, middle_limit):
    d, _, keys, _ = inventory
    keys['1']['model_metadata'] = {'alpha': {'context_window': first_limit}, 'beta': {'context_window': middle_limit}}
    keys['2']['model_metadata'] = {'beta': {'context_window': 4096}}
    gw.save_group(dict(name='coding-main', downstream_id='d', protocol='openai_chat', max_attempts=2,
        members=[{'vendor_id': 'v', 'key_id': '1', 'model': 'alpha'},
                 {'vendor_id': 'v', 'key_id': '1', 'model': 'beta'},
                 {'vendor_id': 'v', 'key_id': '2', 'model': 'beta'}]))
    calls = []
    def send(member, *args):
        calls.append((member['key_id'], member['model']))
        return ErrorUpstream(400, {'code': 'context_length_exceeded'}) if len(calls) == 1 else Upstream()
    response = run(d, send)
    assert calls == ([('1', 'alpha'), ('2', 'beta')] if first_limit else [('1', 'alpha')])
    assert response.status_code == (200 if first_limit else 400)
    assert not gw.cooldowns()


@pytest.mark.parametrize('requirement', ['image', 'tools'])
def test_context_fallback_preserves_capabilities_and_scope(inventory, requirement):
    d, _, keys, _ = inventory
    group()
    keys['1']['model_metadata'] = {'alpha': {'context_window': 1024, 'input_modalities': ['text', 'image'], 'supports_tools': True}}
    keys['2']['model_metadata'] = {'beta': {'context_window': 4096, 'input_modalities': ['text'], 'supports_tools': False}}
    body = {'model': 'coding-main', 'messages': [{'role': 'user', 'content': 'hello'}]}
    if requirement == 'image':
        body['messages'][0]['content'] = [{'type': 'image_url', 'image_url': {'url': 'data:image/png;base64,eA=='}}]
    else:
        body['tools'] = [{'type': 'function', 'function': {'name': 'lookup'}}]
    calls = []
    def send(member, *args):
        calls.append(member['key_id'])
        return ErrorUpstream(400, {'code': 'context_length_exceeded'})
    assert run(d, send, body=body).status_code == 400
    assert calls == ['1']
    keys['2']['model_metadata']['beta'].update(input_modalities=['text', 'image'], supports_tools=True)
    d['routes'] = d['routes'][:1]
    calls.clear()
    assert run(d, send, body=body).status_code == 400
    assert calls == ['1']


@pytest.mark.parametrize('failure', ['cancel', 'timeout', 'oversized'])
def test_error_body_is_bounded_and_does_not_swallow_cancellation(inventory, failure):
    from core.gateway_transport import GatewayCancelled
    d = inventory[0]; group(); calls = []
    chunks = {'cancel': [GatewayCancelled()], 'timeout': [TimeoutError()],
              'oversized': [b'x' * 65537, AssertionError('read past budget')]}[failure]
    source = Upstream(400, chunks=chunks)
    def send(member, *args):
        calls.append(member['key_id'])
        return source if len(calls) == 1 else Upstream()
    response = run(d, send)
    assert source.closed
    assert response.status_code == {'cancel': 499, 'timeout': 200, 'oversized': 400}[failure]
    assert calls == (['1', '2'] if failure == 'timeout' else ['1'])
    if failure != 'timeout':
        assert not gw.cooldowns()


def test_gateway_filters_explicit_image_requests_by_capability(inventory, monkeypatch):
    d, _, keys, _ = inventory
    group()
    keys['1']['model_metadata'] = {'alpha': {'input_modalities': ['text']}}
    keys['2']['model_metadata'] = {'beta': {'input_modalities': ['text']}}
    calls = []
    response = run(
        d,
        lambda member, *args: calls.append(member['key_id']) or Upstream(),
        model='coding-main',
        body={'model': 'coding-main', 'messages': [{'role': 'user', 'content': [{'type': 'image_url', 'image_url': {'url': 'data:image/png;base64,x'}}]}]},
    )
    assert response.status_code == 404
    assert calls == []

    # The grouped model itself has to use a member model with image support;
    # this keeps the assertion focused on capability filtering rather than the
    # group-name route lookup.
    keys['1']['model_metadata']['alpha'] = {'input_modalities': ['text', 'image']}
    gw.save_group({
        'name': 'vision-main', 'downstream_id': 'd', 'protocol': 'openai_chat',
        'members': [{'vendor_id': 'v', 'key_id': '1', 'model': 'alpha'}, {'vendor_id': 'v', 'key_id': '2', 'model': 'beta'}],
    })
    response = run(
        d,
        lambda member, *args: calls.append(member['key_id']) or Upstream(),
        model='vision-main',
    )
    assert response.status_code == 200
    assert calls == ['1']


def test_gateway_does_not_route_unknown_tool_capability(inventory):
    d, _, _, _ = inventory
    group()
    with app.test_request_context():
        response = gw.dispatch(
            d,
            {'model': 'coding-main', 'messages': [{'role': 'user', 'content': 'status'}],
             'tools': [{'type': 'function', 'function': {'name': 'status'}}]},
            'openai_chat', '', lambda *args: Upstream(), lambda *args: None,
        )
    assert response.status_code == 404


def test_scope_and_live_disabled(inventory):
    d, vendor, keys, _ = inventory; group()
    other = dict(d, id='other')
    assert gw.candidates(other, 'coding-main', 'openai_chat')[1] == []
    d['routes'] = d['routes'][:1]
    assert len(gw.candidates(d, 'coding-main', 'openai_chat')[1]) == 1
    keys['1']['enabled'] = False
    assert not gw.candidates(d, 'coding-main', 'openai_chat')[1]
    keys['1']['enabled'] = True; vendor['archived'] = True
    assert not gw.candidates(d, 'coding-main', 'openai_chat')[1]


@pytest.mark.parametrize("provider,fields", [
    ("codex", {"access_token": "oauth-codex-access", "refresh_token": "oauth-codex-refresh"}),
    ("claude", {"access_token": "oauth-claude-access", "refresh_token": "oauth-claude-refresh"}),
    ("gemini", {"access_token": "oauth-gemini-access", "refresh_token": "oauth-gemini-refresh"}),
])
def test_gateway_dispatch_never_uses_oauth_account_pool(inventory, monkeypatch, tmp_path, provider, fields):
    from core import accounts
    from core import data as core_data

    account_path = tmp_path / "accounts.json"
    monkeypatch.setattr(accounts, "ACCOUNTS_PATH", account_path)
    account = accounts.add_account({"provider": provider, "email": f"{provider}@example.test", **fields})["account"]
    original_store = core_data.load_kv_payload("accounts")

    def forbidden_account_lookup(*args, **kwargs):
        raise AssertionError("gateway dispatch must not consult the OAuth account pool")

    monkeypatch.setattr(accounts, "list_accounts", forbidden_account_lookup)
    monkeypatch.setattr(accounts, "get_account", forbidden_account_lookup)
    downstream_key, vendor, keys, _ = inventory
    group()
    calls = []

    # An OAuth login record alone must not materialize as a route or sender member.
    downstream_key["routes"] = []
    response = run(downstream_key, lambda member, *args: calls.append(member) or Upstream())
    assert response.status_code == 404
    assert calls == []
    assert gw.candidates(downstream_key, "coding-main", "openai_chat")[1] == []

    # Once an explicit API-key route is present, only that route is dispatched.
    downstream_key["routes"] = [{"vendor_id": "v", "key_id": "1", "models": ["alpha"]}]
    response = run(downstream_key, lambda member, *args: calls.append(member) or Upstream())
    assert response.status_code == 200
    assert len(calls) == 1
    assert calls[0]["key"]["api_key"] == keys["1"]["api_key"]
    assert calls[0]["key_id"] == "1"
    assert calls[0]["model"] == "alpha"
    member_json = json.dumps(calls[0])
    assert account["email"] not in member_json
    for token in fields.values():
        assert token not in member_json
    assert core_data.load_kv_payload("accounts") == original_store
    trace_json = json.dumps(gw.traces())
    for token in fields.values():
        assert token not in trace_json


def test_validation_and_protocol_scope(inventory):
    g = group()
    with pytest.raises(ValueError): gw.save_group(dict(g, name='alpha'))
    with pytest.raises(ValueError): gw.save_group(dict(g, name='other', members=[{'vendor_id':'v','key_id':'3','model':'alpha'}]))
    with pytest.raises(ValueError): gw.save_group(dict(g, max_attempts=100), g['id'])
    assert not gw.candidates(inventory[0], 'coding-main', 'openai_responses')[1]
    gw.save_group(dict(g, enabled=False), g['id'])


def test_client_model_is_independent_but_scope_bound(inventory):
    d, _, _, _ = inventory
    g = group(client_model='coding-fast/v1')
    assert gw.exposed_model(g) == 'coding-fast/v1'
    assert gw.candidates(d, 'coding-fast/v1', 'openai_chat')[0]['id'] == g['id']
    assert gw.candidates(d, 'coding-main', 'openai_chat')[1] == []
    assert all(item['model'] != 'coding-fast/v1' for item in gw.catalog()[0]['members'])
    with pytest.raises(ValueError):
        gw.save_group(dict(g, client_model='not valid'), g['id'])
    with pytest.raises(ValueError):
        gw.save_group(dict(g, name='second', client_model='coding-fast/v1'))
    assert not gw.candidates(inventory[0], 'coding-main', 'openai_chat')[1]


def test_round_robin_concurrent(inventory):
    g = group(); g = gw.save_group(dict(g, strategy='round_robin'), g['id'])
    members = gw.candidates(inventory[0], g['name'], g['protocol'])[1]
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        selected = list(pool.map(lambda _: gw.order_members(g, members, 'd', '')[0][0]['key_id'], range(100)))
    assert selected.count('1') == selected.count('2') == 50


def test_low_latency_dispatch_uses_member_samples_and_preserves_scope(inventory):
    d, _, _, store = inventory
    g = group(); gw.save_group(dict(g, strategy='low_latency'), g['id'])
    def attempt(kid, model, ms):
        return dict(key_id=kid, vendor_id='v', model=model, upstream_protocol=g['protocol'], status='success', elapsed_ms=ms)
    base = dict(group_id=g['id'], downstream_id='d', protocol=g['protocol'], stream=False)
    a, b = attempt('1', 'alpha', 90), attempt('2', 'beta', 12)
    # Newer but incomparable history must not outweigh these three samples.
    store['gateway_traces'] = [base | changes | {'attempts': [dict(a, elapsed_ms=0)]}
                               for changes in ({'group_id':'other'}, {'stream':True}, {'stream':None}, {'downstream_id':'other'}) for _ in range(5)]
    store['gateway_traces'] += [dict(base, attempts=[a, b]) for _ in range(3)]
    calls = []
    def send(member, *args):
        calls.append(member['key_id'])
        return Upstream()
    assert run(d, send).status_code == 200 and calls == ['2']
    s = gw.traces()[0]['selection']
    assert s['reason'] == 'latency_ranked' and s['samples'] == 3 and s['p50_ms'] == 12
    del d['routes'][1:]
    assert run(d, send).status_code == 200 and calls == ['2', '1']


def test_low_latency_explores_without_extra_upstream_calls(inventory):
    g = group(); gw.save_group(dict(g, strategy='low_latency'), g['id'])
    calls, reasons = [], []
    for _ in range(15):
        result = run(inventory[0], lambda m, *args: calls.append(m['key_id']) or Upstream())
        assert result.status_code == 200
        reasons.append(gw.traces()[0]['selection']['reason'])
    assert calls[:4] == ['1', '2', '1', '2'] and reasons[:4] == ['latency_cold'] * 4
    assert reasons[9] == reasons[14] == 'latency_explore' and calls[9] != calls[14]
    assert len(calls) == 15


def test_sticky_fallback_and_session_isolation(inventory):
    d = inventory[0]; g = group(); gw.save_group(dict(g, strategy='sticky'), g['id'])
    run(d, lambda m, *a: Upstream(503 if m['key_id'] == '1' else 200), session='session-A')
    inventory[3]['gateway_cooldowns'] = {}
    calls = []
    run(d, lambda m, *a: calls.append(m['key_id']) or Upstream(), session='session-A')
    run(d, lambda m, *a: calls.append(m['key_id']) or Upstream(), session='session-B')
    assert calls == ['2', '1']
    assert 'session-A' not in json.dumps(inventory[3])


def test_stream_disconnect_never_retries(inventory):
    d = inventory[0]; group(); calls = []
    source = Upstream(chunks=[b'data: {"choices":[{"delta":{"content":"first"}}]}\n\n', IOError('private secret')], headers={'Content-Type':'text/event-stream'})
    r = run(d, lambda m, *a: calls.append(m['key_id']) or source, stream=True)
    output = r.get_data()
    assert b'first' in output and b'gateway_stream_error' in output and b'private' not in output
    assert calls == ['1'] and source.closed
    assert gw.traces()[0]['status'] == 'interrupted'


def test_empty_stream_fallback_and_completion(inventory):
    d = inventory[0]; group(); calls = []
    empty = Upstream(chunks=[], headers={'Content-Type':'text/event-stream'})
    success = Upstream(chunks=[b'data: {"choices":[{"delta":{"content":"ok"}}]}\n\n', b'data: [DONE]\n\n'], headers={'Content-Type':'text/event-stream'})
    r = run(d, lambda m,*a: calls.append(m['key_id']) or (empty if m['key_id']=='1' else success), stream=True)
    assert b'[DONE]' in r.get_data()
    assert calls == ['1','2'] and gw.traces()[0]['status'] == 'success'


def test_heartbeat_only_stream_is_retried_before_client_bytes(inventory):
    d = inventory[0]; group(); calls = []
    empty = Upstream(chunks=[b": heartbeat\n\n", b"data: [DONE]\n\n"], headers={"Content-Type": "text/event-stream"})
    success = Upstream(chunks=[b'data: {"choices":[{"delta":{"content":"ok"}}]}\n\n', b'data: [DONE]\n\n'], headers={"Content-Type": "text/event-stream"})
    response = run(d, lambda member, *args: calls.append(member["key_id"]) or (empty if member["key_id"] == "1" else success), stream=True)
    assert response.status_code == 200 and b"ok" in response.get_data() and calls == ["1", "2"]
    assert gw.traces()[0]["status"] == "success"


@pytest.mark.parametrize('prefix', [
    [b': heartbeat\n\n'],
    [b'data: [DONE]\n\n'],
    [b'data: {"choices":[{"delta":{"role":"assistant"}}]}\n\n', b'data: [DONE]\n\n'],
    [b'da', b'ta: [DONE]\n\n'],
    [b'event: error\ndata: {"error":{"message":"private upstream"}}\n\n'],
])
def test_empty_or_failed_stream_prelude_is_never_delivered(inventory, prefix):
    d = inventory[0]; group(); calls = []
    sources = [Upstream(chunks=prefix, headers={'Content-Type': 'text/event-stream'}),
               Upstream(chunks=[b'data: {"choices":[{"delta":{"content":"backup"}}]}\n\n', b'data: [DONE]\n\n'],
                        headers={'Content-Type': 'text/event-stream'})]
    def send(member, *args):
        calls.append(member['key_id'])
        return sources[len(calls) - 1]
    response = run(d, send, stream=True)
    output = response.get_data()
    assert calls == ['1', '2'] and b'backup' in output
    assert b'private' not in output and b'heartbeat' not in output and b'role' not in output
    assert all(source.closed for source in sources)
    assert gw.traces()[0]['attempts'][0]['status'] in ('empty_stream', 'stream_error')


def test_stream_prelude_budget_commits_without_replay(inventory):
    d = inventory[0]; group(); calls = []
    chunks = [b':' + b' ' * 4093 + b'\n\n'] * 16
    chunks.append(b'data: [DONE]\n\n')
    source = Upstream(chunks=chunks, headers={'Content-Type': 'text/event-stream'})
    response = run(d, lambda member, *args: calls.append(member['key_id']) or source, stream=True)
    assert b'gateway_stream_error' in response.get_data()
    assert calls == ['1'] and source.closed
    assert gw.traces()[0]['status'] == 'truncated'


def test_context_constraint_survives_other_retryable_errors(inventory):
    d, _, keys, _ = inventory
    keys['1']['model_metadata'] = {'alpha': {'context_window': 1024}, 'beta': {'context_window': 4096}}
    keys['2']['model_metadata'] = {'alpha': {'context_window': 512}, 'beta': {'context_window': 8192}}
    gw.save_group(dict(name='coding-main', downstream_id='d', protocol='openai_chat', max_attempts=3,
        members=[{'vendor_id': 'v', 'key_id': kid, 'model': model}
                 for kid, model in [('1', 'alpha'), ('1', 'beta'), ('2', 'alpha'), ('2', 'beta')]]))
    calls = []
    def send(member, *args):
        calls.append((member['key_id'], member['model']))
        if len(calls) == 1:
            return ErrorUpstream(400, {'code': 'context_length_exceeded'})
        if len(calls) == 2:
            return ErrorUpstream(503, {'message': 'unavailable'})
        return Upstream()
    assert run(d, send).status_code == 200
    assert calls == [('1', 'alpha'), ('1', 'beta'), ('2', 'beta')]


@pytest.mark.parametrize('event', [
    {'choices': [{'delta': {'tool_calls': [{'id': 'call_1', 'function': {'name': 'lookup'}}]}}]},
    {'choices': [{'delta': {'function_call': {'name': 'lookup'}}}]},
    {'type': 'content_block_start', 'content_block': {'type': 'tool_use', 'id': 'call_1', 'name': 'lookup', 'input': {}}},
    {'type': 'response.output_item.added', 'item': {'type': 'function_call', 'call_id': 'call_1', 'name': 'lookup'}},
    {'candidates': [{'content': {'parts': [{'functionCall': {'name': 'lookup', 'args': {}}}]}}]},
])
def test_tool_call_commits_without_replay_but_incomplete_call_is_withheld(inventory, event):
    d = inventory[0]; group(); calls = []
    source = Upstream(chunks=[b'data: ' + json.dumps(event).encode() + b'\n\n', RuntimeError('interrupted')],
                      headers={'Content-Type': 'text/event-stream'})
    response = run(d, lambda member, *args: calls.append(member['key_id']) or source, stream=True)
    output = response.get_data()
    assert b'lookup' not in output and b'gateway_stream_error' in output
    assert calls == ['1'] and source.closed


def test_cancel_closes_and_records_once(inventory):
    d = inventory[0]; group()
    upstream = Upstream(chunks=[b'data: {"choices":[{"delta":{"content":"partial"}}]}\n\n', b'data: [DONE]\n\n'], headers={'Content-Type':'text/event-stream'})
    r = run(d, lambda *a: upstream, stream=True)
    next(iter(r.response)); r.close(); r.close()
    assert upstream.closed and len(gw.traces()) == 1 and gw.traces()[0]['status'] == 'cancelled'


def test_max_attempts_and_expiry(inventory):
    group(max_attempts=1); calls=[]
    r = run(inventory[0], lambda m,*a: calls.append(m) or Upstream(503))
    assert r.status_code == 503 and len(calls)==1
    for c in inventory[3]['gateway_cooldowns'].values(): c['until'] = 0
    assert gw.cooldowns() == {}


@pytest.mark.parametrize('protocol,path,auth', [('openai_chat','chat/completions','Authorization'), ('openai_responses','responses','Authorization'), ('anthropic_messages','messages','x-api-key')])
def test_public_api_auth_headers_protocol(inventory, monkeypatch, protocol, path, auth):
    g=group(); gw.save_group(dict(g, protocol=protocol), g['id'])
    calls=[]; closed=[]
    class Session:
        def __init__(self): self.headers = {}
        def mount(self, *args): pass
        def post(self, url, **kw):
            calls.append((url,kw))
            field = 'choices' if protocol=='openai_chat' else 'output' if protocol=='openai_responses' else 'content'
            return Upstream(chunks=[json.dumps({field:[{'text':'ok'}]}).encode()])
        def close(self): closed.append(True)
    import app as module
    monkeypatch.setattr(module.py_requests, 'Session', Session)
    monkeypatch.setattr(module, '_record_proxy_usage', lambda *a, **kw: None)
    monkeypatch.setattr(module, '_get_access_token', lambda: 'admin-secret')
    monkeypatch.setattr(module, 'is_read_only', lambda: False)
    client=app.test_client()
    assert client.post('/v1/'+path,json={'model':'coding-main'}).status_code==401
    r=client.post('/api/v1/'+path,json={'model':'coding-main'},headers={'Authorization':'Bearer downstream-secret','Cookie':'private-cookie', 'User-Agent':'curl/private-client-version', 'X-Client-Source':'web_chat'})
    assert r.status_code==200 and closed
    assert calls[0][0].endswith('/v1/'+path)
    assert calls[0][1]['json']['model']=='alpha'
    assert calls[0][1]['headers'][auth].endswith('private-1')
    assert 'downstream-secret' not in json.dumps(calls, default=str)
    assert 'Cookie' not in calls[0][1]['headers']
    trace, = gw.traces()
    assert (trace['id'], trace['client_source'], trace['client_tool']) == (r.headers['X-Request-ID'], 'public_api', 'curl')
    assert 'private-client-version' not in json.dumps(trace)
    assert client.get('/api/gateway').status_code==401
    monkeypatch.setattr(module, 'is_read_only', lambda: True)
    assert client.post('/v1/'+path,json={'model':'coding-main'},headers={'Authorization':'Bearer downstream-secret'}).status_code==403


def test_scan_handles_partial_frames_and_usage():
    scan=gw.StreamScan()
    scan.feed(b'data: {"type":"message_start","message":{"usage":{"input_tokens":3}}}\r\n\r\n')
    scan.feed(b'data: {"type":"message_delta","usage":{"output_tokens":4}}\n\ndata: {"type":"message_')
    scan.feed(b'stop"}\n\n')
    assert scan.done and scan.usage=={'input_tokens':3,'output_tokens':4}


def test_malformed_and_truncated_responses(inventory):
    d=inventory[0]; group(); calls=[]
    r=run(d,lambda m,*a: calls.append(m['key_id']) or Upstream(chunks=[b'{}'] if m['key_id']=='1' else None))
    assert r.status_code==200 and calls==['1','2']
    inventory[3]['gateway_cooldowns']={}
    r=run(d,lambda *a: Upstream(chunks=[b'data: {"choices":[{"delta":{"content":"partial"}}]}\n\n'],headers={'Content-Type':'text/event-stream'}),stream=True)
    assert b'gateway_stream_error' in r.get_data()
    assert gw.traces()[0]['status']=='truncated'


def test_deadline_prevents_next_attempt(inventory, monkeypatch):
    d=inventory[0]; group(timeout_seconds=5)
    clock=[100.0]; monkeypatch.setattr(gw.time,'monotonic',lambda:clock[0])
    calls=[]
    def send(m,*a):
        calls.append(m); clock[0]+=6; return Upstream(503)
    r=run(d,send)
    assert r.status_code==504 and len(calls)==1


def test_management_roundtrip_and_model_listing(inventory, monkeypatch):
    import app as module
    monkeypatch.setattr(module,'_get_access_token',lambda:'admin')
    monkeypatch.setattr(module,'is_read_only',lambda:False)
    monkeypatch.setattr(downstream,'list_models_for_downstream',lambda d:[])
    g=group(); client=app.test_client()
    models=client.get('/v1/models',headers={'Authorization':'Bearer downstream-secret'}).json
    assert [m['id'] for m in models['data']]==['coding-main']
    assert client.get('/api/gateway',headers={'X-AI-Switch-Token':'admin'}).json['groups'][0]['id']==g['id']
    assert client.put('/api/gateway/groups/'+g['id'],json=dict(g,strategy='round_robin'),headers={'X-AI-Switch-Token':'admin'}).status_code==200
    monkeypatch.setattr(module,'is_read_only',lambda:True)
    assert client.delete('/api/gateway/groups/'+g['id'],headers={'X-AI-Switch-Token':'admin'}).status_code==403
    monkeypatch.setattr(module,'is_read_only',lambda:False)
    assert client.delete('/api/gateway/groups/'+g['id'],headers={'X-AI-Switch-Token':'admin'}).status_code==200
    assert gw.groups()==[]


def test_trace_storage_failure_does_not_replay(inventory, monkeypatch):
    group(); calls=[]
    def fail_store(trace): raise OSError('disk full')
    monkeypatch.setattr(gw,'record_trace',fail_store)
    r=run(inventory[0],lambda m,*a: calls.append(m) or Upstream())
    assert r.status_code==200 and len(calls)==1


def test_fresh_failed_health_and_opt_out(inventory, monkeypatch):
    from core import health_checker, data
    d,_,keys,_=inventory; group()
    monkeypatch.setattr(health_checker,'get_all_health_status',lambda:{'v:1':{'healthy':False}})
    monkeypatch.setattr(data,'get_settings',lambda:{'health_check_enabled':True})
    assert [m['key_id'] for m in gw.candidates(d,'coding-main','openai_chat')[1]]==['2']
    keys['1']['skip_health_monitoring']=True
    assert len(gw.candidates(d,'coding-main','openai_chat')[1])==2
