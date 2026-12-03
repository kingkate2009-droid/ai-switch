import concurrent.futures
import subprocess
import sys
import time

from app import app
from core import gateway as gw, gateway_budget as budget
from test_gateway import inventory, group, run, Upstream


def test_request_limits_apply_to_group_direct_and_fallback(inventory):
    d = inventory[0]; d['daily_budget'] = {'requests': 2}
    g = group(daily_budget={'requests':1}); calls = []
    def send(m,*args):
        calls.append(m['model']); return Upstream(429 if len(calls)==1 else 200)
    assert run(d, send).status_code == 200 and calls == ['alpha','beta']
    blocked = run(d,send)
    assert blocked.status_code == 429 and int(blocked.headers['Retry-After']) > 0
    assert gw.traces()[0]['budget_scope'] == 'group:'+g['id']
    assert run(d,send,model='beta').status_code == 200
    assert run(d,send,model='beta').status_code == 429 and len(calls)==3
    usage = budget.snapshot()['usage']; assert usage['downstream:d']['requests'] == 2
    assert usage['group:'+g['id']]['requests'] == 1


def test_money_admission_then_settlement_and_missing_counts(inventory, monkeypatch):
    d = inventory[0]; group(); d['daily_budget'] = {'usd':.00015}
    # 50 input + 50 output maximum at rates 1/2 → reserve 150 micro-USD.
    monkeypatch.setattr(gw, '_context_limit',lambda m:50)
    monkeypatch.setattr(budget,'get_model_price',lambda m:dict(input=1,output=2,known=m=='beta'))
    calls=[]
    def send(m,*args):
        calls.append(m['model']); assert budget.snapshot()['usage']['downstream:d']['micro_usd'] == 150
        return Upstream()
    assert run(d,send).status_code == 200 and calls == ['beta']
    assert budget.snapshot()['usage']['downstream:d']['micro_usd'] == 20
    assert run(d,send).status_code == 429 and calls == ['beta']
    d['daily_budget']['usd'] = .00017
    assert run(d,lambda *args:Upstream(chunks=[b'{"choices":[{}]}'])).status_code == 200
    assert budget.snapshot()['usage']['downstream:d']['micro_usd'] == 170
    # Unknown isn't free; zero-priced models still need explicit live authorization.
    d['routes'] = d['routes'][:1]
    assert run(d,send).status_code == 422 and calls == ['beta']
    monkeypatch.setattr(budget,'get_model_price',lambda m:dict(input=0,output=0,known=True))
    assert run(d,lambda *args:Upstream()).status_code == 200


def test_stream_holds_reservation_and_incomplete_close_keeps_charge(inventory,monkeypatch):
    d = inventory[0]; group(daily_budget={'usd':.0001}); calls=[]
    monkeypatch.setattr(gw,'_context_limit',lambda m:50)
    monkeypatch.setattr(budget,'get_model_price',lambda m:dict(input=1,output=1,known=True))
    def send(*args):
        calls.append(1); return Upstream(chunks=[b'data: {"choices":[{"delta":{"content":"ok"}}]}\n\n'],headers={'Content-Type':'text/event-stream'})
    pending = run(d,send,stream=True)
    try:
        assert pending.status_code == 200 and run(d,send).status_code == 429
    finally:
        pending.close()
    assert run(d,send).status_code == 429 and calls == [1]


def test_two_workers_compete_for_usd_and_reset(monkeypatch):
    code = '''
from decimal import Decimal
from core import gateway_budget as b
ok=0
for i in range(10):
    try: b.admit({'downstream:d':{'requests':20}, 'group:g':{'usd':.000005}}, True, (1,[Decimal(1), Decimal(1)])); ok+=1
    except b.Denied: pass
print(ok)
'''
    with concurrent.futures.ThreadPoolExecutor(2) as pool:
        admitted = list(pool.map(lambda _: int(subprocess.check_output([sys.executable,'-c',code],timeout=15)), range(2)))
    assert sum(admitted) == 5
    snap = budget.snapshot(); assert snap['usage']['downstream:d']['requests'] == 5
    monkeypatch.setattr(time,'time',lambda:snap['reset_at'])
    assert budget.snapshot()['usage'] == {}
    budget.admit({'downstream:d':{'requests':1}},True,None)
    assert budget.snapshot()['usage']['downstream:d']['requests'] == 1


def test_admin_validation_and_public_media(inventory, monkeypatch):
    d = inventory[0]; client = app.test_client(); g = group()
    assert client.put('/api/downstream/d',json={'daily_budget':{'usd':-1}}).status_code == 400
    assert client.put('/api/gateway/groups/'+g['id'],json=dict(g,daily_budget={'requests':False})).status_code == 400
    d.update(daily_budget={'usd':0},endpoint_types=['image'])
    monkeypatch.setattr('core.downstream.resolve_route',lambda *a,**kw:{'vendor':{},'key':{}})
    r = client.post('/v1/images/generations',headers={'Authorization':'Bearer downstream-secret'},json={'model':'alpha'})
    assert r.status_code == 422 and r.json['error']['type'] == 'budget_cost_unknown'


def test_budget_management_and_direct_api():
    client = app.test_client()
    response = client.post('/api/downstream',json={'name':'budget-test','daily_budget':{'requests':0},'auto_update':False})
    assert response.status_code == 201
    key = response.json['id']
    assert client.get('/api/downstream/'+key).json['daily_budget'] == {'requests':0}
    saved = client.put('/api/downstream/'+key,json={'daily_budget':{'usd':1.25},'rebuild':False})
    assert saved.status_code == 200 and saved.json['daily_budget'] == {'usd':1.25} and 'api_key' not in saved.json
    state = client.get('/api/gateway').json
    assert state['catalog'][0]['daily_budget'] == {'usd':1.25} and state['budgets']['reset_at'] > time.time()
    assert gw.export_config()['downstream_keys'][0]['daily_budget'] == {'usd':1.25}
