import json
import sqlite3
import time
import pytest

from core import native_monitoring


def test_opencode_sessions_are_scoped_to_live_tabs_and_resolve_safe_vendor_labels(tmp_path, monkeypatch):
    path = tmp_path / 'opencode.db'
    db = sqlite3.connect(path)
    db.execute('CREATE TABLE session_v2 (id TEXT, title TEXT, directory TEXT, model TEXT, '
               'time_created INTEGER, time_updated INTEGER, time_idle INTEGER, idle_outcome TEXT, '
               'time_archived INTEGER)')
    now = 1_800_000_000
    db.execute('INSERT INTO session_v2 VALUES (?,?,?,?,?,?,?,?,?)',
               ('ses_live', 'Project task', '/work/project',
                json.dumps({'id':'model-x','providerID':'provider-x'}),
                int((now - 1000) * 1000), int((now - 50) * 1000), int((now - 50) * 1000), None, None))
    db.execute('INSERT INTO session_v2 VALUES (?,?,?,?,?,?,?,?,?)',
               ('ses_idle', 'Idle task', '/work/idle', '{}', int((now - 900) * 1000),
                int((now - 400) * 1000), int((now - 400) * 1000), 'succeeded', None))
    db.commit()
    db.close()

    monkeypatch.setattr(native_monitoring, '_provider_identity', lambda provider: {
        'vendor_id':'12', 'vendor_name':'Safe vendor', 'key_id':'3', 'key_name':'Key label'
    } if provider == 'provider-x' else {})
    rows = native_monitoring.opencode_sessions(db_path=path, now=now,
        session_ids={'ses_live'}, foreground_ids={'ses_live'})
    assert [row['session_id'] for row in rows] == ['ses_live']
    assert rows[0]['status'] == 'running' and rows[0]['active'] is True
    assert rows[0]['title'] == 'Project task' and rows[0]['model'] == 'model-x'
    assert (rows[0]['vendor_id'], rows[0]['key_id'], rows[0]['vendor_name'], rows[0]['key_name']) == (
        '12', '3', 'Safe vendor', 'Key label')
    assert not any('message' in key or 'credential' in key for row in rows for key in row)


def test_codex_turns_become_tasks_only_when_recent_and_parent_rollouts_are_sessions(tmp_path):
    home = tmp_path / 'codex'
    rollout_dir = home / 'sessions/2026/11/25'
    rollout_dir.mkdir(parents=True)
    db_path = home / 'thread_history_1.sqlite'
    db = sqlite3.connect(db_path)
    db.execute('CREATE TABLE thread_turns (thread_id TEXT, status TEXT, started_at INTEGER)')
    now = time.time()
    db.executemany('INSERT INTO thread_turns VALUES (?,?,?)', [
        ('codex_parent', 'inProgress', int(now - 30)),
        ('codex_child', 'inProgress', int(now - 30)),
        ('codex_old', 'inProgress', int(now - 4 * 60 * 60)),
    ])
    db.commit()
    db.close()
    state_db = sqlite3.connect(home / 'state_5.sqlite')
    state_db.execute('CREATE TABLE threads (id TEXT, thread_source TEXT, model_provider TEXT, archived INTEGER)')
    state_db.executemany('INSERT INTO threads VALUES (?,?,?,?)', [
        ('codex_parent','user','codex-provider',0),
        ('codex_child','subagent','codex-provider',0),
    ])
    state_db.commit()
    state_db.close()
    for ident, parent in [('codex_parent', None), ('codex_child', 'codex_parent')]:
        payload = {'id':ident, 'session_id':'codex_parent', 'cwd':'/work/project',
                   'timestamp':now, 'originator':'codex_test'}
        if parent:
            payload['parent_thread_id'] = parent
        (rollout_dir / f'rollout-{ident}.jsonl').write_text(
            json.dumps({'type':'session_meta','timestamp':now,'payload':payload}) + '\n')
    rows = native_monitoring.codex_sessions(home=home, now=now, session_ids={'codex_parent','codex_child'})
    by_id = {row['session_id']:row for row in rows}
    assert by_id['codex_parent']['status'] == 'running'
    assert by_id['codex_child']['status'] == 'running'
    assert by_id['codex_child']['active'] is True  # active agent, excluded from user session inventory
    assert by_id['codex_child']['source'] == 'codex_agent'
    assert by_id['codex_child']['parent_session_id'] == 'codex_parent'


def test_provider_index_uses_adapter_ids_and_never_exposes_secret(monkeypatch):
    vendor = {'id':'42','name':'Safe vendor','provider':'openai','keys':[{
        'id':'7','name':'Key label','api_key':'super-secret-must-not-escape'
    }]}
    from backends.codex_cli import _key_provider_id
    from backends.opencode import OpenCodeAdapter
    monkeypatch.setattr('core.data.get_vendors', lambda: [vendor])
    native_monitoring._PROVIDER_CACHE = None
    native_monitoring._PROVIDER_CACHE_STAMP = None
    codex_pid = _key_provider_id(vendor, vendor['keys'][0])
    opencode_pid = OpenCodeAdapter._key_provider_id(vendor, vendor['keys'][0])
    for provider_id in (codex_pid, opencode_pid):
        identity = native_monitoring._provider_identity(provider_id)
        assert identity == {'vendor_id':'42','vendor_name':'Safe vendor','key_id':'7','key_name':'Key label'}
    assert 'super-secret-must-not-escape' not in repr(identity)


def test_opencode_live_sessions_intersect_tabs_and_foreground(tmp_path, monkeypatch):
    path = tmp_path / 'opencode.db'
    db = sqlite3.connect(path)
    db.execute('CREATE TABLE session_v2 (id TEXT, title TEXT, directory TEXT, model TEXT, '
               'time_created INTEGER, time_updated INTEGER, time_idle INTEGER, idle_outcome TEXT, '
               'time_archived INTEGER)')
    now = time.time()
    db.executemany('INSERT INTO session_v2 VALUES (?,?,?,?,?,?,?,?,?)', [
        ('ses_one','One','/work','{}',int(now*1000),int(now*1000),None,None,None),
        ('ses_two','Two','/work','{}',int(now*1000),int(now*1000),None,None,None),
    ])
    db.commit()
    db.close()
    monkeypatch.setattr(native_monitoring, '_opencode_tabs', lambda: {'ses_one','ses_two'})
    monkeypatch.setattr(native_monitoring, '_opencode_live_statuses', lambda: {
        'ses_one': {'type':'running'}, 'ses_three': {'type':'running'}})
    rows = native_monitoring.opencode_sessions(db_path=path)
    assert [row['session_id'] for row in rows] == ['ses_one', 'ses_two']
    assert {row['session_id']:row['status'] for row in rows} == {'ses_one':'running','ses_two':'open'}


def test_active_codex_turn_is_present_in_unified_task_list(monkeypatch):
    from core import monitoring

    monkeypatch.setattr('core.native_monitoring.native_jobs', lambda: [{
        'id':'codex-turn', 'source':'codex_agent', 'name':'Codex agent turn', 'task':'/work',
        'status':'running', 'updated_at':'2026-11-25T10:00:00+00:00', 'controls':[],
    }])
    assert any(item['source'] == 'codex_agent' for item in monitoring.monitor_items())


def test_native_instruction_targets_only_open_opencode_session(tmp_path, monkeypatch):
    service_dir=tmp_path/'.local/state/opencode'
    service_dir.mkdir(parents=True)
    (service_dir/'service.json').write_text(json.dumps({
        'pid':__import__('os').getpid(),'url':'http://127.0.0.1:43210','password':'local-pass'
    }))
    monkeypatch.setattr(native_monitoring.Path, 'home', lambda: tmp_path)
    monkeypatch.setattr(native_monitoring, 'native_sessions', lambda: [{
        'session_id':'ses_open','source':'opencode','status':'open'
    }])
    captured={}
    class Response:
        status=200
        def __enter__(self): return self
        def __exit__(self,*args): pass
        def read(self,size): return json.dumps({'data': {
            'id':'msg_accepted','sessionID':'ses_open','type':'user',
            'payload':{'text':'Review this project'},'time':{'created':time.time()},
            'delivery':{'mode':'immediate'}
        }}).encode()
    def opener(request, timeout):
        captured.update(url=request.full_url, method=request.method, body=request.data,
                        auth=request.get_header('Authorization'), timeout=timeout)
        return Response()
    result=native_monitoring.send_native_instruction('ses_open','Review this project',opener=opener)
    assert result == {'session_id':'ses_open','client':'opencode','state':'accepted'}
    assert captured['url'].endswith('/api/session/ses_open/prompt') and captured['method']=='POST'
    assert json.loads(captured['body']) == {'text':'Review this project'}
    assert captured['auth'].startswith('Basic ') and captured['timeout']==15
    with pytest.raises(LookupError, match='session_not_open'):
        native_monitoring.send_native_instruction('ses_closed','Do work',opener=opener)


@pytest.mark.parametrize('body', [b'<html>fallback</html>', b'{"data":{}}', b'{"error":"rejected"}'])
def test_native_instruction_requires_structured_admission_receipt(tmp_path, monkeypatch, body):
    service_dir=tmp_path/'.local/state/opencode'
    service_dir.mkdir(parents=True)
    (service_dir/'service.json').write_text(json.dumps({
        'pid':__import__('os').getpid(),'url':'http://127.0.0.1:43210'
    }))
    monkeypatch.setattr(native_monitoring.Path, 'home', lambda: tmp_path)
    monkeypatch.setattr(native_monitoring, 'native_sessions', lambda: [{
        'session_id':'ses_open','source':'opencode','status':'open'
    }])
    class Response:
        status=200
        def __enter__(self): return self
        def __exit__(self,*args): pass
        def read(self,size): return body
    with pytest.raises(RuntimeError, match='client_rejected_instruction'):
        native_monitoring.send_native_instruction('ses_open','Do work',opener=lambda *a, **k: Response())


def test_native_instruction_rejects_codex_without_claiming_delivery(monkeypatch):
    monkeypatch.setattr(native_monitoring, 'native_sessions', lambda: [{
        'session_id':'codex-root','source':'codex_cli','status':'open'
    }])
    with pytest.raises(NotImplementedError, match='client_not_supported'):
        native_monitoring.send_native_instruction('codex-root','Do work')


def test_monitoring_api_merges_native_sessions_and_detail(monkeypatch):
    from app import app
    from core import data

    monkeypatch.setattr(data, 'get_settings', lambda: {})
    monkeypatch.setattr('core.native_monitoring.native_sessions', lambda: [{
        'session_id':'native-session', 'backend':'opencode', 'source':'opencode',
        'title':'Local work', 'directory':'/work', 'model':'model-x',
        'status':'open', 'active':True, 'updated_at':'2026-11-25T10:00:00+00:00',
    }])
    client = app.test_client()
    response = client.get('/api/monitoring/sessions')
    assert response.status_code == 200
    assert response.json['total'] >= 1
    assert any(row['session_id'] == 'native-session' for row in response.json['items'])
    detail = client.get('/api/monitoring/sessions/native-session')
    assert detail.status_code == 200
    assert detail.json['source'] == 'opencode'
    assert detail.json['events'][0]['status'] == 'open'


def test_engine_inventory_includes_all_registered_adapters_without_fake_sessions():
    class Adapter:
        def __init__(self, name, installed, running=False):
            self.name = name
            self.display_name = name.upper()
            self.state = {'installed': installed, 'running': running, 'version': '1.2'}
        def get_status(self):
            return self.state

    adapters = {
        'opencode': Adapter('opencode', True, True),
        'codex-cli': Adapter('codex-cli', True),
        'deepseek-harness': Adapter('deepseek-harness', False),
    }
    sessions = [
        {'backend': 'opencode'},
        {'backend': 'codex_cli'},
    ]
    rows = native_monitoring.engine_inventory(adapters, sessions)
    assert [row['id'] for row in rows] == ['codex-cli', 'deepseek-harness', 'opencode']
    by_id = {row['id']: row for row in rows}
    assert by_id['codex-cli']['sessions'] == 1
    assert by_id['opencode']['sessions'] == 1 and by_id['opencode']['running'] is True
    assert by_id['deepseek-harness']['sessions'] == 0
    assert by_id['deepseek-harness']['session_observation'] == 'unavailable'


def test_monitoring_engines_api_covers_registered_engines(monkeypatch):
    from app import app
    from core import data
    from backends import get_all

    monkeypatch.setattr(data, 'get_settings', lambda: {})
    monkeypatch.setattr('core.native_monitoring.native_sessions', lambda: [])
    client = app.test_client()
    response = client.get('/api/monitoring/engines')
    assert response.status_code == 200
    registered = get_all()
    assert response.json['total'] == len(registered)
    assert {item['id'] for item in response.json['items']} == set(registered)
    assert all(item['sessions'] == 0 for item in response.json['items'])
    assert all(item['session_observation'] in {'native', 'unavailable'} for item in response.json['items'])


def test_process_probe_never_signals_windows_console(monkeypatch):
    import os
    from core.process_status import process_alive

    def unexpected_signal(*args):
        raise AssertionError('Windows probes must not send console signals')

    if os.name == 'nt':
        monkeypatch.setattr(os, 'kill', unexpected_signal)
    assert process_alive(os.getpid())
    assert not process_alive(0)
    assert not process_alive(-1)
