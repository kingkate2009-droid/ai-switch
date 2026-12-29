"""UI -> actual due-time scheduler -> local image provider -> selected directory."""
import isolation  # noqa: F401
import base64
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from werkzeug.serving import make_server

from app import app
from core import chat, scheduled_tasks as tasks
from test_browser_checkin import _chrome
from test_scheduled_tasks import image_bytes


def run(monkeypatch, tmp_path):
    started = time.monotonic()
    def stage(name):
        print(f'STAGE {name}: {time.monotonic() - started:.2f}s', flush=True)
    stage('start')
    playwright = pytest.importorskip('playwright.sync_api')
    calls = []
    fail_once = {'prompt': None}
    hold_prompt = {'prompt': None}
    held, release = threading.Event(), threading.Event()
    raw = image_bytes()
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args): pass
        def do_POST(self):
            calls.append((self.path, dict(self.headers), json.loads(self.rfile.read(int(self.headers['Content-Length'])))))
            if hold_prompt['prompt'] is not None and calls[-1][2].get('prompt') == hold_prompt['prompt']:
                held.set()
                release.wait(20)
            if fail_once['prompt'] is not None and calls[-1][2].get('prompt') == fail_once['prompt']:
                fail_once['prompt'] = None
                self.send_response(400)
                self.send_header('Content-Type', 'application/json')
                self.end_headers()
                self.wfile.write(b'{"error":{"message":"local simulated failure"}}')
                return
            if 'messages' in calls[-1][2]:
                self.send_response(200); self.send_header('Content-Type', 'text/event-stream'); self.end_headers()
                self.wfile.write(b'data: {"choices":[{"delta":{"content":"# Local text result"}}]}\n\ndata: [DONE]\n\n')
                return
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.end_headers()
            self.wfile.write(json.dumps({'data': [{'b64_json': base64.b64encode(raw).decode()}]}).encode())
    upstream = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    key = {'id': 'k', 'name': 'Image Key', 'api_key': 'local-only-secret', 'enabled': True,
           'models': ['gpt-image-1', 'text-local', 'tts-1-hd'], 'model_aliases': {'gpt-image-1': 'My picture model'},
           'model_health': {'text-local': {'healthy': True, 'checked_at': datetime.now(timezone.utc).isoformat()}},
           'endpoint_capabilities': {'text-local': {'checked_at': datetime.now(timezone.utc).isoformat(),
               'detected': ['openai_chat'], 'checks': {'openai_chat': {'healthy': True, 'checked_at': datetime.now(timezone.utc).isoformat()}}}}}
    vendor = {'id': 'v', 'name': 'Local Supplier', 'api_url': f'http://127.0.0.1:{upstream.server_port}/v1',
              'headers': {'X-Test': 'preserved'}, 'keys': [key]}
    key2 = {**key, 'id': 'k2', 'name': 'Other Key', 'api_key': 'other-local-secret'}
    vendor2 = {**vendor, 'id': 'v2', 'name': 'Second Supplier', 'keys': [key2]}
    monkeypatch.setattr(chat, 'get_vendor', lambda ident: {'v': vendor, 'v2': vendor2}.get(ident))
    monkeypatch.setattr(chat, 'get_vendors', lambda: [vendor, vendor2])
    server = make_server('127.0.0.1', 0, app, threaded=True)
    server.daemon_threads = False
    for s in (upstream, server): threading.Thread(target=s.serve_forever, daemon=True).start()
    folder = tmp_path / 'chosen-images'; folder.mkdir()
    try:
        with playwright.sync_playwright() as p:
            browser = _chrome(p)
            try:
                page = browser.new_page(viewport={'width': 1440, 'height': 1000})
                page.route('**/*', lambda route: route.continue_() if route.request.url.startswith('http://127.0.0.1:') else route.abort())
                page.add_init_script("localStorage.setItem('aiswitch_onboarding_skip','1')")
                errors = []
                page.on('pageerror', lambda error: errors.append(str(error)))
                page.goto(f'http://127.0.0.1:{server.server_port}/#scheduled')
                page.wait_for_function('scheduledLoaded && scheduledTargets.length===2')
                assert page.locator('[data-view=scheduled]').evaluate('(el)=>el.classList.contains("active")')
                assert page.locator('#scheduledEnabled').is_checked() is False
                page.locator('#scheduledVendor').select_option('v2')
                assert page.locator('#scheduledKey').input_value() == 'k2'
                page.locator('#scheduledVendor').select_option('v')
                assert page.locator('#scheduledKey').input_value() == 'k'
                assert 'My picture model' in page.locator('#scheduledModel').inner_text()
                page.locator('#scheduledName').fill('Local scheduled picture')
                prompts = ['A small blue teapot, local test', 'A green cup, local test']
                page.locator('#scheduledPrompt').fill('  ' + prompts[0] + '  \n\n' + prompts[1] + '\n')
                assert '2' in page.locator('#scheduledPromptCount').inner_text()
                page.locator('#scheduledOutput').fill(str(tmp_path))
                page.locator('[onclick="browseScheduledDirectory()"]').click()
                page.locator('#scheduledDirectoryList button').filter(has_text='chosen-images').click()
                page.wait_for_function('wanted => scheduledDirectory.path === wanted', arg=str(folder.resolve()))
                page.locator('[onclick="selectScheduledDirectory()"]').click()
                assert page.locator('#scheduledOutput').input_value() == str(folder.resolve())
                page.locator('#scheduledSchedule').select_option('interval')
                assert page.locator('#scheduledIntervalFields').is_visible()
                page.locator('#scheduledInterval').fill('1')
                page.locator('#scheduledEnabled').check()
                dialogs = []
                def cancel_confirmation(dialog):
                    dialogs.append(dialog.message)
                    dialog.dismiss()
                page.once('dialog', cancel_confirmation)
                page.locator('#scheduledSave').click()
                assert tasks.tasks() == [] and calls == []
                assert '2' in dialogs[0] and '{count}' not in dialogs[0]
                page.once('dialog', lambda dialog: dialog.accept())
                # New JS must not silently submit a multiline batch to an old backend.
                page.evaluate('scheduledLinePromptsSupported = false')
                page.locator('#scheduledSave').click()
                assert tasks.tasks() == [] and calls == []
                assert page.locator('#scheduledError').inner_text()
                page.evaluate('scheduledLinePromptsSupported = true')
                page.locator('#scheduledSave').click()
                page.wait_for_function('scheduledTasks.length===1')
                task = tasks.tasks()[0]
                assert task['enabled'] is True and task['schedule'] == 'interval'
                assert task['output_dir'] == str(folder.resolve()) and task['key_id'] == 'k'
                assert calls == []
                page.reload()
                page.wait_for_function('scheduledLoaded && scheduledTasks.length===1')
                assert 'Local scheduled picture' in page.locator('#scheduledList').inner_text()
                assert calls == []  # reload/poll is never generation
                stage('create_reload_cancel')

                # Start the independent real scheduler and wait a real minute.
                # No fast clock, direct execution call or edited next_run_at.
                tasks.start()
                page.wait_for_function("scheduledTasks[0]?.runs?.[0]?.status==='success'", timeout=85000)
                assert len(calls) == 2
                result = tasks.tasks()[0]
                assert Path(result['runs'][0]['files'][0]['path']).read_bytes() == raw
                assert [call[2]['prompt'] for call in calls] == prompts
                assert [r['status'] for r in result['runs'][0]['results']] == ['success', 'success']
                assert len({file['path'] for file in result['runs'][0]['files']}) == 2
                assert calls[0][1]['Authorization'] == 'Bearer local-only-secret'
                assert calls[0][1]['X-Test'] == 'preserved'
                assert calls[0][2]['model'] == 'gpt-image-1'
                stage('real_minute_image_schedule')
                page.locator('#scheduledList [data-action=pause]').click()
                page.wait_for_function('scheduledTasks[0].enabled===false')
                # Show history, then verify manual-run cancellation does not call.
                # Also render an older server's multi-run payload: only the last
                # run and all of that run's prompt results should be shown.
                page.evaluate("scheduledTasks[0].runs.unshift({id:'legacy-old',status:'success',started_at:'2026-01-01T00:00:00Z',files:[{path:'OLDER_RUN_MUST_NOT_RENDER',bytes:1}]}); renderScheduledTasks()")
                page.locator('#scheduledList summary').click()
                page.wait_for_function("document.querySelectorAll('#scheduledList .scheduled-run').length===1")
                page.wait_for_function("document.querySelector('#scheduledList').textContent.includes(scheduledTasks[0].output_dir)")
                assert 'OLDER_RUN_MUST_NOT_RENDER' not in page.locator('#scheduledList').inner_text()
                assert str(folder.resolve()) in page.locator('#scheduledList').inner_text()
                assert all(prompt in page.locator('#scheduledList').inner_text() for prompt in prompts)
                page.once('dialog', lambda dialog: dialog.dismiss())
                page.locator('#scheduledList [data-action=run]').click()
                assert len(calls) == 2
                page.locator('#scheduledList [data-action=edit]').click()
                assert page.locator('#scheduledPrompt').input_value() == '\n'.join(prompts)
                page.locator('#scheduledSchedule').select_option('daily')
                assert page.locator('#scheduledDailyFields').is_visible()
                page.locator('#scheduledName').fill('Updated daily picture')
                page.locator('#scheduledSave').click()
                page.wait_for_function("scheduledTasks[0].name==='Updated daily picture'")
                assert tasks.tasks()[0]['schedule'] == 'daily'
                page.set_viewport_size({'width': 390, 'height': 844})
                assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                page.once('dialog', lambda dialog: dialog.accept())
                page.locator('#scheduledList [data-action=delete]').click()
                page.wait_for_function('scheduledTasks.length===0')
                assert len(list(folder.glob('*.png'))) == 2  # deletion retains files
                assert len(calls) == 2 and errors == []
                stage('history_edit_delete_mobile')
                # Exceed the old line, character and request-byte caps, disabled;
                # no new generation requests are sent by this regression.
                page.locator('#scheduledName').fill('Many prompts')
                many_prompts = '\n'.join(f'Picture {index} ' + '水彩风景' * 200 for index in range(60))
                assert page.locator('#scheduledPrompt').get_attribute('maxlength') is None
                page.locator('#scheduledPrompt').fill(many_prompts)
                assert '60' in page.locator('#scheduledPromptCount').inner_text()
                page.locator('#scheduledOutput').fill(str(folder.resolve()))
                page.locator('#scheduledSchedule').select_option('interval')
                page.locator('#scheduledSave').click()
                page.wait_for_function('scheduledTasks.length===1')
                assert tasks.tasks()[0]['prompt'] == many_prompts
                assert tasks.tasks()[0]['enabled'] is False
                page.locator('#scheduledList [data-action=edit]').click()
                assert page.locator('#scheduledPrompt').input_value() == many_prompts
                assert len(calls) == 2 and errors == []
                page.locator('#scheduledPrompt').fill('Resume A\nResume B\nResume C')
                page.locator('#scheduledSave').click()
                page.wait_for_function("scheduledTasks[0].prompt==='Resume A\\nResume B\\nResume C'")
                fail_once['prompt'] = 'Resume B'
                page.once('dialog', lambda dialog: dialog.accept())
                page.locator('#scheduledList [data-action=run]').click()
                page.wait_for_function('scheduledTasks[0].can_resume===true')
                page.wait_for_selector('#scheduledList [data-failure-reason="upstream_http_400"]')
                assert '400' in page.locator('#scheduledList [data-failure-reason]').inner_text()
                assert 'scheduled.error.' not in page.locator('#scheduledList [data-failure-reason]').inner_text()
                page.locator('#scheduledList details').evaluate('(el) => el.open = true')
                page.wait_for_function("document.querySelector('#scheduledList .scheduled-run')?.textContent.includes('HTTP 400')")
                original_started = tasks.tasks()[0]['runs'][0]['started_at']
                assert page.locator('#scheduledList article > [data-run-time=latest] time').get_attribute('datetime') == original_started
                run_id = tasks.tasks()[0]['runs'][0]['id']
                first_file = Path(tasks.tasks()[0]['runs'][0]['files'][0]['path'])
                assert [call[2]['prompt'] for call in calls[2:]] == ['Resume A', 'Resume B']
                page.once('dialog', lambda dialog: dialog.dismiss())
                page.locator('#scheduledList [data-action=resume]').click()
                assert len(calls) == 4
                # Save a different supplier before resuming the unfinished batch.
                page.locator('#scheduledList [data-action=edit]').click()
                page.locator('#scheduledVendor').select_option('v2')
                page.locator('#scheduledSave').click()
                page.wait_for_function("scheduledTasks[0].vendor_id==='v2'")
                assert len(calls) == 4
                page.once('dialog', lambda dialog: dialog.dismiss())
                page.locator('#scheduledList [data-action=resume]').click()
                assert len(calls) == 4
                page.locator('#scheduledList details').evaluate('(el) => el.open = true')
                resume_dialogs = []
                resume_messages = []
                def resume_dialog(dialog):
                    resume_dialogs.append(dialog.type)
                    resume_messages.append(dialog.message)
                    dialog.accept()
                page.once('dialog', resume_dialog)
                page.locator('#scheduledList [data-action=resume]').click()
                page.wait_for_function("scheduledTasks[0].runs[0].status==='success'")
                result = tasks.tasks()[0]
                assert result['runs'][0]['id'] == run_id and len(result['runs']) == 1
                assert resume_dialogs == ['confirm']
                assert 'Second Supplier' in resume_messages[0] and 'Other Key' in resume_messages[0]
                assert [call[2]['prompt'] for call in calls[2:6]] == ['Resume A', 'Resume B', 'Resume B', 'Resume C']
                assert all(call[1]['Authorization'] == 'Bearer other-local-secret' for call in calls[4:6])
                assert result['runs'][0]['results'][0]['target']['vendor_id'] == 'v'
                assert result['runs'][0]['results'][1]['target']['vendor_id'] == 'v2'
                assert result['runs'][0]['target_changes'][0]['to']['vendor_id'] == 'v2'
                assert result['enabled'] is False and first_file.read_bytes() == raw
                resumed = result['runs'][0]
                assert resumed['started_at'] == original_started and resumed['resumed_at']
                page.wait_for_function("stamp => document.querySelector('#scheduledList article > [data-run-time=latest] time')?.dateTime===stamp", arg=resumed['resumed_at'])
                page.wait_for_function("stamp => document.querySelector('#scheduledList .scheduled-run [data-run-time=latest] time')?.dateTime===stamp", arg=resumed['resumed_at'])
                assert page.locator('#scheduledList .scheduled-run [data-run-time=started] time').get_attribute('datetime') == original_started
                assert page.locator('#scheduledList .scheduled-run [data-run-time=finished] time').get_attribute('datetime') == resumed['finished_at']
                # Both lightweight polling and a full reload retain the resume time.
                page.evaluate('loadScheduledTasks(true)')
                page.evaluate('loadScheduledTasks()')
                assert page.locator('#scheduledList article > [data-run-time=latest] time').get_attribute('datetime') == resumed['resumed_at']
                assert errors == []
                # The separate restart control starts from prompt one and
                stage('retarget_resume')
                # preserves old files while replacing the latest run record.
                fail_once['prompt'] = 'Resume B'
                page.once('dialog', lambda dialog: dialog.accept())
                page.locator('#scheduledList [data-action=run]').click()
                page.wait_for_function('scheduledTasks[0].can_resume===true')
                failed_again_id = tasks.tasks()[0]['runs'][0]['id']
                restart_dialogs = []
                def restart_dialog(dialog):
                    restart_dialogs.append(dialog.type)
                    dialog.accept()
                page.once('dialog', restart_dialog)
                page.locator('#scheduledList [data-action=restart]').click()
                page.wait_for_function("id => scheduledTasks[0].runs[0].status==='success' && scheduledTasks[0].runs[0].id!==id", arg=failed_again_id)
                assert restart_dialogs == ['confirm']
                assert [call[2]['prompt'] for call in calls[6:11]] == ['Resume A', 'Resume B', 'Resume A', 'Resume B', 'Resume C']
                assert first_file.read_bytes() == raw
                hold_prompt['prompt'] = 'Resume A'
                page.once('dialog', lambda dialog: dialog.accept())
                page.locator('#scheduledList [data-action=run]').click()
                assert held.wait(3)
                page.wait_for_function('!!scheduledTasks[0].running_id')
                # Browser navigation and form input remain available while the
                # provider is deliberately blocked; polling must not reset edits.
                page.locator('#scheduledName').fill('Unsaved text while generating')
                page.evaluate("window.backgroundCard=document.querySelector('#scheduledList article')")
                page.locator('#scheduledList [data-action=pause]').focus()
                polling = []
                def on_poll(request):
                    if '/api/scheduled-tasks' in request.url:
                        polling.append(request.url)
                page.on('request', on_poll)
                page.wait_for_timeout(4500)
                assert page.locator('#scheduledName').input_value() == 'Unsaved text while generating'
                assert polling and all(url.endswith('?view=summary') for url in polling), polling
                assert page.evaluate("backgroundCard===document.querySelector('#scheduledList article')")
                assert page.locator('#scheduledList [data-action=pause]').evaluate('(el) => el===document.activeElement')
                page.evaluate("switchView('vendors')")
                page.wait_for_function("document.getElementById('view-vendors').classList.contains('active')")
                polling.clear()
                page.wait_for_timeout(4500)
                assert polling == []
                page.remove_listener('request', on_poll)
                assert tasks.tasks()[0].get('running_id')
                page.evaluate("switchView('scheduled')")
                page.wait_for_function("document.getElementById('view-scheduled').classList.contains('active')")
                release.set()
                page.wait_for_function("scheduledTasks[0].runs[0].status==='success'", timeout=20000)
                stage('restart_background_polling')
                # Read-only rendering fixtures cover repeated failed resumes and
                # legacy records without changing persistence or sending requests.
                calls_before_time_fixtures = len(calls)
                page.evaluate("""() => {
                  window.savedTimeTasks = structuredClone(scheduledTasks);
                  scheduledTasks[0].runs = [{id:'time-fixture', status:'failed', error:'generation_failed',
                    started_at:'2026-12-11T23:36:55+00:00', resumed_at:'2026-12-13T00:09:07+00:00',
                    finished_at:'2026-12-13T00:09:10+00:00'}];
                  renderScheduledTasks();
                }""")
                assert page.locator('#scheduledList article > [data-run-time=latest] time').get_attribute('datetime') == '2026-12-13T00:09:07+00:00'
                page.evaluate("scheduledTasks[0].runs[0].resumed_at='2026-12-13T01:00:00+00:00'; renderScheduledTasks()")
                assert page.locator('#scheduledList article > [data-run-time=latest] time').get_attribute('datetime') == '2026-12-13T01:00:00+00:00'
                page.evaluate("delete scheduledTasks[0].runs[0].resumed_at; delete scheduledTasks[0].runs[0].finished_at; renderScheduledTasks()")
                assert page.locator('#scheduledList article > [data-run-time=latest] time').get_attribute('datetime') == '2026-12-11T23:36:55+00:00'
                page.evaluate('scheduledTasks=savedTimeTasks; renderScheduledTasks()')
                assert len(calls) == calls_before_time_fixtures
                # Opening an expired one-time editor must use now +1h, not the
                # old run_at; opening/cancelling never writes the saved task.
                persisted = tasks.tasks()[0]
                page.evaluate("scheduledTasks[0].schedule='once'; scheduledTasks[0].run_at='2000-01-01T00:00:00Z'; editScheduledTask(scheduledTasks[0].id)")
                delta = page.evaluate("new Date(stEl('RunAt').value).getTime()-Date.now()")
                assert 3540000 <= delta <= 3600000
                assert tasks.task_detail(persisted['id']) == persisted
                custom = '2099-01-02T12:34'
                page.locator('#scheduledRunAt').fill(custom)
                page.evaluate('loadScheduledTasks(true)')
                page.wait_for_function('!scheduledLoading')
                assert page.locator('#scheduledRunAt').input_value() == custom
                page.evaluate('newScheduledTask()')
                # Local report: hidden generation fields must not block native
                # form validation. Save and execute only local inventory counts.
                for kind in ('model_report', 'health_report', 'cost_report'):
                    page.locator('#scheduledType').select_option(kind)
                    assert not page.locator('#scheduledPrompt').is_visible()
                page.evaluate('''() => { const toast = window.showToast; window.reportMessages = [];
                    window.showToast = (...args) => { window.reportMessages.push(args[0]); return toast(...args); }; }''')
                page.locator('#scheduledType').select_option('inventory_report')
                assert not page.locator('#scheduledVendor').is_visible()
                assert not page.locator('#scheduledPrompt').is_visible()
                page.locator('#scheduledName').fill('Local inventory report')
                page.locator('#scheduledOutput').fill(str(folder))
                page.locator('#scheduledSave').click()
                page.wait_for_function('scheduledTasks.length===2')
                report = next(t for t in tasks.tasks() if t['type'] == 'inventory_report')
                report_card = page.locator('[data-task-id="' + report['id'] + '"]')
                page.once('dialog', lambda dialog: dialog.dismiss())
                report_card.locator('[data-action=run]').click()
                assert not tasks.task_detail(report['id'])['runs']
                page.once('dialog', lambda dialog: dialog.accept())
                report_card.locator('[data-action=run]').click()
                page.wait_for_function("id => scheduledTasks.find(t=>t.id===id)?.runs[0]?.status==='success'", arg=report['id'])
                report_run = tasks.task_detail(report['id'])['runs'][0]
                page.evaluate('loadScheduledTasks(true)')
                assert page.evaluate("reportMessages.filter(m=>m.includes('Local inventory report')).length") == 1
                assert Path(report_run['files'][0]['path']).read_text().startswith('# AI Switch')
                assert len(calls) == calls_before_time_fixtures
                # Text fields select verified targets and persist protocol.
                stage('edit_hour_local_report')
                page.evaluate('newScheduledTask()')
                page.locator('#scheduledType').select_option('speak')
                assert page.locator('#scheduledModel').input_value() == 'tts-1-hd'
                assert not page.locator('#scheduledTemplate').is_visible()
                assert not page.locator('#scheduledNotify').is_checked()
                page.locator('#scheduledType').select_option('text')
                assert page.locator('#scheduledModel').input_value() == 'text-local'
                assert page.locator('#scheduledEndpoint').input_value() == 'openai_chat'
                assert not page.locator('#scheduledSize').is_visible()
                page.locator('#scheduledName').fill('Text batch')
                page.locator('#scheduledPrompt').fill('Write A\nWrite B')
                page.locator('#scheduledTemplate').fill('Title:\n{{content}}')
                assert page.locator('#scheduledPreview').text_content() == 'Title:\nWrite A'
                page.locator('#scheduledOutput').fill(str(folder))
                page.locator('#scheduledSave').click()
                page.wait_for_function('scheduledTasks.length===3')
                text_task = next(t for t in tasks.tasks() if t['type'] == 'text')
                assert text_task['endpoint'] == 'openai_chat' and text_task['prompt'] == 'Write A\nWrite B'
                page.locator('[data-task-id="' + text_task['id'] + '"] [data-action=edit]').click()
                assert page.locator('#scheduledType').is_disabled()
                assert page.locator('#scheduledType').input_value() == 'text'
                assert page.locator('#scheduledTemplate').input_value() == 'Title:\n{{content}}'
                assert 3540000 <= page.evaluate("new Date(stEl('RunAt').value).getTime()-Date.now()") <= 3600000
                assert len(calls) == calls_before_time_fixtures
                page.once('dialog', lambda dialog: dialog.accept())
                page.locator('[data-task-id="' + text_task['id'] + '"] [data-action=run]').click()
                page.wait_for_function("id => scheduledTasks.find(t=>t.id===id)?.runs[0]?.status==='success'", arg=text_task['id'])
                text_run = tasks.task_detail(text_task['id'])['runs'][0]
                assert len(text_run['files']) == 2 and all(Path(f['path']).read_text() == '# Local text result' for f in text_run['files'])
                assert len(calls) == calls_before_time_fixtures + 2
                assert [call[2]['messages'][0]['content'] for call in calls[-2:]] == ['Title:\nWrite A', 'Title:\nWrite B']
                assert errors == []
                stage('text_batch')
                page.evaluate('newScheduledTask()')
                page.locator('#scheduledType').select_option('inspection_report')
                assert not page.locator('#scheduledVendor').is_visible()
                assert not page.locator('#scheduledPrompt').is_visible()
                assert not page.locator('#scheduledNotify').is_checked()
                page.locator('#scheduledTimezone').fill('UTC')
                page.locator('#scheduledName').fill('Local review')
                page.locator('#scheduledOutput').fill(str(folder))
                page.locator('#scheduledSave').click()
                page.wait_for_function("scheduledTasks.some(t=>t.type==='inspection_report')")
                review = next(t for t in tasks.tasks() if t['type'] == 'inspection_report')
                card = page.locator('[data-task-id="' + review['id'] + '"]')
                page.once('dialog', lambda dialog: dialog.accept())
                card.locator('[data-action=run]').click()
                page.wait_for_function("id => scheduledTasks.find(t=>t.id===id)?.runs[0]?.status==='success'", arg=review['id'])
                report = Path(tasks.task_detail(review['id'])['runs'][0]['files'][0]['path']).read_text()
                assert '(UTC)' in report and '首次建立基线' in report
                card.locator('[data-action=edit]').click()
                assert page.locator('#scheduledTimezone').input_value() == 'UTC'
                assert 3540000 <= page.evaluate("new Date(stEl('RunAt').value).getTime()-Date.now()") <= 3600000
                assert len(calls) == calls_before_time_fixtures + 2 and not errors
                stage('inspection_report')
                for kind, marker in [('pricing_report', '定价覆盖巡检'), ('gateway_report', '网关路由日报')]:
                    page.evaluate('newScheduledTask()')
                    page.locator('#scheduledType').select_option(kind)
                    assert page.locator('#scheduledTimezone').is_visible() == (kind == 'gateway_report')
                    assert not page.locator('#scheduledPrompt').is_visible()
                    page.locator('#scheduledName').fill(kind)
                    page.locator('#scheduledOutput').fill(str(folder))
                    page.locator('#scheduledSave').click()
                    page.wait_for_function('k => scheduledTasks.some(t=>t.type===k)', arg=kind)
                    ident = next(t['id'] for t in tasks.tasks() if t['type'] == kind)
                    card = page.locator(f'[data-task-id="{ident}"]')
                    page.once('dialog', lambda dialog: dialog.accept())
                    card.locator('[data-action=run]').click()
                    page.wait_for_function("id => scheduledTasks.find(t=>t.id===id)?.runs[0]?.status==='success'", arg=ident)
                    assert marker in Path(tasks.task_detail(ident)['runs'][0]['files'][0]['path']).read_text()
                    card.locator('[data-action=edit]').click()
                    if kind == 'gateway_report':
                        page.locator('#scheduledRunAt').fill(custom)
                    with page.expect_request(lambda r: r.method == 'PUT' and r.url.endswith('/'+ident)) as saving:
                        page.locator('#scheduledSave').click()
                    page.wait_for_function('!scheduledEditing && !scheduledLoading')
                    sent = saving.value.post_data_json
                    saved = tasks.task_detail(ident)
                    if kind == 'gateway_report':
                        assert tasks._date(sent['run_at']) == tasks._date(saved['next_run_at'])
                    else:
                        assert 'run_at' not in sent
                        delta = tasks._date(saved['next_run_at']) - tasks._date(saved['updated_at'])
                        assert 3595 < delta.total_seconds() <= 3600
                assert len(calls) == calls_before_time_fixtures + 2 and not errors
                stage('ops_reports_and_save_time')
            finally:
                browser.close()
    finally:
        release.set()
        tasks._stop.set()
        if tasks._thread: tasks._thread.join(timeout=5)
        server.shutdown(); server.server_close()
        upstream.shutdown(); upstream.server_close()
        stage('cleanup')


if __name__ == '__main__':
    import tempfile
    with tempfile.TemporaryDirectory(prefix='scheduled-browser-') as directory:
        with pytest.MonkeyPatch.context() as patch:
            run(patch, Path(directory))
    print('PASS: scheduled task UI, fee cancellation, directory picker, real minute timer, local provider, image save, persistence, pause/edit/delete, mobile; zero real provider calls')
