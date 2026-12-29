"""Scheduler recovery checks with no real model calls or persistence."""
import threading

from core import scheduler, health_checker as health, data, providers, downstream
import backends


def test_resume_starts_missing_thread(monkeypatch):
    calls = []
    monkeypatch.setattr(data, 'get_settings', lambda: {'health_check_enabled': True})
    monkeypatch.setattr(scheduler, '_pause', threading.Event())
    monkeypatch.setattr(scheduler, '_wake', threading.Event())
    monkeypatch.setattr(scheduler, 'start_scheduler', lambda: calls.append('start'))
    monkeypatch.setattr(scheduler, 'get_status', lambda: {})
    scheduler._pause.set()
    scheduler.resume_scheduler()
    assert calls == ['start']
    assert not scheduler._pause.is_set()
    assert scheduler._wake.is_set()


def test_restart_does_not_stop_live_scheduler(monkeypatch):
    calls = []
    monkeypatch.setattr(scheduler, '_wake', threading.Event())
    monkeypatch.setattr(scheduler, 'start_scheduler', lambda: calls.append('start'))
    monkeypatch.setattr(scheduler, 'stop_scheduler', lambda: calls.append('stop'))
    scheduler.restart_scheduler()
    assert calls == ['start']


def test_startup_and_dispatch_do_not_wait_two_hours(monkeypatch):
    stop = threading.Event()
    waits, runs = [], []
    class Wake:
        def wait(self, seconds):
            waits.append(seconds)
            if len(waits) == 2:
                stop.set()
        def clear(self):
            pass
    monkeypatch.setattr(scheduler, '_stop', stop)
    monkeypatch.setattr(scheduler, '_pause', threading.Event())
    monkeypatch.setattr(scheduler, '_wake', Wake())
    monkeypatch.setattr(scheduler, '_state', {})
    monkeypatch.setattr(scheduler, '_maybe_notify_budgets', lambda: None)
    monkeypatch.setattr(data, 'get_settings', lambda: {'health_check_enabled': True, 'check_interval_seconds': 7200})
    monkeypatch.setattr(scheduler, 'run_health_check', lambda **kw: runs.append(kw))
    scheduler._loop()
    assert waits == [5, 60]
    assert runs == [{'source': 'scheduled', 'include_disabled': True, 'only_due': True}]


def test_due_round_prioritizes_old_work_and_skips_vendor_network(monkeypatch):
    vendors = [{'id': 'v', 'keys': [{'id': x} for x in ('recent', 'old', 'new')]},
               {'id': 'skip', 'keys': [{'id': 'k', 'skip_health_monitoring': True}]},
               {'id': 'future', 'keys': [{'id': 'k'}]}]
    cache = {'v:recent': {'checked_at': '2026-11-16T00:00:00+00:00'},
             'v:old': {'checked_at': '2026-11-12T00:00:00+00:00'},
             'future:k': {'vendor_id': 'future', 'key_id': 'k', 'next_check_at': '2099-01-01T00:00:00+00:00'}}
    probes, availability = [], []
    def check(vid, kid, **kw):
        probes.append(kid)
        return {'vendor_id': vid, 'key_id': kid, 'healthy': True}
    monkeypatch.setattr(health, 'get_vendors', lambda: vendors)
    monkeypatch.setattr(health, 'get_settings', lambda: {})
    monkeypatch.setattr(health, '_load_cache', lambda: cache.copy())
    monkeypatch.setattr(health, '_save_cache', lambda _: None)
    monkeypatch.setattr(health, 'update_keys_data_bulk', lambda _: None)
    monkeypatch.setattr(health, 'check_key_health', check)
    monkeypatch.setattr(backends, 'reconcile_all_async', lambda: None)
    monkeypatch.setattr(downstream, 'rebuild_all_downstream_routes', lambda: None)
    monkeypatch.setattr(data, 'update_vendor_availability_bulk', lambda *a, **kw: None)
    monkeypatch.setattr(providers, 'check_vendor_availability', lambda v: availability.append(v['id']) or {})
    health.check_all_keys(only_due=True, concurrency=1)
    assert probes == ['new', 'old', 'recent']
    assert availability == ['v']
