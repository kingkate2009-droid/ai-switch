"""Conservative create/follow-up contract for OpenAI-compatible media groups."""
import base64
import hashlib
import json
import re
import time
from datetime import datetime, timezone

import requests
from flask import Response, jsonify

from core import downstream, gateway as gw, gateway_budget as budget, media_jobs
from core.data import vendor_headers
from core.gateway_transport import RequestGuard, GuardedAdapter
from core.providers import _openai_versioned_path, wire_path

PATHS = {'images/generations':'openai_images','videos':'openai_videos','audio/speech':'openai_audio'}
LIMIT = media_jobs.MAX_RESULT
VIDEO_ID = re.compile(r'[A-Za-z0-9_-]{1,200}')
STATES = {'queued','in_progress','completed','failed','cancelled','canceled','cancelling'}


def digest(*items):
    return hashlib.sha256(json.dumps(items,sort_keys=True,separators=(',',':'),allow_nan=False).encode()).hexdigest()


def owner_id(d):
    return digest(d['id'], d['api_key'])


def base(member):
    return member['vendor'].get('proxy_target') or member['vendor'].get('api_url') or ''


def binding(group, member):
    return dict(group_id=group['id'],alias=gw.exposed_model(group),protocol=group['protocol'], member=gw.identity(member),
                upstream=digest(base(member), member['key']['api_key'], vendor_headers(member['vendor'])),
                cancel=member.get('video_cancel') is True)


def current(owner, alias, protocol):
    d = downstream.get_downstream_key(owner['id'],include_secret=True)
    if not d or owner_id(d) != owner_id(owner):
        return None,None,[]
    g, members = gw.candidates(d,alias,protocol)
    if not g or g.get('invalid_reason') or g.get('strategy') != 'priority':
        return d,None,[]
    return d,g,members


def bound_member(owner, ref):
    _,g,members = current(owner,ref['alias'],ref['protocol'])
    if g and g['id']==ref['group_id']:
        for m in members:
            if gw.identity(m)==ref['member'] and binding(g,m)['upstream']==ref['upstream']:
                return m


def request_upstream(member, method, path, payload, deadline, client_socket, limit):
    root = base(member)
    url = _openai_versioned_path(root,wire_path(root,path))
    headers = {k:v for k,v in vendor_headers(member['vendor']).items() if k.lower() not in
               ('host','content-length','authorization','x-api-key','x-goog-api-key','connection','transfer-encoding','idempotency-key')}
    headers['Authorization'] = 'Bearer ' + member['key']['api_key']
    guard = RequestGuard(deadline,client_socket)
    try:
        with requests.Session() as session:
            adapter = GuardedAdapter(guard)
            for scheme in ('http://','https://'):
                session.mount(scheme,adapter)
            guard.check()
            with session.request(method,url,headers=headers,json=payload,stream=True,allow_redirects=False,timeout=guard.timeout()) as r:
                raw = bytearray()
                for chunk in r.iter_content(16384):
                    guard.check()
                    if len(raw)+len(chunk)>limit:
                        raise ValueError('Oversized media response')
                    raw.extend(chunk)
                return r.status_code,r.headers.get('Content-Type','').partition(';')[0].lower(),bytes(raw)
    finally:
        guard.close()


def error(message, status):
    return jsonify(error={'message':message,'type':'media_gateway_error'}),status


def video_json(raw, job, expected=None):
    obj = json.loads(raw); remote = obj['id']; state = obj['status']
    if not isinstance(remote,str) or not VIDEO_ID.fullmatch(remote) or state not in STATES or (expected and remote!=expected):
        raise ValueError('Invalid video task')
    return remote,json.dumps(dict(id=job,object='video',status=state)).encode()


def not_created(status, mime, raw):
    if status not in (400,404,405,422,429) or mime != 'application/json':
        return False
    try:
        obj = json.loads(raw)
        return isinstance(obj,dict) and not obj.get('id') and isinstance(obj.get('error'),dict) and obj['error'].get('task_created') is False
    except ValueError:
        return False


def create(owner, group, path, body, idem, sock):
    protocol = PATHS.get(path)
    if not protocol or group['protocol']!=protocol:
        return error('Media group does not support this operation',400)
    if not re.fullmatch(r'[A-Za-z0-9_.:-]{1,128}',idem or ''):
        return error('Media group creation requires Idempotency-Key (1–128 ASCII characters)',400)
    prompt = body.get('input' if protocol=='openai_audio' else 'prompt')
    if not isinstance(prompt,str) or not prompt.strip() or len(prompt)>64000 or body.get('stream') or body.get('n',1)!=1:
        return error('Expected one non-streaming text-to-media generation',400)
    alias = gw.exposed_model(group)
    try:
        fingerprint = digest(path,body)
    except (ValueError,TypeError):
        return error('Invalid JSON value',400)
    owner_key = owner_id(owner)
    try:
        row,new = media_jobs.claim(owner_key,digest(owner_key,idem),fingerprint)
    except media_jobs.ReceiptsFull:
        return error('Media receipt storage full',503)
    job = row['id']
    if not new:
        if row['fingerprint']!=fingerprint:
            return error('Idempotency-Key already used for another request',409)
        if row['state']=='pending':
            return error('Media creation in progress or unconfirmed; do not resubmit',409)
        if row['state']=='done' and not bound_member(owner,json.loads(row['binding'])):
            return error('Original member unavailable',403)
        return Response(row['result'],status=row['status'],content_type=row['mime'],headers={'X-Request-ID':job,'Idempotency-Replayed':'true'})
    start = time.monotonic(); deadline = start + group['timeout_seconds']
    attempts = []; sent = 0; ref = None; status = 503; reason = 'no_eligible_route'; state = 'rejected'; mime='application/json'
    trace = dict(id=job,at=datetime.now(timezone.utc).isoformat(),client_source='public_api',group_id=group['id'],group_name=group['name'],
                 downstream_id=str(owner['id']),requested_model=alias,protocol=protocol,strategy='priority',stream=False,attempts=attempts)
    reset = None
    for selected in group['members']:
        if sent >= group['max_attempts'] or time.monotonic()>=deadline:
            break
        d,g,members = current(owner,alias,protocol)
        if g!=group:
            reason='configuration_changed'; break
        member = next((m for m in members if gw.identity(m)==gw.identity(selected)),None)
        if not member or gw.identity(member) in gw.cooldowns():
            continue
        cap = gw.model_capability_record(member['vendor'],member['key'],member['model'])
        output = cap['outputs'][gw.MEDIA_PROTOCOLS[protocol]]
        if cap['inputs']['text']['source']=='metadata' and not cap['inputs']['text']['supported']:
            continue
        if (output['source']=='metadata' and not output['supported']) or (protocol=='openai_audio' and (output != {'source':'metadata','supported':True} or cap['inputs']['text'] != {'source':'metadata','supported':True})):
            continue
        release = gw.reserve((g['id'],gw.identity(member)),member.get('max_concurrent',0),deadline)
        if not release:
            continue
        a = {k:member[k] for k in ('vendor_id','key_id','model')}; tick=time.monotonic()
        try:
            budget.admit(budget.scopes(d,g),sent==0,None)
            a.update(upstream_protocol=protocol,vendor_name=member['vendor'].get('name')); attempts.append(a); sent+=1
            code,content_type,raw = request_upstream(member,'POST',path,dict(body,model=member['model']),deadline,sock,LIMIT)
            a['http_status']=code
            if not_created(code,content_type,raw):
                a['status']=reason='explicitly_not_created'; continue
            if code not in ((200,201,202) if protocol=='openai_videos' else (200,201)):
                raise ValueError('Unconfirmed')
            ref=binding(g,member)
            if protocol=='openai_videos':
                ref['remote'],result=video_json(raw,job)
            elif protocol=='openai_images':
                images=json.loads(raw)['data']
                if not isinstance(images,list) or len(images)!=1 or not isinstance(images[0],dict):
                    raise ValueError('Missing image')
                img=images[0]; url=img.get('url'); encoded=img.get('b64_json')
                if isinstance(url,str) and url.startswith(('https://','http://')):
                    img={'url':url}
                elif isinstance(encoded,str) and base64.b64decode(encoded,validate=True):
                    img={'b64_json':encoded}
                else:
                    raise ValueError('Invalid image')
                result=json.dumps({'data':[img]}).encode()
            elif raw and content_type in ('audio/wav','audio/mpeg','audio/ogg','audio/flac','audio/aac','audio/opus','audio/pcm'):
                result=raw; mime=content_type
            else:
                raise ValueError('Invalid speech result')
            a['status']='success'; trace.update(actual_model=member['model'],estimated_cost=None)
            state='done'; status=code; break
        except budget.Denied as exc:
            reason=exc.code; reset=exc.reset; status=422 if reason=='budget_cost_unknown' else 429; break
        except Exception:
            a['status']=reason='creation_unconfirmed'; state='unknown'; status=502; break
        finally:
            a['elapsed_ms']=round((time.monotonic()-tick)*1000); release()
    if state!='done':
        result=json.dumps({'error':{'message':reason,'request_id':job}, **({'reset_at':reset} if reset else {})}).encode()
        trace['error_class']=reason
    media_jobs.finish(job,state,status,mime,result,ref)
    trace.update(status='success' if state=='done' else 'failed',elapsed_ms=round((time.monotonic()-start)*1000))
    try:
        gw.record_trace(trace)
    except Exception:
        gw.log.error('Could not persist media trace %s',job)
    res=Response(result,status=status,content_type=mime,headers={'X-Request-ID':job})
    if reset:
        res.headers['X-Budget-Reset']=str(reset)
        if status==429: res.headers['Retry-After']=str(max(1,reset-int(time.time())))
    return res


def follow(owner, job, action, sock):
    ref=media_jobs.lookup(job,owner_id(owner))
    if not ref or ref['protocol']!='openai_videos':
        return error('Video task not found',404)
    member=bound_member(owner,ref)
    if not member:
        return error('Original member unavailable',403)
    if action=='cancel' and not (ref['cancel'] and member.get('video_cancel') is True):
        return error('Cancel operation not configured for original member',405)
    path='videos/'+ref['remote']+('/'+action if action else '')
    try:
        code,mime,raw=request_upstream(member,'POST' if action=='cancel' else 'GET',path,None,time.monotonic()+60,sock,32*1024*1024 if action=='content' else 65536)
        if not 200<=code<300:
            return error('Original upstream rejected task operation',code if 400<=code<=599 else 502)
        if action=='content':
            if mime!='video/mp4' or not raw: raise ValueError('Invalid content')
            return Response(raw,content_type=mime)
        _,result=video_json(raw,job,ref['remote'])
        return Response(result,status=code,content_type='application/json')
    except Exception:
        return error('Original upstream result unavailable',502)
