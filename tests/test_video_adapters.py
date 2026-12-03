"""Documented Moark contract through real loopback HTTP, never a paid provider."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from app import app
from core import chat, chat_media, chat_video_refs, video_adapters, providers
from test_chat_media import vendor, body, mock_session


@pytest.mark.parametrize('base', ['https://ai.gitee.com/v1', 'https://api.moark.com/v1'])
def test_moark_prepare_contract(vendor, base):
    prepared=chat_media.prepare_media({},vendor,vendor['keys'][0],base,{},'Wan2.1-T2V-14B','openai_videos','海边日落')
    assert prepared[0]==base+'/async/videos/generations'
    assert prepared[1]['Authorization']=='Bearer secret-one'
    assert prepared[2]=={'model':'Wan2.1-T2V-14B','prompt':'海边日落'}
    assert prepared[4]['adapter']=='moark'
    with pytest.raises(ValueError, match='default'):
        chat_media.prepare_media({'seconds':'4'},vendor,vendor['keys'][0],base,{},'Wan','openai_videos','p')
    assert video_adapters.adapter_for('https://ai.gitee.com.other.test/v1')=='openai'


def test_moark_probe_and_chat_use_same_path(vendor, monkeypatch):
    vendor['api_url']='https://ai.gitee.com/v1'
    seen=[]
    def probe(url,headers,payload,**kwargs):
        seen.append((url,headers,payload))
        return True,'local probe result'
    monkeypatch.setattr(providers,'_probe_json_post',probe)
    assert providers.probe_openai_videos(vendor['api_url'],'secret-one','sora-2')[0]
    prepared=chat.prepare(body('video','sora-2','openai_videos'))
    assert len(seen)==1 and seen[0][0]==prepared[0]
    assert seen[0][1]['Authorization']==prepared[1]['Authorization']
    assert chat.chat_endpoints(vendor['keys'][0],'sora-2','video',vendor)==['openai_videos']
    vendor['keys'][0]['endpoint_capabilities']['sora-2']['checks']['openai_videos']['healthy']=False
    assert chat.chat_endpoints(vendor['keys'][0],'sora-2','video',vendor)==[]


def test_cancel_auth_readonly_and_archived_guards(vendor, monkeypatch):
    import app as module
    token=chat_video_refs.save({'vendor_id':'v','key_id':'1'},vendor['api_url']+'/task/original',
        vendor,vendor['keys'][0],task_id='original',adapter='moark',task_url=vendor['api_url']+'/task/original')
    def no_network(*args,**kwargs): raise AssertionError('Guard must prevent upstream request')
    monkeypatch.setattr(chat_media.requests,'post',no_network)
    monkeypatch.setattr(module,'_get_access_token',lambda:'test-management')
    client=app.test_client(); path='/api/chat/media/tasks/'+token+'/cancel'
    assert client.post(path).status_code==401
    headers={'X-AI-Switch-Token':'test-management'}
    monkeypatch.setattr(module,'is_read_only',lambda:True)
    assert client.post(path,headers=headers).status_code==403
    monkeypatch.setattr(module,'is_read_only',lambda:False)
    vendor['archived']=True
    assert client.post(path,headers=headers).status_code==404


@pytest.mark.parametrize('result', [
    {'task_id':'other','status':'waiting'}, {'status':'unknown'},
    {'status':'success','output':{}}, {'status':'success','output':{'file_url':'javascript:alert(1)'}},
])
def test_moark_rejects_invalid_results(result):
    with pytest.raises(ValueError): video_adapters.normalize(result,'moark','original')


def test_immediate_success_still_has_durable_task(vendor, monkeypatch):
    vendor['api_url']='https://ai.gitee.com/v1'
    calls,_=mock_session(monkeypatch,[{'task_id':'immediate','status':'success',
                                     'output':{'file_url':'https://files.invalid/video.mp4'}}])
    prepared=chat_media.prepare_media({},vendor,vendor['keys'][0],vendor['api_url'],{},'Wan','openai_videos','p')
    events=list(chat_media.stream_media(prepared))
    progress=next(e for e in events if e.startswith('event: progress'))
    token=json.loads(progress.split('data: ')[1])['task_ref']
    assert chat_video_refs.lookup(token)['task_id']=='immediate'
    assert len(calls)==1 and any(e.startswith('event: media') for e in events)


def test_moark_loopback_create_recover_cancel_and_refresh(vendor, monkeypatch):
    requests_seen=[]
    state={'status':'waiting','cancel_code':202,'output':1}
    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*args): pass
        def reply(self,status,payload):
            raw=json.dumps(payload).encode()
            self.send_response(status); self.send_header('Content-Type','application/json')
            self.send_header('Content-Length',str(len(raw))); self.end_headers(); self.wfile.write(raw)
        def do_POST(self):
            raw=self.rfile.read(int(self.headers.get('Content-Length',0)))
            requests_seen.append((self.command,self.path,self.headers.get('Authorization')))
            if self.path=='/v1/async/videos/generations':
                assert json.loads(raw)['model']=='Wan2.1-T2V-14B'
                self.reply(202,{'task_id':'remote-1'}); return
            assert self.path=='/api/v1/task/remote-1/cancel'
            self.reply(state['cancel_code'],{})
        def do_GET(self):
            requests_seen.append((self.command,self.path,self.headers.get('Authorization')))
            assert self.path=='/v1/task/remote-1'
            self.reply(200,{'task_id':'remote-1','status':state['status'],
                            'output':{'file_url':f'https://files.invalid/video-{state["output"]}.mp4'}})
    server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
    worker=threading.Thread(target=server.serve_forever,daemon=True); worker.start()
    vendor['api_url']=f'http://127.0.0.1:{server.server_port}/v1'
    prepared=(vendor['api_url']+'/async/videos/generations',{'Authorization':'Bearer secret-one'},
              {'model':'Wan2.1-T2V-14B','prompt':'local'},'openai_videos',
              {'vendor_id':'v','key_id':'1','adapter':'moark'})
    try:
        stream=chat_media.stream_media(prepared); next(stream)
        token=json.loads(next(stream).split('data: ')[1])['task_ref']; stream.close()
        client=app.test_client(); path='/api/chat/media/tasks/'+token
        assert client.post(path+'/status').json['status']=='queued'
        result=client.post(path+'/cancel').json
        assert result['cancel_requested'] is True and 'status' not in result
        assert client.post(path+'/status').json['status']=='queued'
        state['status']='cancelled'
        assert client.post(path+'/status').json['status']=='cancelled'
        state['status']='failure'
        assert client.post(path+'/status').json['status']=='failed'
        state['status']='success'
        assert client.post(path+'/status').json['assets'][0]['url'].endswith('video-1.mp4')
        state['output']=2
        assert client.post(path+'/status').json['assets'][0]['url'].endswith('video-2.mp4')
        state['cancel_code']=409
        assert client.post(path+'/cancel').status_code==502
        before=len(requests_seen)
        assert client.get('/api/chat/media/content/'+token).status_code==409
        vendor['keys'][0]['api_key']='rotated'
        assert client.post(path+'/cancel').status_code==409
        assert len(requests_seen)==before
        assert sum(path=='/v1/async/videos/generations' for _,path,_ in requests_seen)==1
        assert all(auth=='Bearer secret-one' for _,_,auth in requests_seen)
    finally:
        server.shutdown(); server.server_close(); worker.join(2)
