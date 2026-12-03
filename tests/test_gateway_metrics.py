from core.gateway_metrics import request_metrics


def test_group_identity_and_missing_samples_survive_old_traces_and_shared_aliases():
    rows = [dict(id=str(i), group_id='a', group_name='new name' if i == 1 else 'old name',
                 status='success', elapsed_ms=i, requested_model='alias') for i in range(1, 21)]
    rows += [dict(id='other', group_id='b', status='cancelled', requested_model='alias'),
             dict(id='legacy', status='success', requested_model='alias'),
             dict(id='direct', group_id=None, status='failed'), rows[0], dict(id='active', status='running')]
    data = request_metrics(rows)
    assert data['requests'] == 23 and data['unattributed_requests'] == data['direct_requests'] == 1
    a, b = data['groups']
    assert (a['name'], a['samples'], a['latency_samples'], a['p50_ms'], a['p95_ms']) == ('new name', 20, 20, 10, 19)
    assert (b['samples'], b['success_pct'], b['p50_ms'], b['p95_ms']) == (1, 0, None, None)
    assert data['vendors'] == []


def test_raw_retained_window_bounds_vendor_samples_across_groups_and_direct_calls():
    rows = [dict(id=str(i), group_id=None, status='success', attempts=[
        dict(vendor_id='first', upstream_protocol='openai_chat', elapsed_ms=0, status='timeout'),
        dict(vendor_id='backup', upstream_protocol='openai_chat', elapsed_ms=5, status='success'),
    ]) for i in range(501)]
    data = request_metrics(rows)
    backup, first = data['vendors']
    assert data['requests'] == data['direct_requests'] == data['window_limit'] == 500
    assert backup['samples'] == first['samples'] == 500
    assert backup['fallback_pct'] == backup['success_pct'] == 100
    assert first['fallback_pct'] == first['p95_ms'] == first['success_pct'] == 0
