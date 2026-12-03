"""Direct, opt-in downstream contracts for embeddings, search and prerecorded speech."""
from datetime import datetime, timezone
import json
import math
import time
from urllib.parse import urlsplit
import uuid

import requests
from flask import jsonify, request

from core import chat_av, gateway, gateway_budget as budget
from core.data import vendor_headers
from core.endpoints import EXTENSION_BUCKETS
from core.gateway_transport import RequestGuard, GuardedAdapter, GatewayCancelled
from core.providers import _openai_versioned_path

OPERATIONS = {'embeddings':'openai_embeddings', 'search':'tavily_search', 'listen':'deepgram_listen'}


def _model(value):
    if not isinstance(value,str) or not value.strip() or len(value)>200:
        raise ValueError('A model from the downstream inventory is required')
    return value


def prepare(op):
    if op=='listen':
        request.max_content_length=chat_av.LIMIT
        if request.mimetype!='audio/wav' or set(request.args)-{'model'} or len(request.args.getlist('model'))!=1:
            raise ValueError('Expected audio/wav and a single model parameter')
        model=_model(request.args['model']); raw=request.get_data(cache=False)
        chat_av.duration(raw)
        return model,dict(data=raw,params={'model':model}),None
    request.max_content_length=256*1024
    body=request.get_json(silent=True)
    if not isinstance(body,dict):
        raise ValueError('Expected JSON object')
    model=_model(body.get('model'))
    if op=='embeddings':
        texts=body.get('input'); items=texts if isinstance(texts,list) else [texts]
        dims=body.get('dimensions')
        if (body.keys()-{'model','input','encoding_format','dimensions'} or body.get('encoding_format','float')!='float'
                or not 1<=len(items)<=32 or not all(isinstance(s,str) and s.strip() for s in items)
                or sum(map(len,items))>64000 or ('dimensions' in body and (type(dims) is not int or not 1<=dims<=4096))):
            raise ValueError('Expected 1–32 texts, at most 64000 characters, float vectors and optional dimensions (1–4096)')
        return model,dict(json=dict(body,encoding_format='float')),(len(items),dims)
    query=body.get('query'); count=body.get('max_results',5)
    if (body.keys()-{'model','query','max_results'} or not isinstance(query,str) or not query.strip()
            or len(query)>1000 or type(count) is not int or not 1<=count<=10):
        raise ValueError('Expected a text query (up to 1000 characters) and 1–10 results')
    return model,dict(json=dict(query=query,max_results=count,search_depth='basic',include_usage=True)),count


def _number(value):
    return type(value) in (int,float) and math.isfinite(value)


def _reported(obj, wire, metric, *, integer=False):
    if obj is None or (isinstance(obj,dict) and wire not in obj):
        return {}
    v=obj[wire]
    if not _number(v) or v<0 or (integer and type(v) is not int):
        raise ValueError('Invalid usage')
    return {metric:v}


def decode(op, obj, model, expected):
    if not isinstance(obj,dict) or obj.get('error'):
        raise ValueError('Invalid upstream response')
    if op=='embeddings':
        count,dims=expected; rows=obj['data']; result={}
        if not isinstance(rows,list) or len(rows)!=count:
            raise ValueError('Invalid embedding batch')
        for row in rows:
            i=row['index']; vec=row['embedding']
            if (type(i) is not int or not 0<=i<count or i in result or not isinstance(vec,list) or not 1<=len(vec)<=4096
                    or (dims and len(vec)!=dims) or not all(_number(v) for v in vec)):
                raise ValueError('Invalid embedding vector')
            dims=len(vec); result[i]=dict(object='embedding',index=i,embedding=vec)
        usage=_reported(obj.get('usage'),'prompt_tokens','input_tokens',integer=True)
        totals=_reported(obj.get('usage'),'total_tokens','total_tokens',integer=True)
        wire={**({'prompt_tokens':usage['input_tokens']} if usage else {}),**totals}
        return dict(object='list',model=model,data=[result[i] for i in range(count)],usage=wire), usage|totals
    if op=='search':
        items=obj['results']; results=[]
        if not isinstance(items,list) or len(items)>expected:
            raise ValueError('Invalid result count')
        for item in items:
            row={key:item[key] for key in ('title','url','content')}
            if not all(isinstance(v,str) for v in row.values()):
                raise ValueError('Invalid search result')
            url=urlsplit(row['url'])
            if url.scheme not in ('https','http') or not url.hostname:
                raise ValueError('Invalid result URL')
            results.append(row)
        usage=_reported(obj.get('usage'),'credits','search_credits')
        return dict(model=model,results=results,usage=usage),usage
    channels=obj['results']['channels']
    if not isinstance(channels,list) or len(channels)!=1:
        raise ValueError('Expected one transcribed channel')
    text=channels[0]['alternatives'][0]['transcript']
    if not isinstance(text,str): raise ValueError('Expected transcript')
    usage=_reported(obj.get('metadata'),'duration','audio_seconds')
    return dict(model=model,text=text,usage=usage),usage


def dispatch(owner,op):
    protocol=OPERATIONS[op]; bucket=EXTENSION_BUCKETS[protocol]
    if bucket not in owner.get('endpoint_types',[]):
        return jsonify(error={'message':'Downstream key does not allow this operation'}),403
    try:
        model,args,expected=prepare(op)
    except ValueError as exc:
        return jsonify(error={'message':str(exc)}),400
    group,members=gateway.candidates(owner,model,protocol)
    if group or not members:
        return jsonify(error={'message':'No authorized direct route for this model and operation'}),404
    m=members[0]; v=m['vendor']; key=m['key']; root=str(v.get('proxy_target') or v.get('api_url') or '').rstrip('/')
    url=root+'/search' if op=='search' else _openai_versioned_path(root,op)
    headers=requests.structures.CaseInsensitiveDict(vendor_headers(v))
    for name in ('Host','Connection','Content-Length','Transfer-Encoding','Cookie','Authorization','Proxy-Authorization','x-api-key','x-goog-api-key'):
        headers.pop(name,None)
    headers.update({'Content-Type':'audio/wav' if op=='listen' else 'application/json','Accept':'application/json',
                    'Authorization':('Token ' if op=='listen' else 'Bearer ')+key['api_key']})
    try:
        budget.admit(budget.scopes(owner),True,None)
    except budget.Denied as exc:
        res=jsonify(error={'message':exc.code,'reset_at':exc.reset}); res.status_code=422 if exc.code=='budget_cost_unknown' else 429
        res.headers['X-Budget-Reset']=str(exc.reset)
        if res.status_code==429: res.headers['Retry-After']=str(max(1,exc.reset-int(time.time())))
        return res
    start=time.monotonic(); req_id=uuid.uuid4().hex
    attempt=dict(vendor_id=m['vendor_id'],vendor_name=v.get('name'),key_id=m['key_id'],model=model,upstream_protocol=protocol)
    trace=dict(id=req_id,at=datetime.now(timezone.utc).isoformat(),downstream_id=str(owner['id']),client_source='public_api',
               group_id=None,requested_model=model,protocol=protocol,stream=False,strategy='direct',attempts=[attempt])
    guard=RequestGuard(start+60,request.environ.get('werkzeug.socket')); status=502; reason='invalid_upstream_response'; result=None
    try:
        with requests.Session() as session:
            adapter=GuardedAdapter(guard)
            for scheme in ('https://','http://'): session.mount(scheme,adapter)
            with session.post(url,headers=headers,**args,timeout=guard.timeout(),allow_redirects=False,stream=True) as upstream:
                attempt['http_status']=upstream.status_code
                if upstream.status_code==200:
                    raw=bytearray()
                    for chunk in upstream.iter_content(16384):
                        guard.check()
                        if len(raw)+len(chunk)>4*1024*1024: raise ValueError('Oversized upstream response')
                        raw.extend(chunk)
                    result,usage=decode(op,json.loads(raw),model,expected)
                    status=200; trace.update(actual_model=model,estimated_cost=None); attempt['usage']=usage
                else:
                    reason='upstream_error'; status=upstream.status_code if 400<=upstream.status_code<600 else 502
    except (requests.Timeout,TimeoutError):
        reason='timeout'; status=504
    except (ValueError,OverflowError,RecursionError,TypeError,KeyError,IndexError,requests.RequestException,GatewayCancelled):
        if guard.reason in ('cancelled','timeout'):
            reason=guard.reason; status=499 if reason=='cancelled' else 504
    finally:
        guard.close()
    trace['status']='success' if status==200 else ('timeout' if status==504 else 'cancelled' if status==499 else 'failed')
    trace['elapsed_ms']=round((time.monotonic()-start)*1000)
    attempt.update(status=trace['status'],elapsed_ms=trace['elapsed_ms'])
    if status!=200:
        trace['error_class']=reason; result={'error':{'message':reason,'request_id':req_id}}
    try: gateway.record_trace(trace)
    except Exception: gateway.log.error('Could not persist extension trace %s',req_id)
    res=jsonify(result); res.status_code=status; res.headers['X-Request-ID']=req_id
    return res
