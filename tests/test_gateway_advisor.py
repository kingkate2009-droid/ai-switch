import json
import time

import pytest

from core import gateway as gw, gateway_budget as budget
from core.gateway_transport import GatewayCancelled
from test_gateway import inventory, group, run, Upstream


def configure(**kwargs):
    g = group(**kwargs)
    g['members'][0]['advisor'] = True
    return gw.save_group(dict(g,strategy='ai_advisor'),g['id'])


def reply(index=1, confidence=.92):
    return Upstream(chunks=[json.dumps({'choices':[{'message':{'content':json.dumps(dict(index=index,confidence=confidence))}}],
        'usage':{'prompt_tokens':20,'completion_tokens':5}}).encode()])


def test_advisor_vs_priority_and_session(inventory,monkeypatch):
    d = inventory[0]; row = configure(); calls=[]
    monkeypatch.setattr('core.pricing.get_model_price',lambda m:dict(known=True,input=1,output=2))
    def send(m,p,ep,end):
        if p['messages'][0]['role']=='system':
            calls.append('decision')
            assert 'private text' not in json.dumps(p) and end-time.monotonic() <= 2
            summary = json.loads(p['messages'][1]['content'])
            return reply(index=int(summary['turns']>1))
        calls.append(m['model'])
        return Upstream(503) if len(p['messages'])>1 and m['model']=='alpha' else Upstream()
    def workload():
        for n in (1,3):
            body={'model':row['name'],'messages':[{'role':'user','content':'private text'}]*n}
            assert run(d,send,body=body,session=str(n)).status_code==200
    workload()
    assert calls == ['decision','alpha','decision','beta']
    t=gw.traces()[0]['advisor']; assert t['confidence']==.92 and t['cost']['estimated_usd']==.00003
    assert 'private text' not in json.dumps(t)
    assert run(d,send,session='3').status_code==200 and calls[-1]=='beta' and gw.traces()[0]['advisor']['reason']=='advisor_sticky'
    calls.clear(); gw.save_group(dict(row,strategy='priority'),row['id']); workload()
    assert calls==['alpha','alpha','beta']


@pytest.mark.parametrize('reason', ['advisor_timeout','advisor_invalid','advisor_low','cancelled'])
def test_failure_reverts_to_static_except_cancellation(inventory,reason):
    configure(max_attempts=2); calls=[]
    def send(m,p,*args):
        calls.append(m['model'])
        if len(calls)>1: return Upstream()
        if reason=='advisor_timeout': raise TimeoutError()
        if reason=='cancelled': raise GatewayCancelled()
        return reply(index=100 if reason=='advisor_invalid' else 1,confidence=.4)
    r=run(inventory[0],send)
    assert r.status_code==(499 if reason=='cancelled' else 200)
    assert calls==(['alpha'] if reason=='cancelled' else ['alpha','alpha'])
    assert gw.traces()[0]['advisor']['reason']==reason


def test_advisor_does_not_override_live_permission_or_budget(inventory,monkeypatch):
    d=inventory[0]; configure(); calls=[]
    d['daily_budget']={'requests':1,'usd':.0005}
    monkeypatch.setattr(gw,'_context_limit',lambda m:100)
    monkeypatch.setattr(budget,'get_model_price',lambda m:dict(known=True,input=1,output=1))
    def send(m,p,*args):
        calls.append(m['model'])
        if len(calls)==1:
            d['routes']=d['routes'][:1]
            return reply()
        return Upstream()
    assert run(d,send).status_code==200 and calls==['alpha','alpha']
    assert budget.snapshot()['usage']['downstream:d']==dict(requests=1,micro_usd=40)
    assert run(d,send).status_code==429 and len(calls)==2


def test_feature_and_attempt_caps_apply_before_advising(inventory,monkeypatch):
    d,_,keys,_=inventory; row=configure(max_attempts=1); calls=[]
    def send(m,p,*args): calls.append(m['model']); return Upstream()
    assert run(d,send).status_code==200 and calls==['alpha']
    gw.save_group(dict(row,max_attempts=3),row['id'])
    keys['2']['model_metadata']={'beta':{'input_modalities':['text','image']}}
    body={'model':row['name'],'messages':[{'role':'user','content':[{'type':'image_url','image_url':{'url':'data:image/png;base64,YQ=='}}]}]}
    assert run(d,send,body=body).status_code==200 and calls==['alpha','beta']
    assert not gw.traces()[0]['advisor']['sent']
