import logging
import threading
import time

import pytest

from core import monitoring


def test_register_redacts_fields_tracks_events_and_expires_heartbeat(monkeypatch):
    item = monitoring.upsert_agent('agent-1', {
        'name': 'Builder', 'backend': 'pi', 'task': 'token=verysecret processing',
        'progress': 'Bearer abc.def', 'status': 'working',
    })
    assert item['status'] == 'working'
    detail = monitoring.get_agent('agent-1')
    assert 'verysecret' not in detail['task']
    assert 'abc.def' not in detail['progress']
    assert len(detail['events']) == 1

    original_time = time.time
    monkeypatch.setattr(monitoring.time, 'time', lambda: original_time() + 600)
    assert monitoring.get_agent('agent-1')['status'] == 'interrupted'
    assert monitoring.get_agent('agent-1')['stale'] is True


def test_commands_require_valid_transition_and_agent_acknowledgement():
    monitoring.upsert_agent('agent-2', {'name': 'Worker', 'status': 'waiting'})
    command = monitoring.command_agent('agent-2', 'continue')
    assert command['state'] == 'pending'
    assert monitoring.pending_commands('agent-2') == [command]
    assert monitoring.command_agent('agent-2', 'continue')['id'] == command['id']
    ack = monitoring.acknowledge('agent-2', command['id'], 'accepted')
    assert ack['state'] == 'accepted'
    assert monitoring.get_agent('agent-2')['status'] == 'waiting'
    assert monitoring.get_agent('agent-2')['active_command']['state'] == 'accepted'
    assert monitoring.acknowledge('agent-2', command['id'], 'completed')['state'] == 'completed'
    assert monitoring.get_agent('agent-2')['status'] == 'waiting'
    assert monitoring.get_agent('agent-2')['active_command'] is None
    monitoring.upsert_agent('agent-2', {'status':'waiting'})
    resumed=monitoring.command_agent('agent-2','continue')
    monitoring.acknowledge('agent-2',resumed['id'],'accepted')
    monitoring.upsert_agent('agent-2',{'status':'working','progress':'resumed'})
    assert monitoring.get_agent('agent-2')['active_command'] is None
    assert monitoring.command_agent('agent-2','end')['command']=='end'
    monitoring.upsert_agent('agent-2', {'status':'completed'})
    assert monitoring.get_agent('agent-2')['status'] == 'completed'
    with pytest.raises(RuntimeError, match='invalid_transition'):
        monitoring.acknowledge('agent-2', command['id'], 'rejected')


def test_terminal_agent_status_cannot_be_reopened():
    monitoring.upsert_agent('agent-3', {'name': 'Finished', 'status': 'completed'})
    with pytest.raises(RuntimeError, match='invalid_transition'):
        monitoring.upsert_agent('agent-3', {'status': 'working'})
    with pytest.raises(RuntimeError, match='invalid_transition'):
        monitoring.command_agent('agent-3', 'end')


def test_rejected_end_ack_restores_the_reported_agent_state():
    monitoring.upsert_agent('agent-rejected-end', {'name':'Worker','status':'waiting'})
    command=monitoring.command_agent('agent-rejected-end','end')
    monitoring.upsert_agent('agent-rejected-end', {'status':'running'})
    monitoring.acknowledge('agent-rejected-end',command['id'],'accepted')
    assert monitoring.get_agent('agent-rejected-end')['status']=='ending'
    monitoring.acknowledge('agent-rejected-end',command['id'],'rejected')
    assert monitoring.get_agent('agent-rejected-end')['status']=='running'


def test_browser_liveness_does_not_revive_a_stalled_server_turn(monkeypatch):
    from core import monitor_sessions

    now = time.time()
    monkeypatch.setattr(monitor_sessions.time, 'time', lambda: now)
    stream = monitor_sessions.observe(iter(['event: ready\ndata: {}\n\n']), 'stalled',
                                      {'backend': 'web_chat'}, logging.getLogger())
    try:
        next(stream)
        assert monitor_sessions.list_sessions('stalled')[0]['status'] == 'running'
        now += monitor_sessions.ACTIVE_SECONDS + 1
        monitor_sessions.update({'session_ids': ['stalled']})
        item = monitor_sessions.list_sessions('stalled')[0]
        assert (item['status'], item['stale'], item['active']) == ('interrupted', True, False)
    finally:
        stream.close()


def test_chat_session_registry_keeps_metadata_only_and_marks_stale(monkeypatch):
    from core import monitor_sessions

    original_time = time.time
    monitor_sessions.update({'session_id':'chat-test_1', 'status':'open', 'messages':'private prompt must not persist'})
    item = monitor_sessions.list_sessions('chat-test_1')[0]
    assert item['status'] == 'open'
    assert 'messages' not in item
    monkeypatch.setattr(monitor_sessions.time, 'time', lambda: original_time() + 300)
    assert monitor_sessions.list_sessions('chat-test_1')[0]['status'] == 'interrupted'


def test_chat_stream_owns_running_completion_and_real_gateway_route(monkeypatch):
    from core import monitor_sessions
    from core import data

    vendor = data.add_vendor('Actual routed vendor', 'custom', 'https://actual.example/v1', force_new=True)
    key = data.add_key(vendor['id'], 'Actual route key', 'never-return-this-secret')
    stream = iter([
        'event: ready\ndata: {}\n\n',
        'event: done\ndata: ' + __import__('json').dumps({
            'actual_vendor_id':str(vendor['id']), 'actual_key_id':str(key['id']), 'actual_model':'routed-model'
        }) + '\n\n'
    ])
    observed = monitor_sessions.observe(stream, 'gateway-session',
        {'backend':'gateway_group', 'group_id':'group-1', 'model':'public-model'}, __import__('logging').getLogger())
    assert 'event: ready' in next(observed)
    assert monitor_sessions.list_sessions('gateway-session')[0]['status'] == 'running'
    assert 'event: done' in next(observed)
    item = monitor_sessions.list_sessions('gateway-session', history=True)[0]
    assert item['status'] == 'open' and item['last_result'] == 'completed'
    assert (item['actual_vendor'], item['actual_key'], item['actual_model']) == (
        'Actual routed vendor', 'Actual route key', 'routed-model')
    assert len(item['events']) == 3
    assert 'never-return-this-secret' not in str(item)


def test_browser_heartbeat_cannot_forge_running_route_or_resurrect_closed_session():
    from core import monitor_sessions

    monitor_sessions.update({'session_id':'client-session', 'status':'open', 'vendor_id':'forged', 'key_id':'forged'})
    item=monitor_sessions.list_sessions('client-session')[0]
    assert item['status'] == 'open'
    assert item['actual_vendor_id'] is None
    monitor_sessions.update({'session_id':'client-session', 'status':'closed'})
    monitor_sessions.update({'session_id':'client-session', 'status':'open'})
    assert monitor_sessions.list_sessions('client-session')[0]['status'] == 'closed'


def test_session_route_attribution_survives_later_failed_turn_and_history_is_bounded():
    from core import data, monitor_sessions
    import logging

    vendor=data.add_vendor('Retained route vendor', 'custom', 'https://retained.example/v1', force_new=True)
    key=data.add_key(vendor['id'], 'Retained route key', 'route-secret')
    target={'backend':'web_chat','model':'m','vendor_id':str(vendor['id']),'key_id':str(key['id'])}
    monitor_sessions.update({'session_id':'retained-route','status':'open'})
    def complete():
        yield 'event: done\ndata: {}\n\n'
    list(monitor_sessions.observe(complete(), 'retained-route', target, logging.getLogger()))
    def fail():
        yield 'event: error\ndata: {"message":"safe"}\n\n'
    list(monitor_sessions.observe(fail(), 'retained-route', target, logging.getLogger()))
    item=monitor_sessions.list_sessions('retained-route', history=True)[0]
    assert item['status']=='interrupted'
    assert (item['actual_vendor'], item['actual_key'])==('Retained route vendor','Retained route key')
    assert [event['status'] for event in item['events']]==['open','running','completed','running','interrupted']
    assert 'route-secret' not in str(item)


def test_monitoring_api_auth_controls_and_read_only(monkeypatch):
    from app import app
    from core import data

    app.config['TESTING'] = True
    monkeypatch.setattr(data, 'get_settings', lambda: {'access_token': 'monitor-test-token'})
    client = app.test_client()
    assert client.get('/api/monitoring/tasks').status_code == 401
    headers = {'Authorization': 'Bearer monitor-test-token'}
    assert client.get('/api/monitoring/tasks', headers=headers).status_code == 200
    assert client.post('/api/monitoring/agents', json={'id': 'api-agent', 'name': 'API worker',
                       'status': 'waiting'}, headers=headers).status_code == 202
    queued = client.post('/api/monitoring/agents/api-agent/commands', json={'command': 'continue'}, headers=headers)
    assert queued.status_code == 202
    assert client.get('/api/monitoring/agents/api-agent/commands', headers=headers).get_json()['items'][0]['id'] == queued.get_json()['id']
    assert client.get('/api/monitoring/agents/api-agent', headers=headers).status_code == 200
    import app as app_module
    monkeypatch.setattr(app_module, 'is_read_only', lambda: True)
    assert client.post('/api/monitoring/agents/api-agent/commands', json={'command': 'end'}, headers=headers).status_code == 403
    assert client.post('/api/monitoring/sessions', json={'session_id':'read-only-session'}, headers=headers).status_code == 403
    assert client.post('/api/monitoring/sessions/native-id/instructions', json={'text':'run'}, headers=headers).status_code == 403


def test_session_instruction_api_validates_and_reports_client_ack(monkeypatch):
    from app import app
    from core import data
    import core.native_monitoring as native

    app.config['TESTING']=True
    monkeypatch.setattr(data, 'get_settings', lambda: {})
    monkeypatch.setattr(native, 'send_native_instruction', lambda session_id,text: {
        'session_id':session_id,'client':'opencode','state':'accepted'})
    client=app.test_client()
    assert client.post('/api/monitoring/sessions/s1/instructions', json={'text':' '}).status_code == 400
    response=client.post('/api/monitoring/sessions/s1/instructions', json={'text':'Do this'})
    assert response.status_code == 202
    assert response.json == {'session_id':'s1','client':'opencode','state':'accepted'}


def test_unified_tasks_filters_and_unsupported_continue_have_no_side_effects(monkeypatch):
    from app import app
    from core import data, quality_jobs

    app.config['TESTING'] = True
    monkeypatch.setattr(data, 'get_settings', lambda: {})
    client = app.test_client()
    monitoring.upsert_agent('visible-agent', {'name': 'Visible', 'status': 'queued'})
    monitoring.upsert_agent('working-agent', {'status': 'working'})
    monitoring.upsert_agent('blocked-agent', {'status': 'blocked'})
    assert client.get('/api/monitoring/tasks?status=queued').get_json()['items'][0]['id'] == 'visible-agent'
    assert [row['id'] for row in client.get('/api/monitoring/tasks?status=running').json['items']] == ['working-agent']
    assert [row['id'] for row in client.get('/api/monitoring/tasks?status=waiting').json['items']] == ['blocked-agent']
    unsupported = client.post('/api/monitoring/tasks/quality/nonexistent/commands', json={'command': 'continue'})
    assert unsupported.status_code == 400
    assert not quality_jobs.list_jobs()
    assert client.get('/api/monitoring/tasks?status=bogus').status_code == 400


def test_running_quality_task_can_be_cancelled_through_monitoring(monkeypatch):
    from app import app
    from core import quality_jobs

    entered, release = threading.Event(), threading.Event()

    def evaluate(*args, **kwargs):
        entered.set()
        release.wait(5)
        return {}

    monkeypatch.setattr(quality_jobs, '_jobs', {})
    monkeypatch.setattr(quality_jobs, 'evaluate_model_quality', evaluate)
    job = quality_jobs.start_job('local-fixture', '1', 'fake-model')
    client = app.test_client()
    end_url = '/api/monitoring/tasks/quality/' + job['id'] + '/commands'
    try:
        assert entered.wait(2)
        result = client.post(end_url, json={'command': 'end'})
        assert result.status_code == 202 and result.json['task_status'] == 'cancelled'
        assert client.post(end_url, json={'command': 'end'}).status_code == 409
    finally:
        release.set()


def test_monitoring_sessions_api_requires_auth_and_returns_safe_session_metadata(monkeypatch):
    from app import app
    from core import data

    app.config['TESTING'] = True
    monkeypatch.setattr(data, 'get_settings', lambda: {'access_token':'session-monitor-token'})
    client=app.test_client()
    assert client.get('/api/monitoring/sessions').status_code == 401
    headers={'Authorization':'Bearer session-monitor-token'}
    saved=client.post('/api/monitoring/sessions', headers=headers, json={
        'session_id':'browser-session-1', 'status':'open', 'model':'model-a',
        'vendor_id':'missing', 'key_id':'secret-id', 'message':'must never be returned'})
    assert saved.status_code == 202
    detail=client.get('/api/monitoring/sessions/browser-session-1', headers=headers)
    assert detail.status_code == 200
    assert detail.get_json()['status']=='open'
    assert detail.get_json()['events']
    assert 'message' not in detail.get_json()


def test_session_aggregation_names_vendor_key_without_returning_credentials(monkeypatch):
    from app import app
    from core import data

    vendor=data.add_vendor('Monitor fixture vendor', 'custom', 'https://monitor.example/v1', force_new=True)
    key=data.add_key(vendor['id'], 'Monitor key label', 'secret-monitor-only')
    from core import monitor_sessions
    import json
    import logging
    observed=monitor_sessions.observe(iter(['event: done\ndata: '+json.dumps({})+'\n\n']),
        'keyed-session', {'backend':'web_chat', 'vendor_id':str(vendor['id']),
                          'key_id':str(key['id']), 'model':'m'}, logging.getLogger())
    list(observed)
    client=app.test_client()
    response=client.get('/api/monitoring/sessions')
    body=response.get_json()
    session=next(item for item in body['items'] if item['session_id']=='keyed-session')
    group=next(item for item in body['groups'] if item['vendor']=='Monitor fixture vendor')
    assert session['actual_key']=='Monitor key label'
    assert group['key']=='Monitor key label' and group['session_count']==1 and group['running_count']==0
    assert 'secret-monitor-only' not in response.get_data(as_text=True)
