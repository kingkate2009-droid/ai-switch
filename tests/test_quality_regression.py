"""Offline regression-state tests; no model or provider requests are made."""
from datetime import datetime, timedelta, timezone

import pytest

from core.quality_benchmarks import BENCHMARK_VERSION, select_cases, suite_id
from core import quality_regression as regression

MISSES = ('deduction', 'literal')

def _record(*, at, profile="quick", repeats=1, failed=(), endpoint="openai_chat",
            settings=None, started_at=None, status="completed"):
    cases = select_cases(profile)
    failed = set(failed)
    rows = []
    for repeat in range(1, repeats + 1):
        for case in cases:
            is_failed = case["id"] in failed
            rows.append({
                "id": case["id"], "repeat": repeat, "category": case["category"],
                "status": "failed" if is_failed else "passed", "correct": not is_failed,
                "attempts": 1, "request_count": 1, "truncated": False,
            })
    checked = datetime(2026, 12, 28, 1, 0, 0, tzinfo=timezone.utc) + timedelta(seconds=at)
    started = checked - timedelta(seconds=1) if started_at is None else started_at
    return {
        "profile": profile, "repeats": repeats, "suite_id": suite_id(profile, repeats),
        "benchmark_version": BENCHMARK_VERSION, "status": status,
        "started_at": started.isoformat(), "checked_at": checked.isoformat(),
        "endpoint": endpoint, "settings": settings or {"temperature": 0},
        "total": len(rows), "completed": len(rows), "results": rows,
    }


def _advance(record, previous=None, marker="route-a"):
    prior = {}
    if previous:
        prior = {"_regression_state": previous, "checked_at": previous.get("through")}
    return regression.advance(record, prior, marker)


def test_two_close_complete_runs_seed_a_fixed_baseline_and_two_shared_losses_confirm():
    state, report = _advance(_record(at=1))
    assert report["status"] == "collecting"
    state, report = _advance(_record(at=3), state)
    assert report["status"] == "stable"
    assert report["baseline_score"] == 100.0
    assert report["baseline"][0]["score"] == report["baseline"][1]["score"] == 100.0

    state, report = _advance(_record(at=5, failed=MISSES), state)
    assert report["status"] == "suspected"
    assert report["active"] is False
    state, report = _advance(_record(at=7, failed=MISSES), state)
    assert report["status"] == "degraded"
    assert report["active"] is True
    assert report["confirmed_cases"] == list(MISSES)
    assert [r['drop'] for r in report['confirmation']] == [16.7, 16.7]
    assert len(report["confirmation"]) == 2


def test_confirmed_alert_requires_two_in_threshold_runs_to_recover():
    state, _ = _advance(_record(at=1))
    state, _ = _advance(_record(at=3), state)
    state, _ = _advance(_record(at=5, failed=MISSES), state)
    state, degraded = _advance(_record(at=7, failed=MISSES), state)
    assert degraded["active"]
    state, recovering = _advance(_record(at=9), state)
    assert recovering["status"] == "recovering"
    assert recovering["active"]
    state, recovered = _advance(_record(at=11), state)
    assert recovered["status"] == "recovered"
    assert recovered["active"] is False


def test_invalid_answer_sheet_and_conditions_changes_cannot_become_regression_evidence():
    state, _ = _advance(_record(at=1))
    state, _ = _advance(_record(at=3), state)
    invalid = _record(at=5, status="partial")
    invalid["completed"] = 0
    invalid["results"] = []
    next_state, report = _advance(invalid, state)
    assert report["status"] == "inconclusive"
    assert report['baseline_score'] == 100
    assert next_state['suites'][invalid['suite_id']]['pending'] is None

    changed = _record(at=7, settings={"temperature": 1})
    next_state, report = _advance(changed, state)
    assert report["status"] == "conditions_changed"
    assert report["baseline_score"] is None
    assert next_state["suites"][changed["suite_id"]]["seed"] is not None


def test_suite_and_route_markers_isolate_cohorts_and_hide_old_state():
    state, _ = _advance(_record(at=1, profile="quick"), marker="route-a")
    state, _ = _advance(_record(at=3, profile="quick"), state, marker="route-a")
    state, standard = _advance(_record(at=5, profile="standard"), state, marker="route-a")
    assert standard["status"] == "collecting"
    assert set(state["suites"]) == {suite_id("quick", 1), suite_id("standard", 1)}

    changed_state, changed = _advance(_record(at=7, profile="quick"), state, marker="route-b")
    assert changed["status"] == "conditions_changed"
    assert set(changed_state["suites"]) == {suite_id("quick", 1)}


def test_old_reports_remain_readable_without_private_regression_state():
    old = {"score": 80, "status": "completed", "history": []}
    public = regression.current_report(old, None, "", {})
    assert public["score"] == 80
    assert public["regressions"] == []
    assert "_regression_state" not in regression.public_report({**old, "_regression_state": {}})


@pytest.mark.parametrize('bad_row', [dict(status='timeout'), dict(status='skipped'), dict(truncated=True),
                                     dict(attempts=2), dict(request_count=2), dict(request_count=True)])
def test_excluded_run_breaks_confirmation_without_replacing_baseline(bad_row):
    state, _ = _advance(_record(at=1))
    state, _ = _advance(_record(at=3), state)
    state, _ = _advance(_record(at=5, failed=MISSES), state)
    record = _record(at=7, failed=MISSES)
    record['results'][0].update(bad_row)
    state, public = _advance(record, state)
    assert public['status'] == 'inconclusive' and public['latest']['score'] is None
    _, public = _advance(_record(at=9, failed=MISSES), state)
    assert public['status'] == 'suspected' and public['baseline_score'] == 100


def test_disjoint_losses_and_overlapping_runs_cannot_confirm():
    state, _ = _advance(_record(at=1))
    state, _ = _advance(_record(at=3), state)
    state, _ = _advance(_record(at=5, failed=MISSES), state)
    state, public = _advance(_record(at=7, failed=('multiply', 'json_copy')), state)
    assert public['status'] == 'suspected' and not public['active']
    start = datetime.fromisoformat(state['through']) - timedelta(seconds=1)
    state, public = _advance(_record(at=9, started_at=start, failed=('multiply', 'json_copy')), state)
    assert public['status'] == 'overlapping' and public['latest']['score'] is None
    _, public = _advance(_record(at=11, failed=('multiply', 'json_copy')), state)
    assert public['status'] == 'suspected'


def seed_target():
    from core import data
    vendor_id = data.add_vendor('QA fixture', 'custom', 'https://quality.example.test/v1')['id']
    key_id = data.add_key(vendor_id, 'Fixture key', 'test-key')['id']
    data.update_key_data(vendor_id, key_id, models=['m'])
    return vendor_id, key_id


def _snapshot(v, k):
    from core import data
    return regression.evaluation_snapshot(data.get_vendor(v), data.get_key(v, k), 'm')


def save_fixture(v, k, at, *, snapshot=None, endpoint='openai_chat', **options):
    from core import data
    from core.model_quality import quality_request_settings
    report = _record(at=at, endpoint=endpoint, settings=quality_request_settings(endpoint), **options)
    report['score'], _ = regression._answers(report)
    report['identity_evidence'] = {'observed': 0}
    return data.update_model_quality_score(v, k, 'm', report, snapshot if snapshot is not None else _snapshot(v, k))


@pytest.mark.parametrize('change', ['url', 'headers', 'key', 'manual', 'auto', 'batch', 'restore'])
def test_changes_and_reversions_reject_inflight_snapshot_without_losing_reports(change):
    from core import data
    v, k = seed_target()
    assert save_fixture(v, k, 1)
    assert save_fixture(v, k, 3)['regression']['baseline_score'] == 100
    old = _snapshot(v, k)
    if change == 'url':
        data.update_vendor(v, api_url='https://other.example.test/v1')
        data.update_vendor(v, api_url='https://quality.example.test/v1')
    elif change == 'headers':
        data.update_vendor(v, headers={'X-Test': 'other'})
        data.update_vendor(v, headers={})
    elif change == 'key':
        data.update_key_data(v, k, api_key='replacement-test-key')
        data.update_key_data(v, k, api_key='test-key')
    elif change == 'manual':
        data.update_model_endpoint_capabilities(v, k, 'm', mode='manual', selected=['openai_responses'])
        data.update_model_endpoint_capabilities(v, k, 'm', mode='auto')
    elif change == 'auto':
        now = datetime.now(timezone.utc).isoformat()
        for endpoint in ('openai_responses', 'openai_chat'):
            data.update_key_data(v, k, model_health={'m': {'healthy': True, 'checked_at': now}},
                endpoint_capabilities={'m': {'mode': 'auto', 'checked_at': now, 'detected': [endpoint],
                    'checks': {endpoint: {'healthy': True, 'checked_at': now}}}})
    elif change == 'batch':
        # A pinned Responses import would create a separate vendor, not mutate
        # this OpenAI auto vendor. Change a field within the same import slot.
        imported = data.batch_import_entries([{'provider': 'batch-fixture', 'api_url': 'https://quality.example.test/v1',
                                              'api_key': 'batch-test-key', 'endpoint_type': 'openai'}])
        assert imported['created'][0]['vendor_id'] == v
        assert data.get_vendor(v)['provider'] == 'batch-fixture'
        data.update_vendor(v, provider='custom')
    else:
        data.import_backup(data.export_backup(), mode='replace')
    assert _snapshot(v, k) != old
    assert save_fixture(v, k, 5, snapshot=old) is None
    previous = data.get_key(v, k)['quality_scores']['m']
    assert previous['score'] == 100 and len(previous['history']) == 1
    assert not regression.has_state(previous)
    saved = save_fixture(v, k, 7, failed=MISSES)
    assert saved['regression']['status'] == 'collecting'


@pytest.mark.parametrize('mode, field', [('auto', 'detected'), ('manual', 'selected')])
def test_verified_quality_protocol_intersects_candidates_with_live_checks(mode, field):
    from core.model_quality import quality_endpoint
    now = datetime.now(timezone.utc).isoformat()
    model = 'm'
    state = {'mode': mode, 'checked_at': now, field: ['openai_chat', 'openai_responses'], 'checks': {
        'openai_chat': {'healthy': False, 'checked_at': now},
        'openai_responses': {'healthy': True, 'checked_at': now}}}
    key = {'model_health': {model: {'healthy': True, 'checked_at': now}}, 'endpoint_capabilities': {model: state}}
    vendor = {'provider': 'custom', 'endpoint_type': 'openai'}
    assert quality_endpoint(vendor, key, model) == 'openai_responses'
    assert quality_endpoint(dict(vendor, endpoint_type='openai_chat'), key, model) == ''
    state['checks']['openai_responses']['checked_at'] = '2000-01-01T00:00:00+00:00'
    assert quality_endpoint(vendor, key, model) == ''


def test_probe_failure_preserves_evidence_but_a_new_verified_protocol_breaks_comparability():
    from core import data
    from core.model_quality import quality_endpoint, saved_quality_report
    v, k = seed_target()
    now = datetime.now(timezone.utc).isoformat()

    def probe(endpoint, *, healthy):
        data.update_key_data(v, k, model_health={'m': {'healthy': healthy, 'checked_at': now}},
            endpoint_capabilities={'m': {'mode': 'auto', 'checked_at': now,
                'detected': [endpoint] if healthy else [],
                'checks': {endpoint: {'healthy': healthy, 'checked_at': now}}}})

    probe('openai_chat', healthy=True)
    assert data.get_key(v, k)['_quality_verified_endpoints'] == {'m': 'openai_chat'}
    for at in (1, 3, 5, 7):
        assert save_fixture(v, k, at, failed=MISSES if at > 3 else ())
    before = _snapshot(v, k)
    probe('openai_chat', healthy=False)
    vendor, key = data.get_vendor(v), data.get_key(v, k)
    assert _snapshot(v, k) == before
    assert not quality_endpoint(vendor, key, 'm')
    assert saved_quality_report(vendor, key, 'm', key['quality_scores']['m'])['regression']['active']
    probe('openai_responses', healthy=True)
    assert _snapshot(v, k) != before
    assert save_fixture(v, k, 9) is None  # Current snapshot, wrong wire format.
    assert save_fixture(v, k, 9, endpoint='openai_responses')['regression']['status'] == 'collecting'


def test_backup_merge_keeps_local_quality_and_legacy_key_history():
    from core import data
    v, k = seed_target()
    day = '2026-12-27'
    history = data.record_key_checkin(v, k, day, {'status': 'success'})['checkin_log']
    for at in (1, 3):
        assert save_fixture(v, k, at)
    snapshot = _snapshot(v, k)
    previous = data.get_key(v, k)['quality_scores']['m']
    backup = data.export_backup()
    assert data.import_backup(backup, mode='merge')['keys_skipped'] == 1
    key = data.get_key(v, k)
    assert _snapshot(v, k) == snapshot and key['quality_scores']['m'] == previous
    assert key['checkin_log'] == history and key['checkin_last'] == day


def test_report_get_is_read_only_and_backups_do_not_export_local_cohorts(monkeypatch):
    from copy import deepcopy
    from app import app
    from core import data
    v, k = seed_target()
    for at in (1, 3, 5, 7):
        assert save_fixture(v, k, at, failed=MISSES if at > 3 else ())
    assert save_fixture(v, k, 7) is None
    assert save_fixture(v, k, 9, profile='community', repeats=2)['regression']['status'] == 'collecting'
    data._DOC_CACHE = None
    stored = deepcopy(data.get_key(v, k)['quality_scores']['m'])
    salt = deepcopy(data.load_kv_payload(regression.ROUTE_KEY))
    assert salt and regression.has_state(stored)
    client = app.test_client()
    def assert_private(payload):
        if isinstance(payload, dict):
            assert not (payload.keys() & regression.PRIVATE_FIELDS)
            for value in payload.values():
                assert_private(value)
        elif isinstance(payload, list):
            for value in payload:
                assert_private(value)
    with monkeypatch.context() as m:
        def unexpected(*args, **kwargs):
            pytest.fail('A GET tried writing comparison state or contacting a model')
        m.setattr(data, '_save_data_core', unexpected)
        m.setattr(data, 'edit_kv_payload', unexpected)
        m.setattr('core.model_quality._request_text', unexpected)
        for path in (f'/api/vendors/{v}/keys/{k}/models/m/quality', '/api/models/quality-catalog',
                     f'/api/vendors/{v}/detail', '/api/vendors'):
            response = client.get(path)
            assert response.status_code == 200
            body = response.get_json()
            assert_private(body)
            if path.endswith('/quality'):
                assert body['regressions'][1]['confirmed_cases'] == list(MISSES)
                assert body['regressions'][1]['active']
            if path.endswith('quality-catalog'):
                assert body['regression_alerts'][0]['key_id'] == k
        from core import model_quality
        request_settings = model_quality.quality_request_settings
        m.setattr(model_quality, 'quality_request_settings',
                  lambda endpoint: {**request_settings(endpoint), 'max_output_tokens': 512})
        response = client.get(f'/api/vendors/{v}/keys/{k}/models/m/quality')
        assert response.status_code == 200
        body = response.get_json()
        assert_private(body)
        assert body['score'] == 100 and body['regressions'] == []
        assert body['regression']['status'] == 'conditions_changed'
        response = client.get('/api/models/quality-catalog?view=summary')
        assert response.status_code == 200
        assert_private(response.get_json())
        assert response.get_json()['regression_alerts'] == []
        assert data.get_key(v, k)['quality_scores']['m'] == stored
    data.archive_vendor(v)
    archived = client.get('/api/vendors/archived')
    assert archived.status_code == 200 and archived.get_json()['count'] == 1
    assert_private(archived.get_json())
    for path in ('/api/backup/export', '/api/profiles/export'):
        response = client.get(path)
        assert response.status_code == 200
        body = response.get_json()
        assert_private(body)
        assert body['data']['vendors'][0]['keys'][0]['quality_scores']['m']['score'] == 100
    backup = data.export_backup()
    backup['data']['settings'][regression.ROUTE_KEY] = {'salt': 'external'}
    backup['data']['vendors'][0]['keys'][0]['quality_scores']['m'] = stored
    data.import_profile_file(backup, name='fixture-restore', activate=True)
    assert_private(data.export_profile('fixture-restore'))
    assert data.load_kv_payload(regression.ROUTE_KEY) == salt
    assert regression.ROUTE_KEY not in data.get_settings()
    assert not regression.has_state(data.get_key(v, k)['quality_scores']['m'])
