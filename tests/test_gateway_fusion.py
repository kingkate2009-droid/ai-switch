import json
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from app import app
from core import gateway as gw, gateway_budget as budget
from core.gateway_metrics import request_metrics
from test_gateway import inventory, group, Upstream


def request_body():
    return dict(model='coding-main', messages=[dict(role='user',content='List the red and blue markers.')],
                aiswitch_fusion=dict(answers=['alpha','beta'],summary='beta'))


def post(body, **kw):
    return app.test_client().post('/v1/chat/completions', json=body,headers={'Authorization':'Bearer downstream-secret'},**kw)


def mock_price(monkeypatch):
    price = lambda m: dict(known=True,input=1,output=2)
    monkeypatch.setattr('core.pricing.get_model_price',price)
    monkeypatch.setattr(budget,'get_model_price',price)
    monkeypatch.setattr(gw,'_context_limit',lambda m:40)


def test_parallel_pair_cost_effect_and_call_count(inventory,monkeypatch):
    group(allow_fusion=True); mock_price(monkeypatch)
    overlap = threading.Barrier(2); calls=[]
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            assert self.path == '/v1/chat/completions'
            obj = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            name = obj['model']; calls.append(name)
            assert self.headers['Authorization'] == ('Bearer private-1' if name=='alpha' else 'Bearer private-2')
            if len(obj['messages']) > 1:
                answers = json.loads(obj['messages'][-1]['content'])['candidate_drafts']
                assert answers==['red','blue']
                answer = ' '.join(answers)
            else:
                if len(calls)>1: overlap.wait(3)
                answer = 'red' if name=='alpha' else 'blue'
            self.send_response(200); self.send_header('Content-Type','application/json'); self.end_headers()
            self.wfile.write(json.dumps({'choices':[{'message':{'content':answer},'finish_reason':'stop'}],
                                        'usage':dict(prompt_tokens=10,completion_tokens=5)}).encode())
    server = ThreadingHTTPServer(('127.0.0.1',0),Handler)
    inventory[1]['api_url'] = f'http://127.0.0.1:{server.server_port}/v1'
    t = threading.Thread(target=server.serve_forever,daemon=True); t.start()
    try:
        req=request_body(); baseline=post({k:v for k,v in req.items() if k!='aiswitch_fusion'})
        assert baseline.status_code==200 and baseline.json['choices'][0]['message']['content']=='red'
        assert gw.traces()[0]['estimated_cost']==.00002 and calls==['alpha']
        r=post(req); assert r.status_code==200 and r.json['choices'][0]['message']['content']=='red blue'
        meta=r.json['aiswitch_fusion']; assert len(calls)==4 and meta['sent_calls']==meta['planned_calls']==3
        assert meta['successful_answers']==2 and meta['estimated_total_usd']==.00006
        trace=gw.traces()[0]; assert trace['id']==r.headers['X-Request-ID']==meta['request_id']
        assert len({a['id'] for a in trace['attempts']})==3 and trace['attempts'][-1]['stage']=='summary'
        assert 'markers' not in json.dumps(trace) and 'private-' not in json.dumps(trace)
        metrics=request_metrics([trace]); assert metrics['groups'][0]['fallbacks']==0
        assert metrics['vendors'][0]['samples']==3 and metrics['vendors'][0]['fallbacks']==0
    finally:
        server.shutdown(); server.server_close(); t.join(2)


def test_partial_failure_and_no_summary_if_all_failed(inventory,monkeypatch):
    group(allow_fusion=True); calls=[]
    def send(m,p,*args,**kw):
        calls.append(m['model']); return Upstream(503 if m['model']=='alpha' else 200)
    monkeypatch.setattr('app._gateway_send',send)
    r=post(request_body()); assert r.status_code==200 and len(calls)==3
    meta=r.json['aiswitch_fusion']; assert meta['successful_answers']==1 and meta['estimated_total_usd'] is None
    monkeypatch.setattr('app._gateway_send',lambda *a,**kw: Upstream(503))
    r=post(request_body()); assert r.status_code==502 and r.json['aiswitch_fusion']['sent_calls']==2
    assert gw.traces()[0]['attempts'][-1]['status']=='not_started'


def test_budget_per_child_and_summary_denial(inventory,monkeypatch):
    d=inventory[0]; d['daily_budget']={'requests':1}
    g=group(allow_fusion=True,daily_budget={'usd':.00014}); mock_price(monkeypatch)
    # Each send reserves 120 µUSD. Hold it until the concurrent sibling is denied.
    ready=threading.Event(); calls=[]; original=budget.admit
    def admit(*args):
        try: return original(*args)
        except budget.Denied:
            ready.set(); raise
    monkeypatch.setattr(budget,'admit',admit)
    def send(m,*args,**kwargs):
        calls.append(m['model']); assert ready.wait(3); return Upstream()
    monkeypatch.setattr('app._gateway_send',send)
    r=post(request_body()); assert r.status_code==200
    assert len(calls)==2 and r.json['aiswitch_fusion']['successful_answers']==1
    billed=budget.snapshot()['usage']; assert billed['group:'+g['id']]['micro_usd']==40
    assert billed['downstream:d']['requests']==1 and post(request_body()).status_code==429 and len(calls)==2
    d['daily_budget']={'requests':2}; gw.save_group(dict(g,daily_budget={'usd':.00016}),g['id'])
    ready.clear()
    r=post(request_body()); assert r.status_code==429 and r.headers['Retry-After']
    assert r.json['aiswitch_fusion']['sent_calls']==1 and gw.traces()[0]['attempts'][-1]['status']=='cost_budget'


@pytest.mark.parametrize('change',['opt_out','permission','protocol','capability','unknown_member','attempt_limit','tools','stream'])
def test_reject_before_upstream(inventory,monkeypatch,change):
    group(allow_fusion=change!='opt_out', max_attempts=2 if change=='attempt_limit' else 3)
    req=request_body(); calls=[]
    if change=='permission': inventory[0]['routes']=inventory[0]['routes'][:1]
    if change=='protocol': monkeypatch.setattr(gw,'effective_model_endpoints',lambda *a:['openai_responses'])
    if change=='capability': inventory[2]['2']['model_metadata']={'beta':{'output_modalities':['audio']}}
    if change=='unknown_member': req['aiswitch_fusion']['summary']='not-in-group'
    if change=='tools': req['tools']=[{'type':'function'}]
    if change=='stream': req['stream']=True
    monkeypatch.setattr('app._gateway_send',lambda *a,**kw:calls.append(1))
    assert post(req).status_code in (400,403) and not calls


@pytest.mark.parametrize('reason',['timeout','disconnect','revoked'])
def test_no_summary_after_interruption_or_revocation(inventory,monkeypatch,reason):
    group(allow_fusion=True); calls=[]; both=threading.Barrier(2)
    client,peer=socket.socketpair()
    def send(m,*args,shared_guard=None,**kw):
        calls.append(m['model']); both.wait(2)
        if m['model']=='beta':
            if reason=='timeout': raise TimeoutError()
            if reason=='disconnect': peer.shutdown(socket.SHUT_RDWR)
            else: inventory[0]['routes']=inventory[0]['routes'][:1]
        return Upstream()
    monkeypatch.setattr('app._gateway_send',send)
    try:
        r=post(request_body(),environ_overrides={'werkzeug.socket':client})
        assert r.status_code=={'disconnect':499,'timeout':504,'revoked':502}[reason] and len(calls)==2
        assert 'upstream_protocol' not in gw.traces()[0]['attempts'][-1]
    finally:
        client.close(); peer.close()


def test_disconnect_closes_both_inflight_upstreams(inventory):
    group(allow_fusion=True); client,peer=socket.socketpair()
    both=threading.Barrier(2,action=lambda:peer.shutdown(socket.SHUT_RDWR)); closed=[]
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body=json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            both.wait(3); self.connection.settimeout(3)
            if self.connection.recv(1)==b'': closed.append(body['model'])
    server=ThreadingHTTPServer(('127.0.0.1',0),Handler); server.daemon_threads=False
    inventory[1]['api_url']=f'http://127.0.0.1:{server.server_port}/v1'
    thread=threading.Thread(target=server.serve_forever,daemon=True); thread.start()
    try:
        r=post(request_body(),environ_overrides={'werkzeug.socket':client})
        assert r.status_code==499 and r.json['aiswitch_fusion']['sent_calls']==2
    finally:
        server.shutdown(); server.server_close(); thread.join(2); client.close(); peer.close()
    assert sorted(closed)==['alpha','beta'] and gw.traces()[0]['attempts'][-1]['status']=='not_started'
