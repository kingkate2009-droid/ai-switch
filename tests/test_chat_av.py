import base64
import io
import json
import shutil
import subprocess
import threading
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from app import app
from core import chat_av
from test_chat_media import body, vendor


def wav(seconds=1):
    out = io.BytesIO()
    with wave.open(out, 'wb') as w:
        w.setparams((1, 1, 8000, 0, 'NONE', ''))
        w.writeframes(b'\x80' * (8000 * seconds))
    return out.getvalue()


def mp4(tmp_path):
    if not all(shutil.which(cmd) for cmd in ('ffmpeg', 'ffprobe')):
        pytest.skip('MP4 integration requires FFmpeg')
    dest = tmp_path / 'test.mp4'
    subprocess.run(['ffmpeg','-loglevel','error','-f','lavfi','-i','color=s=16x16:r=1',
                    '-frames:v','1','-c:v','mpeg4','-movflags','faststart',str(dest)], check=True, timeout=8)
    return dest.read_bytes()


@pytest.mark.parametrize('mode,endpoint,src,dst', [
    ('listen','openai_chat','audio','text'), ('listen','gemini_generate','audio','text'),
    ('watch','gemini_generate','video','text'), ('transcribe','openai_audio','audio','text'),
    ('speak','openai_audio','text','audio')])
def test_media_targets_wire_and_result(vendor, mode, endpoint, src, dst, tmp_path):
    model = 'text-only'; key = vendor['keys'][0]
    key['model_metadata'] = {model:dict(input_modalities=[src], output_modalities=[dst])}
    state = key['endpoint_capabilities'][model]
    state.update(detected=[endpoint], checks={endpoint:dict(healthy=True, checked_at=state['checked_at'])})
    server_calls = []
    class Upstream(BaseHTTPRequestHandler):
        def do_POST(self):
            raw = self.rfile.read(int(self.headers['Content-Length']))
            server_calls.append((self.path,self.headers,raw))
            self.send_response(200); self.end_headers()
            self.wfile.write(wav() if mode == 'speak' else json.dumps(
                {'text':'spoken','choices':[{'message':{'content':'heard'}}],
                 'candidates':[{'content':{'parts':[{'text':'described'}]}}]}).encode())
    server = ThreadingHTTPServer(('127.0.0.1',0),Upstream)
    vendor['api_url'] = f'http://127.0.0.1:{server.server_port}/v1'
    thread = threading.Thread(target=server.serve_forever,daemon=True); thread.start()
    try:
        c = app.test_client(); req = body(mode,model,endpoint)
        targets = c.get('/api/chat/targets?mode='+mode).json['targets']
        assert [(t['key_id'],m['id'],m['endpoints']) for t in targets for m in t['models']] == [('1',model,[endpoint])]
        clip = mp4(tmp_path) if mode == 'watch' else wav()
        if mode != 'speak': req['clip'] = base64.b64encode(clip).decode()
        events = c.post('/api/chat/stream',json=req).get_data(as_text=True)
        assert 'event: done' in events and 'event: error' not in events and len(server_calls)==1
        path, headers, raw = server_calls[0]
        if endpoint == 'gemini_generate':
            assert path.endswith('/models/text-only:generateContent') and headers['x-goog-api-key']=='secret-one'
            assert json.loads(raw)['contents'][0]['parts'][1]['inlineData'] == dict(mimeType='video/mp4' if mode=='watch' else 'audio/wav',data=req['clip'])
            assert 'described' in events
        else:
            assert headers['Authorization']=='Bearer secret-one'
            if mode == 'listen':
                assert 'heard' in events and path=='/v1/chat/completions'
                assert json.loads(raw)['messages'][0]['content'][1]['input_audio']==dict(data=req['clip'],format='wav')
            elif mode=='transcribe':
                assert path=='/v1/audio/transcriptions' and clip in raw and b'text-only' in raw
                assert headers['Content-Type'].startswith('multipart/form-data;') and 'spoken' in events
            else:
                assert path=='/v1/audio/speech' and json.loads(raw)['input']=='describe this' and 'data:audio/wav;base64,'+base64.b64encode(clip).decode() in events
        key['model_metadata'][model]['output_modalities']=['image']
        assert c.post('/api/chat/stream',json=req).status_code==400 and len(server_calls)==1
    finally:
        server.shutdown(); server.server_close(); thread.join(2)


def test_invalid_files_fail_locally():
    for raw in (wav(61), wav()[:-100], b'not a WAV',bytes(chat_av.LIMIT+1)):
        with pytest.raises(ValueError): chat_av.duration(raw)
    with pytest.raises(ValueError): chat_av.duration(wav(),video=True)
