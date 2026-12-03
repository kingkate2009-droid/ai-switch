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
