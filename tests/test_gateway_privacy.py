import json

import pytest

from core import gateway as gw, gateway_privacy
from test_gateway import inventory, group, Upstream, run


MAIL = 'contact+test@example.invalid'
PHONE = '+86 138-1234-5678'


def body(stream=False):
    return dict(model='coding-main', stream=stream, messages=[
        dict(role='system', content=MAIL), dict(role='user', content=PHONE)])


def test_mask_before_fallback_restore_once_and_keep_budget(inventory):
    group(mask_contacts=True, daily_budget={'requests': 1})
    d, _, _, store = inventory
    sent = []
    def send(member, payload, *args):
        sent.append(payload)
        if len(sent) == 1:
            return Upstream(429)
        a, b = [m['content'] for m in payload['messages']]
        msg = dict(content='回复：' + a, tool_calls=[dict(function=dict(arguments=json.dumps({'to': b}, ensure_ascii=False)))])
        return Upstream(chunks=[json.dumps(dict(choices=[dict(message=msg)])).encode()])
    original = body()
    response = run(d, send, body=original)
    reply = response.json['choices'][0]['message']
    assert reply['content'] == '回复：' + MAIL and PHONE in reply['tool_calls'][0]['function']['arguments']
    assert original == body() and gw.traces()[0]['masked_contacts'] == 2
    assert run(d, send, body=body()).status_code == 429 and len(sent) == 2
    assert all(text not in json.dumps([sent, store]) for text in (MAIL, PHONE))
    assert 'AIS' not in json.dumps(store)


def event(delta):
    return ('data: ' + json.dumps({'choices':[{'index':0,'delta':delta}]}, ensure_ascii=False) + '\r\n\r\n').encode()


def test_sse_interleaved_arguments_utf8_and_delta_boundaries(inventory):
    group(mask_contacts=True)
    def send(member, payload, *args):
        a, b = [m['content'] for m in payload['messages']]
        assert MAIL not in a and PHONE not in b
        def delta(content, arg):
            return event(dict(content=content, tool_calls=[dict(index=0,function=dict(arguments=arg))]))
        wire = delta('答'+a[:1], '{"t":"'+b[:9]) + delta(a[1:], b[9:]+'"}') + b'data: [DONE]\n\n'
        return Upstream(headers={'Content-Type': 'text/event-stream'}, chunks=[wire[i:i+1] for i in range(len(wire))])
    reply = run(inventory[0], send, body=body(True)).get_data(as_text=True)
    assert '⟦' not in reply and reply.endswith('data: [DONE]\n\n')
    parts = [json.loads(line[6:])['choices'][0]['delta'] for line in reply.splitlines() if line.startswith('data: {')]
    assert ''.join(d['content'] for d in parts) == '答'+MAIL
    assert json.loads(''.join(d['tool_calls'][0]['function']['arguments'] for d in parts)) == {'t': PHONE}
    assert gw.traces()[0]['status'] == 'success'


@pytest.mark.parametrize('stream', [True, False])
def test_restore_failure_never_replays_or_leaks(inventory, stream):
    group(mask_contacts=True)
    attempts = []
    def send(*args):
        if stream:
            r = Upstream(headers={'Content-Type':'text/event-stream'}, chunks=[event({'content':'⟦AIS'}), b'data: [DONE]\n\n'])
        else:
            r = Upstream(chunks=[json.dumps({'choices':[{'message':{'content':'⟦unknown⟧'}}]}).encode()])
        attempts.append(r)
        return r
    r = run(inventory[0], send, body=body(stream))
    content = r.get_data(as_text=True)
    assert ('gateway_stream_error' in content and '[DONE]' not in content) if stream else r.status_code == 502
    assert '⟦' not in content and len(attempts) == 1 and attempts[0].closed
    assert gw.traces()[0]['status'] != 'success'


def test_policy_rejects_invalid_input_and_internal_fault_before_dispatch(inventory, monkeypatch):
    with pytest.raises(ValueError):
        group(mask_contacts=True, allow_fusion=True)
    with pytest.raises(ValueError):
        group(mask_contacts='false')
    saved = group(mask_contacts=True)
    del saved['mask_contacts']
    assert gw.save_group(saved, saved['id'])['mask_contacts']
    def never(*args):
        pytest.fail('no upstream')
    invalid = body()
    invalid['messages'][0]['content'] = [{'type':'text', 'text':MAIL}]
    assert run(inventory[0], never, body=invalid)[1] == 400
    def fail(*args):
        raise RuntimeError(MAIL)
    monkeypatch.setattr(gateway_privacy.Mask, 'request', fail)
    r, status = run(inventory[0], never, body=body())
    assert status == 400 and MAIL not in r.get_data(as_text=True)
