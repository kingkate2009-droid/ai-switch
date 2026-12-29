"""Chrome-to-Flask-to-loopback media acceptance; no real provider requests."""
import isolation  # noqa: F401 -- isolate before application imports
import json
import threading
import shutil
import subprocess
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from werkzeug.serving import make_server

from app import app
from core import chat, chat_media
from test_chat_media import IMAGE
from test_chat_av import wav
from test_browser_checkin import _chrome


def run_browser_acceptance(monkeypatch, tmp_path):
    playwright = pytest.importorskip('playwright.sync_api')
    calls = []
    if not shutil.which('ffmpeg'):
        pytest.skip('Chrome video playback fixture requires FFmpeg')
    dest = tmp_path / 'local-h264.mp4'
    subprocess.run(['ffmpeg', '-loglevel', 'error', '-f', 'lavfi', '-i',
                    'color=s=64x64:r=2', '-frames:v', '4', '-c:v', 'libx264',
                    '-pix_fmt', 'yuv420p', '-movflags', 'faststart', str(dest)],
                   check=True, timeout=15)
    clip = dest.read_bytes()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            raw = self.rfile.read(int(self.headers['Content-Length']))
            transcription = self.path.endswith('/audio/transcriptions')
            payload = {'multipart': self.headers.get('Content-Type'), 'clip_present': wav() in raw,
                       'model_present': b'whisper-1' in raw} if transcription else json.loads(raw)
            calls.append((self.path, self.headers.get('Authorization'), payload))
            assert self.headers.get('X-Test') == 'kept'
            self.send_response(200)
            self.send_header('Content-Type', 'audio/wav' if self.path.endswith('/audio/speech') else 'application/json')
            self.end_headers()
            if self.path.endswith('/audio/speech'):
                self.wfile.write(wav())
                return
            if transcription or self.path.endswith('/chat/completions'):
                self.wfile.write(json.dumps({'text': 'Local transcript', 'choices': [
                    {'message': {'content': 'Local audio answer'}}]}).encode())
                return
            data = {'data': [{'b64_json': IMAGE.split(',')[1]}]} if 'images' in self.path else {
                'id': 'local-video', 'status': 'queued'}
            self.wfile.write(json.dumps(data).encode())

        def do_GET(self):
            if self.path.endswith('/content'):
                self.send_response(200)
                self.send_header('Content-Type', 'video/mp4')
                self.send_header('Content-Length', str(len(clip)))
                self.end_headers(); self.wfile.write(clip)
                return
            calls.append((self.path, self.headers.get('Authorization'), None))
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.end_headers()
            self.wfile.write(b'{"id":"local-video","status":"completed"}')

    upstream = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    key = {'id': 'k', 'name': 'Media Key', 'api_key': 'local-secret', 'enabled': True,
           'models': ['gpt-image-1', 'sora-2', 'gpt-4o-mini-tts', 'whisper-1', 'gpt-4o-audio-preview',
                      'gpt-realtime', 'audio-music'],
           'model_aliases': {'gpt-image-1': 'Picture alias', 'gpt-4o-mini-tts': 'Speech alias'}}
    vendor = {'id': 'v', 'name': 'Media Supplier', 'api_url': f'http://127.0.0.1:{upstream.server_port}/v1',
              'headers': {'X-Test': 'kept'}, 'keys': [key]}
    monkeypatch.setattr(chat, 'get_vendor', lambda _: vendor)
    monkeypatch.setattr(chat, 'get_vendors', lambda: [vendor])
    monkeypatch.setattr(chat_media, 'get_vendor', lambda _: vendor)
    server = make_server('127.0.0.1', 0, app, threaded=True)
    # Join request workers before releasing SQLite-backed test persistence.
    server.daemon_threads = False
    for s in (upstream, server):
        threading.Thread(target=s.serve_forever, daemon=True).start()
    try:
        with playwright.sync_playwright() as p:
            browser = _chrome(p)
            try:
                page = browser.new_page(viewport={'width': 1280, 'height': 900})
                page.route('**/*', lambda route: route.continue_() if route.request.url.startswith(
                    ('http://127.0.0.1:', 'data:', 'blob:')) else route.abort())
                page.add_init_script("localStorage.setItem('aiswitch_onboarding_skip', '1')")
                errors = []
                page.on('pageerror', lambda exc: errors.append(str(exc)))
                page.goto(f'http://127.0.0.1:{server.server_port}/#chat')
                page.locator('[data-view="chat"]').click()
                page.locator('#chatMode').select_option('image')
                page.wait_for_function("chatMode()==='image' && chatTargets.length===1 && document.getElementById('chatModel').value==='gpt-image-1'")
                assert 'Picture alias' in page.locator('#chatModelSearch').input_value()
                assert page.locator('#chatSend').is_enabled()
                page.locator('#chatInput').fill('Local image only')
                page.once('dialog', lambda dialog: dialog.dismiss())
                page.locator('#chatSend').click()
                assert calls == []
                assert page.locator('#chatInput').input_value() == 'Local image only'
                page.once('dialog', lambda dialog: dialog.accept())
                page.locator('#chatSend').click()
                page.wait_for_function("chatController===null && chatSession().messages.at(-1)?.assets?.[0]?.kind==='image'")
                image = page.locator('#chatMessages img').last
                assert image.evaluate('(el) => el.complete && el.naturalWidth > 0')
                page.locator('#chatProtocolFilter').select_option('openai_images')
                page.locator('#chatMode').select_option('video')
                page.wait_for_function("chatMode()==='video' && chatTargets.length===1 && document.getElementById('chatModel').value==='sora-2'")
                assert page.locator('#chatEndpoint').input_value() == 'openai_videos'
                page.locator('#chatInput').fill('Local mock video task only')
                page.once('dialog', lambda dialog: dialog.accept())
                page.locator('#chatSend').click()
                page.wait_for_function("chatController===null && chatSession().messages.at(-1)?.assets?.[0]?.kind==='video'", timeout=15000)
                assert page.locator('#chatMessages video').count() == 1
                page.wait_for_function("document.querySelector('#chatMessages video').readyState >= 1")
                assert [c[0] for c in calls] == ['/v1/images/generations', '/v1/videos', '/v1/videos/local-video']
                assert all(c[1] == 'Bearer local-secret' for c in calls)
                assert 'local-secret' not in page.evaluate("localStorage.getItem('aiswitch_chat_v2')")
                assert key.get('model_health') is None and key.get('endpoint_capabilities') is None
                page.reload(); page.locator('[data-view="chat"]').click()
                page.wait_for_function("chatMode()==='video' && chatTargets.length===1")
                assert page.locator('#chatMessages video').count() == 1
                page.locator('#chatProtocolFilter').select_option('openai_videos')
                for mode, model in [('speak', 'gpt-4o-mini-tts'), ('transcribe', 'whisper-1'), ('listen', 'gpt-4o-audio-preview')]:
                    page.locator('#chatMode').select_option(mode)
                    page.wait_for_function("wanted => chatMode()===wanted && chatTargets.length===1 && document.getElementById('chatEndpoint').value", arg=mode)
                    assert page.evaluate('chatTargets[0].models.map(m=>m.id)') == [model]
                    assert page.evaluate("document.getElementById('chatModelSearch').value.includes(chatText('configuredOnly'))")
                    assert page.evaluate("document.getElementById('chatModeHint').textContent.includes(chatText('audioAvailability'))")
                    page.locator('#chatInput').fill('Local speech only')
                    if mode != 'speak':
                        assert page.locator('#chatSend').is_disabled()
                        page.locator('#chatUpload').set_input_files({'name': 'clip.wav', 'mimeType': 'audio/wav', 'buffer': wav()})
                    else:
                        assert 'Speech alias' in page.locator('#chatModelSearch').input_value()
                        assert page.locator('#chatUploadLabel').is_hidden()
                    previous_calls = len(calls)
                    previous_messages = page.evaluate('chatSession().messages.length')
                    page.once('dialog', lambda dialog: dialog.dismiss())
                    page.locator('#chatSend').click()
                    assert len(calls) == previous_calls
                    assert page.evaluate('chatSession().messages.length') == previous_messages
                    assert page.locator('#chatInput').input_value() == 'Local speech only'
                    if mode != 'speak':
                        assert page.evaluate('chatAttachments.length') == 1
                    page.once('dialog', lambda dialog: dialog.accept())
                    page.locator('#chatSend').click()
                    page.wait_for_function("wanted => !chatController && chatSession().messages.at(-1).mode===wanted && !chatSession().messages.at(-1).error && (chatSession().messages.at(-1).assets?.length || chatSession().messages.at(-1).content)", arg=mode)
                    assert len(calls) == previous_calls + 1
                    if mode == 'speak':
                        page.wait_for_function("document.querySelector('#chatMessages audio').readyState >= 1")
                        assert page.locator('#chatMessages audio').first.evaluate('(el) => el.duration') > 0
                    else:
                        assert page.evaluate('chatSession().messages.at(-1).content') == ('Local transcript' if mode == 'transcribe' else 'Local audio answer')
                    page.locator('#chatProtocolFilter').select_option('openai_chat' if mode == 'listen' else 'openai_audio')
                assert [c[0] for c in calls][3:] == ['/v1/audio/speech', '/v1/audio/transcriptions', '/v1/chat/completions']
                assert calls[3][2]['model'] == 'gpt-4o-mini-tts'
                assert calls[4][2]['clip_present'] and calls[4][2]['model_present']
                assert calls[4][2]['multipart'].startswith('multipart/form-data;')
                assert calls[5][2]['messages'][0]['content'][1]['type'] == 'input_audio'
                assert all(c[1] == 'Bearer local-secret' for c in calls)
                assert key.get('model_health') is None and key.get('endpoint_capabilities') is None
                page.reload(); page.locator('[data-view="chat"]').click()
                page.wait_for_function("chatMode()==='listen' && chatTargets.length===1")
                assert page.locator('#chatMessages audio').count() >= 1
                assert page.evaluate('chatSession().messages.at(-1).content') == 'Local audio answer'
                page.set_viewport_size({'width': 390, 'height': 844})
                assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                assert errors == []
            finally:
                browser.close()
    finally:
        server.shutdown(); server.server_close()
        upstream.shutdown(); upstream.server_close()


if __name__ == '__main__':
    import tempfile
    from pathlib import Path
    try:
        with tempfile.TemporaryDirectory(prefix='chat-media-browser-') as directory:
            with pytest.MonkeyPatch.context() as patch:
                run_browser_acceptance(patch, Path(directory))
    except pytest.skip.Exception as exc:
        print('SKIP:', exc)
    else:
        print('PASS: media picker, image/video/speech, fee cancellation, image decode, video/audio playback, STT, audio chat, refresh, mobile layout; loopback only')
