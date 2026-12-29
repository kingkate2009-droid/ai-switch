"""Optional Chromium acceptance: python tests/check_chat_gateway_browser.py.

Requires Playwright and Chromium. Uses isolated persistence and loopback upstreams.
"""
import isolation  # noqa: F401 -- before application imports
import json
import os
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from playwright.sync_api import sync_playwright
from werkzeug.serving import make_server

from app import app
from core import chat, gateway
from test_gateway import inventory, group
from test_chat_media import IMAGE
from test_chat_av import wav
from test_chat_documents import pdf, docx, xlsx


def main():
    calls = []
    audio_calls = []
    audio_started = threading.Event()
    finish_cancelled = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            raw = self.rfile.read(int(self.headers['Content-Length']))
            if self.path == '/v1/audio/transcriptions':
                assert wav() in raw and self.headers['Authorization']=='Bearer private-2'
                audio_calls.append(self.path)
                if len(audio_calls) == 1:
                    audio_started.set(); finish_cancelled.wait(8)
                    return
                self.send_response(503 if len(audio_calls)==2 else 200); self.end_headers()
                self.wfile.write(b'{"text":"audio recovered"}'); return
            body = json.loads(raw)
            calls.append({'model': body['model'], 'messages': body['messages'],
                          'auth': self.headers.get('Authorization'), 'path': self.path})
            assert self.path == '/v1/chat/completions'
            if body['model'] == 'alpha':
                self.send_response(429)
                self.send_header('Content-Type', 'application/json')
                self.end_headers()
                self.wfile.write(b'{"error":{"message":"rate limited"}}')
                return
            self.send_response(200)
            self.send_header('Content-Type', 'text/event-stream')
            self.end_headers()
            delta = {'content':'## 浏览器组合回复\n\n**格式**：`code`\n\n<script>window.chatMarkupRan=true</script>'}
            if body['messages'][-1]['content'] == '工具状态测试':
                delta = {'tool_calls':[{'index':0,'id':'call-1','function':{'name':'lookup','arguments':'{"id":'}}]}
                self.wfile.write(('data: ' + json.dumps({'choices':[{'delta':delta}]}) + '\n\n').encode())
                delta = {'tool_calls':[{'index':0,'function':{'arguments':'7}'}}]}
            self.wfile.write(('data: ' + json.dumps({'choices': [{'delta': delta}]},
                                                   ensure_ascii=False) + '\n\n').encode())
            self.wfile.flush()
            time.sleep(0.15)
            self.wfile.write(b'data: {"choices":[],"usage":{"prompt_tokens":4,"completion_tokens":2}}\n\ndata: [DONE]\n\n')
            self.wfile.flush()

    with pytest.MonkeyPatch.context() as patch:
        owner, vendor, keys, _ = inventory.__wrapped__(patch)
        upstream = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        vendor['api_url'] = f'http://127.0.0.1:{upstream.server_port}/v1'
        vendor['keys'] = list(keys.values())
        stamp = datetime.now(timezone.utc).isoformat()
        for key in keys.values():
            key['model_health'] = {model: {'healthy': True, 'checked_at': stamp} for model in key['models']}
            key['endpoint_capabilities'] = {model: {'detected': ['openai_chat'], 'checked_at': stamp,
                'checks': {'openai_chat': {'healthy': True, 'checked_at': stamp}}} for model in key['models']}
        keys['2']['model_metadata'] = {'beta': {'input_modalities': ['text', 'image', 'audio'], 'output_modalities':['text']}}
        state = keys['2']['endpoint_capabilities']['beta']; state['detected'].append('openai_audio')
        state['checks']['openai_audio'] = dict(healthy=True, checked_at=stamp)
        patch.setattr(chat, 'get_vendors', lambda: [vendor])
        patch.setattr(chat, 'get_vendor', lambda ident: vendor if ident == 'v' else None)
        row = group()
        server = make_server('127.0.0.1', 0, app, threaded=True)
        threads = [threading.Thread(target=s.serve_forever, daemon=True) for s in (upstream, server)]
        for thread in threads:
            thread.start()
        try:
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(headless=True, channel=os.environ.get('CHAT_BROWSER_CHANNEL', 'chrome'))
                context = browser.new_context(viewport={'width': 1280, 'height': 900})
                page = context.new_page()
                errors = []
                page.on('pageerror', lambda error: errors.append(str(error)))
                page.route('**/*', lambda route: route.continue_() if route.request.url.startswith(
                    ('http://127.0.0.1:', 'data:', 'blob:')) else route.abort())
                page.add_init_script("""localStorage.setItem('aiswitch_onboarding_skip', '1');
                if (!localStorage.getItem('aiswitch_chat_v1')) {
                  localStorage.setItem('aiswitch_chat_v1', JSON.stringify({current:'old-session', sessions:[{
                    id:'old-session', mode:'text', selection:{key:'v:2', model:'beta', endpoint:'openai_chat'},
                    messages:[{role:'user',content:'old question'},{role:'assistant',content:'old answer'}]}]}));
                }""")
                page.goto(f'http://127.0.0.1:{server.server_port}/#chat')
                page.locator('[data-view="routes"]').first.click()
                alias = page.locator('#smartGateway details').first
                alias.locator('summary').click()
                alias.locator('input').fill('quick-test')
                alias.locator('button').first.click()
                alias.get_by_text('quick-test → coding-main', exact=False).first.wait_for()
                alias.locator('button').nth(1).click()
                alias.locator('strong', has_text='v1 · quick-test').wait_for()
                alias.locator('button').nth(2).click()
                alias.locator('strong', has_text='v2 · quick-test').wait_for()
                alias.locator('button').nth(3).click()
                alias.locator('strong', has_text='v3 · quick-test').wait_for()
                page.locator('[data-view="chat"]').click()
                page.wait_for_function("chatTargets.length === 3 && document.getElementById('chatEndpoint').value === 'openai_chat'")
                assert page.locator('#chatKey').input_value() == 'v:2'
                assert 'old answer' in page.locator('#chatMessages').inner_text()
                page.locator('#chatKeySearch').click()
                page.locator('#chatKeySearch').fill('coding-main')
                page.locator('#chatKeyOptions [role=option]').click()
                assert page.locator('#chatKey').input_value() == 'group:' + row['id']
                page.locator('#chatUpload').set_input_files({'name': 'example.py', 'mimeType': 'text/plain', 'buffer': b'print(123)'})
                page.wait_for_function('!chatReadingFiles && chatAttachments.length === 1')
                page.locator('#chatUpload').set_input_files([{'name': 'sample.'+ext, 'mimeType':'application/octet-stream', 'buffer':create()}
                    for ext, create in [('pdf',pdf),('docx',docx),('xlsx',xlsx)]])
                page.wait_for_function('!chatReadingFiles && chatAttachments.length === 4')
                page.locator('#chatInput').fill('请分析附件')
                page.locator('#chatSend').click()
                page.wait_for_function('chatController === null && chatSession().messages.length === 4')
                assert [c['model'] for c in calls] == ['alpha', 'beta']
                assert [c['auth'] for c in calls] == ['Bearer private-1', 'Bearer private-2']
                assert calls[1]['messages'][:2] == [{'role': 'user', 'content': 'old question'}, {'role': 'assistant', 'content': 'old answer'}]
                assert 'print(123)' in calls[1]['messages'][-1]['content']
                assert all(s in calls[1]['messages'][-1]['content'] for s in ('PDF marker','Word marker','Budget!C2=Excel marker'))
                answer = page.evaluate('chatSession().messages.at(-1)')
                assert answer['requested_model'] == 'coding-main' and answer['actual_model'] == 'beta'
                assert answer['actual_vendor'] == 'Provider' and answer['actual_key'] == 'Key2'
                assert answer['fallback'][0]['reason'] == 'rate_limit' and not answer.get('error')
                assert gateway.traces()[0]['status'] == 'success'
                assert 'private-' not in page.evaluate("localStorage.getItem('aiswitch_chat_v1')")
                page.reload()
                page.locator('[data-view="chat"]').click()
                page.wait_for_function('chatTargets.length === 3')
                assert page.locator('#chatKey').input_value() == 'group:' + row['id']
                assert '浏览器组合回复' in page.locator('#chatMessages').inner_text()
                formatted = page.locator('.chat-message-content').last
                assert formatted.locator('h2').inner_text() == '浏览器组合回复'
                assert formatted.locator('strong').inner_text() == '格式' and formatted.locator('script').count() == 0
                assert not page.evaluate('!!window.chatMarkupRan')
                assert page.locator('#chatMessages summary').all_text_contents() == ['example.py','sample.pdf','sample.docx','sample.xlsx']
                page.locator('.chat-message-meta-link').click()
                page.wait_for_function("document.querySelector('pre.chat-message-meta').textContent.includes('rate_limit')")
                page.locator('#chatInput').fill('继续')
                page.locator('#chatSend').click()
                page.wait_for_function('chatController === null && chatSession().messages.length === 6')
                assert len(calls[-1]['messages']) == 5
                assert 'print(123)' in calls[-1]['messages'][2]['content']
                assert all(s in calls[-1]['messages'][2]['content'] for s in ('PDF marker','Word marker','Budget!C2=Excel marker'))
                page.locator('#chatMode').select_option('multimodal')
                page.wait_for_function("chatTargets.some(t => t.kind === 'gateway_group') && chatMode() === 'multimodal'")
                page.locator('#chatKeySearch').click()
                page.locator('#chatKeySearch').fill('coding-main')
                page.locator('#chatKeyOptions [role=option]').click()
                import base64
                page.locator('#chatUpload').set_input_files({'name': 'pixel.png', 'mimeType': 'image/png',
                    'buffer': base64.b64decode(IMAGE.split(',')[1])})
                page.wait_for_function('!chatReadingFiles && chatAttachments.length === 1')
                page.locator('#chatInput').fill('描述图片')
                page.locator('#chatSend').click()
                page.wait_for_function('chatController === null && chatSession().messages.length === 8')
                assert calls[-1]['model'] == 'beta'
                assert calls[-1]['messages'][-1]['content'][1]['image_url']['url'] == IMAGE
                page.set_viewport_size({'width': 390, 'height': 844})
                assert page.evaluate('document.documentElement.scrollWidth <= window.innerWidth')
                assert not errors, errors
                assert not page.evaluate('chatSession().messages.at(-1).error')
                page.locator('#chatMode').select_option('text')
                page.wait_for_function("chatTargets.some(t=>t.kind==='gateway_group') && !chatController")
                page.locator('#chatKeySearch').click(); page.locator('#chatKeySearch').fill('coding-main')
                page.locator('#chatKeyOptions [role=option]').click()
                page.locator('#chatInput').fill('工具状态测试'); page.locator('#chatSend').click()
                page.wait_for_function('!chatController && chatSession().messages.at(-1).tools?.length === 1')
                tool = page.evaluate('chatSession().messages.at(-1)')
                assert not tool['content'] and not tool.get('error') and tool['tools'][0]['value'] == '{"id":7}'
                assert 'lookup' in page.locator('#chatMessages article').last.locator('summary').inner_text()
                page.evaluate('''() => { window.chatSavedBeforeQuota = localStorage.getItem('aiswitch_chat_v2');
                  window.chatSetItem = Storage.prototype.setItem; Storage.prototype.setItem = function() { throw new DOMException('quota','QuotaExceededError'); };
                  chatSession().messages.push({role:'user',content:'recover from export'}); chatPersist(); }''')
                assert page.locator('#chatStorageWarning').inner_text() and page.evaluate("localStorage.getItem('aiswitch_chat_v2') === chatSavedBeforeQuota")
                with page.expect_download() as download:
                    page.locator('button[onclick="chatExport()"]').click()
                export = download.value.path().read_bytes()
                snap = json.loads(export)
                assert snap['sessions'][0]['messages'][-1]['content'] == 'recover from export'
                page.evaluate('() => { Storage.prototype.setItem = chatSetItem; }'); page.reload()
                page.wait_for_function('chatTargets.length > 0')
                page.once('dialog',lambda dialog:dialog.accept())
                page.locator('input[onchange="chatImport(this)"]').set_input_files({'name':'restore.json','mimeType':'application/json','buffer':export})
                page.wait_for_function("chatSession().messages.at(-1).content === 'recover from export'")
                assert page.evaluate('chatSession().messages.at(-2).tools[0].value') == '{"id":7}'
                page.locator('#chatMode').select_option('transcribe')
                page.wait_for_function("chatTargets.length === 1 && $('chatEndpoint').value === 'openai_audio'")
                assert page.locator('#chatSend').is_disabled()
                page.locator('#chatUpload').set_input_files({'name':'sample.wav','mimeType':'audio/wav','buffer':wav()})
                page.once('dialog',lambda dialog:dialog.accept())
                page.locator('#chatSend').click(); assert audio_started.wait(3)
                page.locator('#chatStop').click()
                page.wait_for_function('!chatController && chatAttachments.length === 1 && !!chatSession().messages.at(-1).error')
                finish_cancelled.set()
                page.once('dialog',lambda dialog:dialog.accept())
                page.locator('#chatSend').click()
                page.wait_for_function("!chatController && chatAttachments.length === 1 && chatSession().messages.at(-1).error?.includes('503')")
                page.once('dialog',lambda dialog:dialog.accept())
                page.locator('#chatSend').click()
                page.wait_for_function("!chatController && !chatAttachments.length && chatSession().messages.at(-1).content === 'audio recovered'")
                assert len(audio_calls)==3 and page.locator('#chatMessages audio[controls]').count() >= 1
                assert not errors, errors
                browser.close()
                print(json.dumps({'result': 'passed', 'checks': ['old key selection', 'group selection',
                    '429 fallback', 'actual identity', 'text attachments', 'reload history', 'request details',
                    'multiturn', 'image capability routing', '390px layout', 'Markdown DOM', 'tool-only answer', 'quota export and restore', 'no page errors'],
                    'audio_cancel_fail_retry':len(audio_calls), 'upstream_calls': len(calls)+len(audio_calls), 'real_provider_calls': 0}, ensure_ascii=False))
        finally:
            for service in (server, upstream):
                service.shutdown()
                service.server_close()
            for thread in threads:
                thread.join(2)


if __name__ == '__main__':
    main()
