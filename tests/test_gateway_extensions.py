import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from app import app
from core import data, downstream, endpoints, gateway, health_checker
from core.gateway_extensions import decode
from test_chat_av import wav


@pytest.mark.parametrize('op,protocol,mid', [('embeddings','openai_embeddings','text-embedding-3-small'),
    ('search','tavily_search','tavily-basic'),('listen','deepgram_listen','nova-3')])
def test_persisted_extension_contract_and_denials(op,protocol,mid):
    calls=[]; replies={
        'embeddings':{'data':[{'index':1,'embedding':[0,1]},{'index':0,'embedding':[1,0]}],'usage':{'prompt_tokens':4,'total_tokens':4}},
        'search':{'results':[{'title':'title','url':'https://example.invalid/result','content':'private snippet','raw_content':'more'}],'usage':{'credits':1}},
        'listen':{'metadata':{'duration':1.25},'results':{'channels':[{'alternatives':[{'transcript':'private transcript','words':[]}]}]}}}
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            raw=self.rfile.read(int(self.headers['Content-Length']))
            calls.append((self.path,self.headers,raw)); self.send_response(200); self.end_headers()
            self.wfile.write(json.dumps(replies[op]).encode())
    server=ThreadingHTTPServer(('127.0.0.1',0),Handler); thread=threading.Thread(target=server.serve_forever,daemon=True); thread.start()
    try:
        bucket=endpoints.EXTENSION_BUCKETS[protocol]
        v=data.add_vendor('Fixture','custom',f'http://127.0.0.1:{server.server_port}',endpoint_type=protocol,headers={'X-Account':'local-fixture','Authorization':'not-this-one'})
        k=data.add_key(v['id'],'Test','fixture-upstream-secret')
        data.update_key_data(v['id'],k['id'],models=[mid],model_aliases={mid:'pretty-label'},models_manual=True)
        d=downstream.create_downstream_key('Fixture downstream',endpoint_types=[bucket],selected_models=[mid])
        assert downstream.get_downstream_key(d['id'])['routes'][0]['endpoint_type']==bucket
        assert not endpoints.selected_model_endpoint(v,data.get_key(v['id'],k['id']),mid,'opencode')
        cap=endpoints.model_capability_record(v,k,mid)
        assert cap['modality']==bucket and cap['features'][bucket]['supported'] and cap['evidence']['status']=='declared'
        assert health_checker.check_key_health(v['id'],k['id'])['skipped'] and calls==[]
        client=app.test_client(); headers={'Authorization':'Bearer '+d['api_key']}
        def post(auth=headers):
            if op=='listen': return client.post('/api/v1/listen?model='+mid,headers=auth,data=wav(),content_type='audio/wav')
            return client.post('/v1/'+op,headers=auth,json={'model':mid,**({'query':'private query','max_results':2} if op=='search' else {'input':['private input','second'],'dimensions':2})})
        assert post({}).status_code==401 and not calls
        r=post(); assert r.status_code==200 and len(calls)==1
        path,up,raw=calls[0]; assert up['X-Account']=='local-fixture' and up['Authorization']==('Token ' if op=='listen' else 'Bearer ')+'fixture-upstream-secret'
        if op=='embeddings':
            assert path=='/v1/embeddings' and json.loads(raw)==dict(model=mid,input=['private input','second'],dimensions=2,encoding_format='float')
            assert [x['embedding'] for x in r.json['data']]==[[1,0],[0,1]] and r.json['usage']==replies[op]['usage']
        elif op=='search':
            assert path=='/search' and json.loads(raw)==dict(query='private query',max_results=2,include_usage=True,search_depth='basic')
            assert r.json['results']==[{k:v for k,v in replies[op]['results'][0].items() if k!='raw_content'}] and r.json['usage']=={'search_credits':1}
        else:
            assert path=='/v1/listen?model=nova-3' and raw==wav() and up['Content-Type']=='audio/wav'
            assert r.json==dict(model=mid,text='private transcript',usage={'audio_seconds':1.25})
        trace=gateway.traces()[0]; assert trace['id']==r.headers['X-Request-ID'] and trace['actual_model']==mid
        assert trace['attempts'][0]['usage']==({'input_tokens':4,'total_tokens':4} if op=='embeddings' else r.json['usage'])
        assert 'private' not in json.dumps(trace) and d['api_key'] not in json.dumps(trace)
        downstream.update_downstream_key(d['id'],daily_budget={'usd':10},rebuild=False)
        assert post().status_code==422
        downstream.update_downstream_key(d['id'],daily_budget={},endpoint_types=['openai'],rebuild=False)
        assert post().status_code==403 and len(calls)==1
        downstream.update_downstream_key(d['id'],endpoint_types=[bucket],rebuild=False)
        data.update_key_data(v['id'],k['id'],endpoint_capabilities={mid:dict(mode='manual',selected=[])})
        assert post().status_code==404 and len(calls)==1
    finally:
        server.shutdown(); server.server_close(); thread.join(2)


@pytest.mark.parametrize('op,obj,expected',[('embeddings',{'data':[{'index':0,'embedding':[0]},{'index':0,'embedding':[0]}]},(2,1)),
    ('embeddings',{'data':[{'index':0,'embedding':[float('nan')]}]},(1,None)),
    ('search',{'results':[{'url':'file:///untrusted','title':'','content':''}]},1),
    ('listen',{'results':{'channels':[]}},None)])
def test_reject_incompatible_results(op,obj,expected):
    with pytest.raises(ValueError): decode(op,obj,'model',expected)


def test_separate_explicit_contract_on_shared_origin():
    origin='https://fixture.invalid/v1'
    chat=data.add_vendor('Chat','custom',origin)
    embed=data.add_vendor('Embed','custom',origin,'openai_embeddings')
    assert chat['id']!=embed['id']
    assert data.add_vendor('Embed again','custom',origin,'openai_embeddings')['id']==embed['id']
    data.batch_import_entries([dict(api_url=origin,api_key='fixture-search',endpoint_type='tavily_search')])
    assert {v['endpoint_type'] for v in data.get_vendors()}=={'openai','openai_embeddings','tavily_search'}
