"""Independent interpreters, one isolated SQLite database, no external services."""
from collections import Counter
import json
import subprocess
import sys
import time

from core import data, gateway as gw, gateway_state as state
from core.gateway_policy import reserve


WORKER = r'''
import json, sys, time
from core import gateway as gw, gateway_state, downstream
name = sys.argv[1]
members = [dict(vendor_id='v', key_id=k, model='m') for k in ('1', '2')]
downstream.get_downstream_key = lambda ident: dict(endpoint_types=['openai'],routes=[dict(m,models=['m']) for m in members])
gw.get_key = gw.get_vendor = lambda *args: {'id':'local'}
gw.effective_model_endpoints = lambda *args: ['openai_chat']
print('ready', flush=True)
assert input() == 'start'
gw.save_group(dict(name=name,downstream_id='d',members=members))
for i in range(7):
    ordered, _ = gw.order_members({'id':'shared', 'strategy':'round_robin'}, members, 'd', '')
    gw.record_trace({'id':f'{name}-{i}', 'member': ordered[0]['key_id']})
gw.cool(dict(members[0],model=name), 20, 'local')
gw.cool(members[1], 600 if name == 'worker0' else 10, name)
_, key = gw.order_members({'id':'shared','strategy':'sticky'}, members,'d','private-session')
gateway_state.remember(key, gw.identity(members[1]))
lease = gw.reserve(('shared','m'), 1, time.monotonic()+30)
print(json.dumps({'slot': lease is not None}), flush=True)
assert input() == 'finish'
if lease: lease()
'''


def test_three_workers_and_fresh_reader():
    workers = [subprocess.Popen([sys.executable, '-c', WORKER, f'worker{i}'], text=True,
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE) for i in range(3)]
    try:
        for w in workers:
            assert w.stdout.readline().strip() == 'ready'
        for w in workers:
            w.stdin.write('start\n'); w.stdin.flush()
        assert sum(json.loads(w.stdout.readline())['slot'] for w in workers) == 1
        for w in workers:
            w.stdin.write('finish\n'); w.stdin.flush()
        assert all(w.wait(timeout=15) == 0 for w in workers)
    finally:
        for w in workers:
            w.kill(); w.wait()
            w.stdin.close(); w.stdout.close()

    assert {g['name'] for g in gw.groups()} == {f'worker{i}' for i in range(3)}
    rows = gw.traces()
    assert len(rows) == len({r['id'] for r in rows}) == 21
    assert Counter(r['member'] for r in rows) == {'1':11, '2':10}
    members = [dict(vendor_id='v',key_id=k,model='m') for k in ('1','2')]
    assert gw.order_members({'id':'shared','strategy':'round_robin'},members,'d','')[0][0] == members[1]
    assert gw.order_members({'id':'shared','strategy':'sticky'},members,'d','private-session')[0][0] == members[1]
    assert gw.order_members({'id':'shared','strategy':'sticky'},members,'d','another-session')[0][0] == members[0]
    assert 'private-session' not in json.dumps(data.load_kv_payload('gateway_bindings'))
    locks = gw.cooldowns()
    assert len(locks) == 4 and locks[gw.identity(members[1])]['reason'] == 'worker0'
    assert data.load_kv_payload('gateway_slots') == {}


def test_abrupt_exit_rolls_back_trace_and_reclaims_lost_lease(monkeypatch):
    gw.record_trace({'id':'committed'})
    src = '''
import os,time
from core.data import edit_kv_payload
from core.gateway_policy import reserve
assert reserve(('g','m'), 1, time.monotonic()+10)
with edit_kv_payload('gateway_traces', []) as rows:
    rows.clear()
    os._exit(19)
'''
    assert subprocess.run([sys.executable,'-c',src],timeout=15).returncode == 19
    assert gw.traces() == [{'id':'committed'}]
    assert reserve(('g','m'),1,time.monotonic()+10) is None
    now = time.time(); monkeypatch.setattr(time,'time',lambda: now + 20)
    slot = reserve(('g','m'),1,time.monotonic()+10)
    assert slot is not None
    slot()


def test_recovery_expiries_and_trace_window(monkeypatch):
    key = ('group','downstream','hash')
    now = time.time(); monkeypatch.setattr(time,'time',lambda: now)
    state.remember(key, 'member')
    assert state.next_turn(('weighted','group')) == 0
    now += 1801
    assert state.binding(key) is None and state.next_turn(('weighted','group')) == 1
    now += 7*86400
    assert state.next_turn(('weighted','group')) == 0
    data.save_kv_payload('gateway_traces', [{'id':str(i)} for i in range(500)])
    gw.record_trace({'id':'new'})
    assert len(gw.traces()) == 500 and gw.traces()[-1]['id'] == '498'
