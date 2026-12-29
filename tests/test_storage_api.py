from app import app


def test_health_status_exposes_thread_and_storage_state():
    app.config["TESTING"] = True
    response = app.test_client().get("/api/health/monitor/status")
    assert response.status_code == 200
    body = response.get_json()
    assert "thread_alive" in body
    assert "storage" in body
    assert body["storage"]["responsive"] is True


def test_diagnostics_exposes_storage_probe_without_secrets():
    app.config["TESTING"] = True
    response = app.test_client().get("/api/diagnostics")
    assert response.status_code == 200
    body = response.get_json()
    storage = body["data"]["storage"]
    assert storage["responsive"] is True
    assert "path" in storage


def test_probe_or_settings_failure_does_not_report_disabled_defaults(monkeypatch):
    from core import data, scheduler
    client = app.test_client()
    monkeypatch.setattr(data, 'get_vendors', lambda: (_ for _ in ()).throw(AssertionError('inventory read')))
    for available in (False, True):
        probe = dict(readable=available, responsive=available)
        monkeypatch.setattr(data, 'get_storage_status', lambda: probe)
        def fail_settings():
            assert available
            raise RuntimeError('private details')
        with monkeypatch.context() as m:
            m.setattr(data, 'get_settings', fail_settings)
            status = scheduler.get_status(storage_status=probe)
            assert status['enabled'] is None and status['interval_seconds'] is None
            assert status['state'] == 'storage_unavailable' and 'private details' not in str(status)
        with monkeypatch.context() as m:
            m.setattr(data, 'get_storage_status', lambda: dict(readable=False, responsive=False))
            assert client.get('/api/health/monitor/status').get_json()['state'] == 'storage_unavailable'
    monkeypatch.setattr(data, 'get_settings', lambda: dict(health_check_enabled=True, check_interval_seconds=7200))
    status = scheduler.get_status(storage_status=probe)
    assert status['enabled'] is True and status['interval_seconds'] == 7200
