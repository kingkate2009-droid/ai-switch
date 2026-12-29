import pytest

from core import gateway as gw, gateway_policy as policy
from core.quality_benchmarks import select_cases, suite_id
from test_gateway import group, inventory, run, Upstream


def configured(strategy, **options):
    row = group()
    row['members'][0].update(options)
    return gw.save_group(dict(row, strategy=strategy), row['id'])


def test_cost_uses_same_workload_and_never_substitutes_generic_price(inventory, monkeypatch):
    d = inventory[0]
    configured('low_cost')
    prices = {'alpha': dict(input=2, output=2, known=True), 'beta': dict(input=.1, output=.1, known=False)}
    monkeypatch.setattr(policy, 'get_model_price', prices.__getitem__)
    calls = []
    def call():
        assert run(d, lambda m,*a: calls.append(m['model']) or Upstream()).status_code == 200
        return gw.traces()[0]['selection']
    assert call()['reason'] == 'policy_insufficient'
    call(); call()
    # The retained successful workload is 10 input + 5 output on average.
    choice = call()
    assert calls[-1] == 'alpha' and choice['estimated_usd'] == .00003 and choice['samples'] == 3
    call()  # periodic rotating first choice
    prices['beta'].update(known=True, input=0, output=0)
    assert call()['estimated_usd'] == 0 and calls[-1] == 'beta'
    for price in prices.values(): price['known'] = False
    assert call()['estimated_usd'] is None


def test_quality_requires_existing_matching_suite_and_transport(inventory):
    d, _, keys, _ = inventory
    configured('quality')
    n = len(select_cases('standard'))
    good = dict(status='completed', suite_id=suite_id('standard', 1), score=60, endpoint='openai_chat', total=n, completed=n)
    keys['1']['quality_scores'] = {'alpha': dict(good, score=98, suite_id='old')}
    keys['2']['quality_scores'] = {'beta': good}
    calls = []
    def check():
        assert run(d, lambda m,*a: calls.append(m['model']) or Upstream()).status_code == 200
        return gw.traces()[0]['selection']
    assert check()['score'] == 60 and calls[-1] == 'beta'
    good['endpoint'] = 'anthropic_messages'
    assert check()['reason'] == 'policy_insufficient'
    assert len(calls) == 2


def test_weighted_rotation_proportions_and_validation(inventory):
    g = configured('weighted', weight=3)
    calls = []
    for _ in range(12):
        assert run(inventory[0], lambda m,*a: calls.append(m['key_id']) or Upstream()).status_code == 200
    assert calls == ['1', '1', '1', '2'] * 3
    for field, bad in [('weight', 0), ('max_concurrent', False), ('max_concurrent', 257)]:
        with pytest.raises(ValueError):
            gw.save_group(dict(g, members=[dict(g['members'][0], **{field: bad})]), g['id'])


def test_stream_slot_held_until_close_and_skip_does_not_consume_attempt(inventory):
    g = configured('priority', max_concurrent=1)
    gw.save_group(dict(g, max_attempts=1), g['id'])
    d = inventory[0]; calls = []
    def send(member, *args):
        calls.append(member['key_id'])
        return Upstream(chunks=[b'data: {"choices":[{"delta":{"content":"ok"}}]}\n\n'], headers={'Content-Type':'text/event-stream'})
    pending = run(d, send, stream=True)
    try:
        assert run(d, lambda m,*a: calls.append(m['key_id']) or Upstream()).status_code == 200
        busy, used = gw.traces()[0]['attempts']
        assert busy['status'] == 'member_busy' and 'usage' not in busy and used['key_id'] == '2'
    finally:
        pending.close()
    assert run(d, lambda m,*a: calls.append(m['key_id']) or Upstream()).status_code == 200
    assert calls == ['1', '2', '1']
