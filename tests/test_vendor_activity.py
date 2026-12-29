"""Frequent suppliers derive from genuine stored use, not page selection/probes."""
from app import app
from core import data, vendor_activity


def test_ranking_ignores_unknown_samples_and_probes(monkeypatch):
    records = [
        {'vendor_id': '1', 'source': 'proxy', 'timestamp': '2026-12-12T01:00:00Z'},
        {'vendor_id': 1, 'source': 'opencode', 'timestamp': '2026-12-12T02:00:00Z'},
        {'vendor_id': '2', 'source': 'web_chat', 'timestamp': '2026-12-11T01:00:00Z'},
        {'vendor_id': '3', 'source': 'health.scheduled'},
        {'vendor_id': '3', 'source': 'quality'},
        {'vendor_id': '3', 'source': 'proxy', '_sample': True},
        {'vendor_id': '3', 'source': 'proxy', '_synthetic': True},
        {'vendor_id': '3', 'source': 'sample'},
        None,
        {'vendor_id': 'deleted', 'source': 'proxy'},
        {'vendor_name': 'Do not guess identity', 'source': 'proxy'},
    ]
    monkeypatch.setattr(data, '_load_usage_raw', lambda: records)
    result = vendor_activity.usage_ranking(['1', '2', '3'])
    assert set(result) == {'1', '2'}
    assert result['1']['count'] == 2 and result['2']['count'] == 1
    assert result['1']['last_used_at'] == '2026-12-12T02:00:00+00:00'


def test_ranking_compares_absolute_timestamps_and_keeps_failed_real_attempts(monkeypatch):
    monkeypatch.setattr(data, '_load_usage_raw', lambda: [
        {'vendor_id': '1', 'source': 'proxy', 'timestamp': '2026-12-12T09:00:00+08:00'},
        {'vendor_id': '1', 'source': 'proxy', 'timestamp': '2026-12-12T02:00:00Z', 'success': False},
        {'vendor_id': '2', 'source': 'web_chat', 'timestamp': 'bad-time'},
    ])
    result = vendor_activity.usage_ranking(['1', '2'])
    assert result['1'] == {'count': 2, 'last_used_at': '2026-12-12T02:00:00+00:00'}
    assert result['2'] == {'count': 1, 'last_used_at': ''}


def test_vendor_summary_embeds_compact_activity_no_secrets(monkeypatch):
    import app as routes
    monkeypatch.setattr(routes, 'get_vendors', lambda: [
        {'id': '1', 'name': 'Used', 'api_url': 'https://example.invalid', 'keys': []},
        {'id': '2', 'name': 'Not used', 'api_url': 'https://example.invalid', 'keys': []},
    ])
    monkeypatch.setattr(data, '_load_usage_raw', lambda: [{'vendor_id': '1', 'source': 'proxy', 'prompt': 'must not leak'}])
    response = app.test_client().get('/api/vendors/summary')
    assert response.status_code == 200
    assert [v['usage_activity']['count'] for v in response.json['vendors']] == [1, 0]
    assert b'must not leak' not in response.data
