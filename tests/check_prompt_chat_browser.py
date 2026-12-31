"""End-to-end acceptance against a local keyed SSE upstream; saves downloaded artifacts."""
import isolation  # noqa: F401
import json
import os
from pathlib import Path
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import requests
from playwright.sync_api import sync_playwright, expect
from werkzeug.serving import make_server

import app as module
import backends
from core import chat, chat_documents
from core import prompt_center
from test_chat import vendor as vendor_fixture
from test_chat_media import IMAGE


def main():
    evidence = Path(tempfile.mkdtemp(prefix='aiswitch-chat-prompt-evidence-'))
    finish = threading.Event()
    calls = []
    protocol_paths = []
    marker = '本周销售额 12800 元'

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            if self.path in ('/v1/responses','/v1/messages'):
                if self.path.endswith('responses'):
                    assert body['input'] and self.headers['Authorization']=='Bearer private-1'
                    if body.get('instructions','').startswith('---'):
                        assert body['instructions']==prompt_center.skill_text('upstream-obra-systematic-debugging')
                    else:
                        assert body['instructions']=='按地区汇总实际收入，并附表格。' and body['input']=='计算 37 × 29，只回复整数结果。'
                    event={'type':'response.output_text.delta','delta':'Responses OK'}
                else:
                    assert body['messages'] and self.headers['x-api-key']=='private-1'
                    assert body['system']=='按地区汇总实际收入，并附表格。'
                    event={'type':'content_block_delta','delta':{'type':'text_delta','text':'Messages OK'}}
                protocol_paths.append(self.path)
                self.send_response(200); self.send_header('Content-Type','text/event-stream'); self.end_headers()
                self.wfile.write(('data: '+json.dumps(event)+'\n\ndata: [DONE]\n\n').encode()); return
            ok = self.headers.get('api-key')=='private-2' and not self.headers.get('Authorization')
            assert not any(m.get('role')=='system' for m in body['messages'])
            refused = not ok or body['messages'][-1]['content']=='拒绝用例'
            calls.append(403 if refused else 200)
            self.send_response(calls[-1]); self.send_header('Content-Type','application/json' if refused else 'text/event-stream'); self.end_headers()
            if refused:
                self.wfile.write(b'{"error":"model permission denied"}'); return
            for part in ['第一段流式文字\n\n', '<section><h2>周报</h2><table><tr><td>'+marker+'</td></tr></table><img src="'+IMAGE+'" alt="像素图"></section>']:
                self.wfile.write(('data: '+json.dumps({'choices':[{'delta':{'content':part}}]})+'\n\n').encode()); self.wfile.flush()
                if part.startswith('第一段'): assert finish.wait(12)
            self.wfile.write(b'data: [DONE]\n\n')

    upstream = ThreadingHTTPServer(('127.0.0.1',0),Handler)
    server = make_server('127.0.0.1',0,module.app,threaded=True)
    for s in (upstream,server): threading.Thread(target=s.serve_forever,daemon=True).start()
    try:
        with pytest.MonkeyPatch.context() as patch, sync_playwright() as pw:
            vendor=vendor_fixture.__wrapped__(patch)
            vendor.update(provider='xiaomi-token-plan',api_url=f'http://127.0.0.1:{upstream.server_port}/v1')
            for key,eps in zip(vendor['keys'],[['openai_responses','anthropic_messages'],['openai_chat']]):
                caps=key['endpoint_capabilities']['m']; caps['detected']=eps; caps['checks']={ep:caps['checks'][ep] for ep in eps}
            assert requests.post(vendor['api_url']+'/chat/completions',headers={'Authorization':'Bearer private-2'},json={'messages':[{'content':'baseline'}]},timeout=5).status_code==403
            for engine in ('codex-cli','claude-code'): patch.setattr(backends.get(engine),'is_installed',lambda:True)
            patch.setenv('CLAUDE_CONFIG_DIR',str(Path.home()/'.claude'))
            browser=pw.chromium.launch(headless=True,channel='chrome'); ctx=browser.new_context(locale='zh-CN', permissions=['clipboard-read','clipboard-write']); page=ctx.new_page()
            errors=[]
            def page_error(e):
                errors.append(str(e)); print('Browser error:',str(e),flush=True)
            page.on('pageerror',page_error)
            page.on('console',lambda message: print('Browser console:', message.text, flush=True) if message.type=='error' else None)
            page.route('**/*',lambda r:r.continue_() if r.request.url.startswith(('http://127.0.0.1:', 'data:', 'blob:')) else r.abort())
            page.add_init_script("if(window===window.top) localStorage.setItem('aiswitch_onboarding_skip','1')")
            page.goto(f'http://127.0.0.1:{server.server_port}/#prompts'); page.locator('#promptList button').first.wait_for()
            assert page.locator('#promptEditorPanel').is_hidden()
            page.locator('#promptFilter').select_option('community')
            assert page.locator('#promptList button').count()==20
            page.locator('#promptSearch').fill('糖果题：按形状挑选'); page.locator('#promptList button').click()
            assert 'total' in page.locator('#promptBody').input_value()
            assert '仅凭回答里出现21' in page.locator('#promptSource').inner_text()
            page.locator('[onclick="promptShowLibrary()"]').click(); page.locator('#promptSearch').fill(''); page.locator('#promptFilter').select_option('')
            # Synthetic hostile artifact exercises isolation and actual rendering.
            page.evaluate('''() => {
                const root=document.createElement('div'); root.id='artifact-fixture'; document.body.append(root);
                chatFormat(root, '```svg\\n<svg xmlns="http://www.w3.org/2000/svg" width="80" height="80"><circle cx="40" cy="40" r="30" fill="red"/><script>try { parent.artifactExecuted=true } catch(e) { document.documentElement.setAttribute("data-isolated","yes") }</script><a href="https://example.test/"><text y="10">link</text></a></svg>\\n```');
            }''')
            artifact=page.locator('#artifact-fixture'); artifact.locator('summary').click(); artifact.locator('button').first.click()
            frame=artifact.locator('iframe'); assert frame.get_attribute('sandbox')=='allow-scripts'
            assert frame.content_frame.locator('circle').count()==1
            assert frame.content_frame.locator('html').get_attribute('data-isolated')=='yes'
            assert frame.content_frame.locator('a').get_attribute('href') is None
            assert not page.evaluate('window.artifactExecuted || false')
            with page.expect_download() as dl: artifact.locator('button').nth(1).click()
            dl.value.save_as(evidence/'artifact.svg'); assert '<circle' in (evidence/'artifact.svg').read_text()
            page.evaluate("document.querySelector('#artifact-fixture').remove()")
            html_source='<!doctype html><html><head><style>body{background:rgb(12, 34, 56)}</style></head><body><button id="increment" onclick="this.textContent=Number(this.textContent)+1">0</button><canvas id="drawing" width="20" height="20"></canvas><script>const ctx=document.querySelector("canvas").getContext("2d");ctx.fillStyle="red";ctx.fillRect(0,0,20,20);requestAnimationFrame(()=>document.body.dataset.animated="yes");try {parent.document.body.dataset.escaped="yes"} catch(e) {document.body.dataset.isolated="yes"}</script></body></html>'
            multi_source='第一个作品：\n~~~HTML\n'+html_source+'\n~~~\n第二个作品：\n```html\n<div>第二页</div>\n```'
            page.evaluate('source=>{const root=document.createElement("div");root.id="artifact-fixture";root.style.cssText="position:fixed;inset:20px;z-index:99999;overflow:auto;background:white";document.body.append(root);chatFormat(root,source)}',multi_source)
            artifact=page.locator('#artifact-fixture [data-chat-artifact]').first
            assert page.locator('#artifact-fixture [data-chat-artifact]').count()==2
            artifact.locator('summary').click(); artifact.locator('button').first.click()
            frame=artifact.locator('iframe').content_frame
            frame.locator('body[data-animated="yes"][data-isolated="yes"]').wait_for()
            assert frame.locator('body').evaluate('e=>getComputedStyle(e).backgroundColor')=='rgb(12, 34, 56)'
            assert frame.locator('canvas').evaluate('e=>Array.from(e.getContext("2d").getImageData(0,0,1,1).data)')==[255,0,0,255]
            frame.locator('#increment').click()
            expect(frame.locator('#increment')).to_have_text('1')
            artifact.locator('button').first.click(); expect(frame.locator('#increment')).to_have_text('0')
            assert not page.locator('body').get_attribute('data-escaped')
            with page.expect_download() as dl: artifact.locator('button').nth(1).click()
            assert dl.value.suggested_filename=='artifact-1.html'
            dl.value.save_as(evidence/'artifact.html'); assert (evidence/'artifact.html').read_text()==html_source+'\n'
            assert page.evaluate('s=>chatReplyHTML(s)',multi_source)==html_source+'\n'
            page.screenshot(path=str(evidence/'html-preview.png'))
            page.evaluate("document.querySelector('#artifact-fixture').remove()")
            for width,cols in [(1600,4),(1200,3),(390,1)]:
                page.set_viewport_size({'width':width,'height':900})
                assert page.locator('#promptList').evaluate("e=>getComputedStyle(e).gridTemplateColumns.split(' ').length")==cols
            page.locator('#promptFilter').select_option('github'); assert page.locator('#promptList button').count()>=50
            page.locator('#promptSearch').fill('系统化调试'); page.locator('#promptList button').filter(has=page.get_by_text('系统化调试 · systematic-debugging',exact=True)).click()
            assert '收集证据、定位根因' in page.locator('#promptSource').inner_text()
            assert page.locator('#promptBody').input_value()==prompt_center.BUILTINS['upstream-obra-systematic-debugging']['body']
            assert '323,628' in page.locator('#promptSource').inner_text()
            with page.expect_download() as dl: page.locator('#promptSource a[download]').click()
            dl.value.save_as(evidence/'skill.zip')
            assert (evidence/'skill.zip').stat().st_size>1000
            page.locator('[onclick="promptShowLibrary()"]').click(); page.locator('#promptSearch').fill('')
            page.locator('#promptFilter').select_option('quality'); assert page.locator('#promptList button').count()==44
            page.locator('#promptSearch').fill('房屋翻修利润'); page.locator('#promptList button').click()
            assert '80000美元' in page.locator('#promptBody').input_value()
            assert '中文翻译／改编' in page.locator('#promptSource').inner_text()
            assert '3101c7d5072418e28b9008a6636bde82a006892c' in page.locator('#promptSource a').get_attribute('href')
            page.locator('[onclick="promptShowLibrary()"]').click(); page.locator('#promptSearch').fill('')
            page.locator('#promptFilter').select_option(''); page.set_viewport_size({'width':1280,'height':900})
            page.locator('#view-prompts [onclick="promptNew()"] ').click(); page.locator('#promptName').fill('周报模板'); page.locator('#promptKind').select_option('skill'); page.locator('#promptBody').fill('按地区汇总实际收入，并附表格。'); page.locator('#promptSave').click()
            page.wait_for_function("promptItems.some(p=>p.title==='周报模板')")
            page.reload(); page.locator('#promptSearch').fill('按地区汇总'); page.locator('#promptList button').filter(has_text='周报模板').click()
            assert page.locator('#promptList button').count()==1
            assert page.locator('#promptEditorPanel').is_visible() and page.locator('#promptLibraryPanel').is_hidden()
            page.locator('#view-prompts [onclick^="copyText"]').click()
            assert page.evaluate('navigator.clipboard.readText()')=='按地区汇总实际收入，并附表格。'
            for engine,root in [('codex-cli','.agents'),('claude-code','.claude')]:
                page.locator('#promptEngine').select_option(engine); page.locator('#promptApply').click(); page.wait_for_function("document.querySelector('#promptStatus').textContent.includes('"+root+"/skills/')")
                skill=Path(page.locator('#promptStatus').inner_text()); assert Path.home() in skill.parents and '按地区汇总实际收入' in skill.read_text()
            page.set_viewport_size({'width':1280,'height':900}); page.locator('[data-view=chat]').click(); page.wait_for_function('chatTargets.length===2')
            def send(text):
                page.locator('#chatInput').fill(text); page.locator('#chatSend').click()
            for ep,reply in [('openai_responses','Responses OK'),('anthropic_messages','Messages OK')]:
                page.locator('#chatProtocolFilter').select_option(ep)
                assert page.locator('#chatKey option').count()==1 and page.locator('#chatEndpoint').input_value()==ep
                if ep=='openai_responses':
                    page.locator('#chatTemplate').select_option(label='周报模板'); page.locator('#chatTemplate').select_option('qa-multiply'); page.locator('#chatSend').click()
                else: send('协议验证')
                page.wait_for_function('s=>chatController===null && chatSession().messages.at(-1).content===s',arg=reply)
            assert protocol_paths==['/v1/responses','/v1/messages']
            page.locator('#chatTemplate').select_option('upstream-obra-systematic-debugging')
            page.locator('#chatProtocolFilter').select_option('openai_responses'); send('排查这个问题')
            page.wait_for_function("chatController===null && chatSession().messages.at(-1).content==='Responses OK'")
            assert protocol_paths[-1]=='/v1/responses'
            page.locator('#chatSkillOff').click()
            page.locator('#chatProtocolFilter').select_option('openai_chat')
            send('拒绝用例'); page.wait_for_function('chatController===null && !!chatSession().messages.at(-1)?.error'); assert '403' in page.locator('#chatStatus').inner_text()
            send('生成周报'); page.wait_for_function("chatController!==null && document.querySelector('#chatMessages').innerText.includes('第一段流式文字')"); finish.set()
            page.wait_for_function('chatController===null && !chatSession().messages.at(-1)?.error'); article=page.locator('.chat-message').last
            assert article.locator('td').inner_text()==marker and article.locator('img').evaluate('e=>e.decode().then(()=>e.naturalWidth)')==1
            files={}
            with page.expect_download() as download: article.get_by_text('↓ HTML',exact=True).click()
            path=evidence/download.value.suggested_filename; download.value.save_as(path)
            assert marker in path.read_text() and '<table>' in path.read_text()
            files[path.name]=path.stat().st_size
            for kind in ('docx','pdf'):
                with page.expect_download() as download: article.get_by_text('↓ '+kind.upper(),exact=True).click()
                path=evidence/download.value.suggested_filename; download.value.save_as(path)
                text=chat_documents.extract(kind,path.read_bytes()); assert marker.replace(' ','') in text.replace(' ',''); files[path.name]=path.stat().st_size
            assert calls==[403,403,200] and not errors
            # Persisted task references survive page reload; clicking only queries status.
            task_ref='v1-'+'a'*32
            status_calls=[]
            def task_status(route):
                status_calls.append(route.request.method)
                route.fulfill(status=200,content_type='application/json',body=json.dumps({
                    'status':'cancelled','task_ref':task_ref,'assets':[]}))
            page.route('**/api/chat/media/tasks/'+task_ref+'/status',task_status)
            page.evaluate('ref=>{chatSession().messages.at(-1).task_ref=ref;chatPersist()}',task_ref)
            page.reload(); page.locator('[data-view=chat]').click()
            page.locator('.chat-message').last.get_by_text('查询原视频任务',exact=True).click()
            page.wait_for_function("chatSession().messages.at(-1).video_status==='cancelled'")
            assert status_calls==['POST'] and calls==[403,403,200]
            assert 'cancelled' in page.locator('.chat-message').last.inner_text()
            assert not errors
            recovered_ref='v1-'+'b'*32
            inventory_calls=[]
            def inventory(route):
                inventory_calls.append(route.request.method)
                route.fulfill(status=200,content_type='application/json',body=json.dumps({'items':[{
                    'task_ref':recovered_ref,'job_id':'orphan-video','model':'sora-2','vendor_name':'Local video',
                    'created_at':1795300000,'expires_at':1797900000}]}))
            page.route('**/api/chat/media/tasks',inventory)
            page.locator('#chatRecoverVideos').click()
            page.locator('#chatVideoRecoveryChoice option').wait_for(state='attached')
            page.locator('#chatVideoRecoveryAdd').click()
            page.wait_for_function('ref=>chatSession().messages.some(m=>m.task_ref===ref)',arg=recovered_ref)
            page.locator('#chatRecoverVideos').click()
            page.locator('#chatVideoRecoveryChoice option').wait_for(state='attached')
            page.locator('#chatVideoRecoveryAdd').click()
            assert page.evaluate('ref=>chatSession().messages.filter(m=>m.task_ref===ref).length',recovered_ref)==1
            assert inventory_calls==['GET','GET'] and status_calls==['POST'] and calls==[403,403,200]
            page.reload(); page.locator('[data-view=chat]').click()
            page.locator('.chat-message').last.get_by_text('查询原视频任务',exact=True).wait_for()
            assert page.evaluate('chatSession().messages.at(-1).task_ref')==recovered_ref
            cancellation_calls=[]
            video_state={'status':'queued','cancel_supported':True}
            def recover_status(route):
                route.fulfill(status=200,content_type='application/json',body=json.dumps({
                    **video_state,'task_ref':recovered_ref,'assets':[]}))
            def cancel_video(route):
                cancellation_calls.append(route.request.method)
                route.fulfill(status=200,content_type='application/json',body=json.dumps({
                    'cancel_requested':True,'task_ref':recovered_ref}))
            page.route('**/api/chat/media/tasks/'+recovered_ref+'/status',recover_status)
            page.route('**/api/chat/media/tasks/'+recovered_ref+'/cancel',cancel_video)
            page.locator('.chat-message').last.get_by_text('查询原视频任务',exact=True).click()
            page.locator('.chat-message').last.get_by_text('取消上游视频任务',exact=True).click()
            page.wait_for_function('chatSession().messages.at(-1).video_cancel_requested===true')
            assert page.evaluate('chatSession().messages.at(-1).video_status')=='queued'
            assert '取消请求已发送' in page.locator('.chat-message').last.inner_text()
            page.reload(); page.locator('[data-view=chat]').click()
            page.locator('.chat-message').last.get_by_text('取消请求已发送，请查询任务状态确认',exact=True).wait_for()
            video_state.update(status='cancelled',cancel_supported=False)
            page.locator('.chat-message').last.get_by_text('查询原视频任务',exact=True).click()
            page.wait_for_function("chatSession().messages.at(-1).video_status==='cancelled'")
            assert not page.evaluate('chatSession().messages.at(-1).video_cancel_requested')
            assert cancellation_calls==['POST'] and calls==[403,403,200]
            page.set_viewport_size({'width':390,'height':844})
            page.locator('#chatRecoverVideos').click(); page.locator('#chatVideoRecoveryChoice option').wait_for(state='attached')
            assert page.evaluate('document.documentElement.scrollWidth<=innerWidth')
            page.screenshot(path=str(evidence/'video-recovery-mobile.png'))
            assert not errors
            result={'passed':True,'statuses':calls,'incremental_dom':True,'html_cell':marker,'decoded_image_width':1,'downloads':files,'clipboard_and_two_skills':True,'video_cancel_pending_and_confirmed':True,'js_errors':errors,'real_provider_calls':0}
            (evidence/'report.json').write_text(json.dumps(result,ensure_ascii=False,indent=2)); print(evidence,result); browser.close()
    finally:
        finish.set(); upstream.shutdown(); server.shutdown(); upstream.server_close(); server.server_close()


if __name__=='__main__': main()
