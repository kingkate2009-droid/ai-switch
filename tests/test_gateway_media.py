import concurrent.futures
import json
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from app import app
from core import gateway as gw, gateway_media as media, gateway_budget as budget
from test_gateway import inventory


def setup(inventory, patch, protocol='openai_videos', cancel=True):
    d,v,keys,_ = inventory
    d.update(api_key='downstream-secret',endpoint_types=[gw.MEDIA_PROTOCOLS[protocol]])
    patch.setattr(gw,'effective_model_endpoints',lambda *a:[protocol])
    for k in keys.values():
        k['model_metadata']={m:dict(input_modalities=['text'],output_modalities=[gw.MEDIA_PROTOCOLS[protocol]]) for m in k['models']}
    return gw.save_group(dict(name='coding-main',downstream_id='d',protocol=protocol, members=[dict(vendor_id='v',key_id=str(i),model=m,video_cancel=cancel)
                 for i,m in [(1,'alpha'),(2,'beta')]]))


def create(path='videos',idem='unique',**kw):
    body=dict(model='coding-main', **({'input':'sample'} if path=='audio/speech' else {'prompt':'sample'})); body.update(kw)
    return app.test_client().post('/v1/'+path,json=body,headers={'Authorization':'Bearer downstream-secret','Idempotency-Key':idem})


def follow(job,action='',prefix='/v1'):
    c=app.test_client(); method=c.post if action=='cancel' else c.get
    return method(f'{prefix}/videos/{job}'+('/'+action if action else ''),headers={'Authorization':'Bearer downstream-secret'})


def test_loopback_rejection_binding_replay_and_cancel(inventory,monkeypatch):
    g=setup(inventory,monkeypatch); d,v,keys,_=inventory; calls=[]
    class Handler(BaseHTTPRequestHandler):
        def respond(self):
            auth=self.headers['Authorization']; raw=self.rfile.read(int(self.headers.get('Content-Length',0)))
            calls.append((self.command,self.path,auth,json.loads(raw) if raw else None))
            assert not self.headers.get('Idempotency-Key')
            code=200; mime='application/json'
            if auth=='Bearer private-1': code=429; obj={'error':{'task_created':False}}
            elif self.path.endswith('content'): obj=b'fixture-video-content'; mime='video/mp4'
            else: obj=dict(status='queued' if self.path=='/v1/videos' else 'cancelled' if self.path.endswith('/cancel') else 'completed',id='provider-job')
            self.send_response(code); self.send_header('Content-Type',mime); self.end_headers()
            self.wfile.write(obj if isinstance(obj,bytes) else json.dumps(obj).encode())
        do_POST=do_GET=respond
    server=ThreadingHTTPServer(('127.0.0.1',0),Handler); t=threading.Thread(target=server.serve_forever,daemon=True); t.start()
    try:
        v['api_url']=f'http://127.0.0.1:{server.server_port}/v1'
        d['daily_budget']={'requests':1}
        r=create(); assert r.status_code==200 and r.json['status']=='queued'
        job=r.json['id']; assert job!='provider-job' and len(job)==32 and job==r.headers['X-Request-ID']
        assert [c[-1]['model'] for c in calls]==['alpha','beta']
        assert [a['status'] for a in gw.traces()[0]['attempts']]==['explicitly_not_created','success']
        assert budget.snapshot()['usage']['downstream:d']['requests']==1
        gw.save_group(dict(g,members=g['members'][::-1]),g['id'])
        replay=create(); assert replay.json==r.json and replay.headers['Idempotency-Replayed']=='true'
        assert create(prompt='changed').status_code==409 and len(calls)==2
        assert follow(job).json['status']=='completed'
        assert follow(job,'content',prefix='/api/v1').data==b'fixture-video-content'
        assert follow(job,'cancel').json['status']=='cancelled'
        assert [(p,a) for _,p,a,_ in calls[2:]]==[('/v1/videos/provider-job'+suffix,'Bearer private-2') for suffix in ('','/content','/cancel')]
        assert create(idem='another').status_code==429
        keys['2']['api_key']='different'; assert follow(job).status_code==403
        keys['2']['api_key']='private-2'; d['routes']=d['routes'][:1]
        assert follow(job,'cancel').status_code==403 and len(calls)==5
    finally:
        server.shutdown(); server.server_close(); t.join(2)


@pytest.mark.parametrize('failure',['timeout','503','ambiguous_429','malformed_success','redirect'])
def test_concurrent_or_ambiguous_create_never_replayed(inventory,monkeypatch,failure):
    setup(inventory,monkeypatch); entered=threading.Event(); resume=threading.Event(); calls=[]
    def upstream(*args):
        calls.append(1); entered.set(); assert resume.wait(3)
        if failure=='timeout': raise TimeoutError()
        return {'503':503,'ambiguous_429':429,'malformed_success':200,'redirect':307}[failure], 'application/json', b'{}'
    monkeypatch.setattr(media,'request_upstream',upstream)
    with concurrent.futures.ThreadPoolExecutor(1) as pool:
        future=pool.submit(create); assert entered.wait(2)
        try: assert create().status_code==409
        finally: resume.set()
        assert future.result().status_code==502
    assert create().json['error']['message']=='creation_unconfirmed' and calls==[1]


@pytest.mark.parametrize('protocol,path,mime,raw', [('openai_images','images/generations','application/json',b'{"data":[{"b64_json":"YQ=="}]}'),
    ('openai_audio','audio/speech','audio/mpeg',b'audio-result')])
def test_single_result_replayed_and_budget_fail_closed(inventory,monkeypatch,protocol,path,mime,raw):
    setup(inventory,monkeypatch,protocol); calls=[]
    monkeypatch.setattr(media,'request_upstream',lambda m,*a:calls.append(m['model']) or (200,mime,raw))
    r=create(path); replay=create(path); assert r.status_code==200 and r.data==replay.data and r.mimetype==mime
    inventory[0]['daily_budget']={'usd':1}
    assert create(path,idem='new').status_code==422 and calls==['alpha']


def test_cancel_requires_explicit_contract_and_owner(inventory,monkeypatch):
    setup(inventory,monkeypatch,cancel=False); calls=[]
    monkeypatch.setattr(media,'request_upstream',lambda *a:calls.append(1) or (201,'application/json',b'{"id":"remote","status":"queued"}'))
    assert create(idem='').status_code==400
    job=create().json['id']; assert follow(job,'cancel').status_code==405 and len(calls)==1
    inventory[0]['api_key']='reissued'; assert follow(job).status_code==404 and len(calls)==1


def test_receipt_survives_worker_exit():
    script="from core import media_jobs as j; row,new=j.claim('owner','token','fingerprint'); print(row['id'],int(new))"
    with concurrent.futures.ThreadPoolExecutor(2) as pool:
        results=list(pool.map(lambda _:subprocess.check_output([sys.executable,'-c',script],text=True,timeout=10).split(),range(2)))
    assert results[0][0]==results[1][0] and sorted(r[1] for r in results)==['0','1']
    row,new=media.media_jobs.claim('owner','token','fingerprint')
    assert not new and row['state']=='pending'
