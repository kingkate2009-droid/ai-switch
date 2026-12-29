import concurrent.futures
import copy

import pytest

from core import account_pool


def account(ident, *, quota=None, expires_at=None, refresh_token="", status="active", provider="codex"):
    return {
        "id": ident,
        "provider": provider,
        "label": "Account " + ident,
        "email": ident + "@example.test",
        "status": status,
        "quota": quota,
        "expires_at": expires_at,
        "refresh_token": refresh_token,
        "access_token": "secret-" + ident,
    }


def quota(remaining, *, reset_at=None):
    return {
        "status": "supported",
        "windows": {
            "fiveHour": {"supported": True, "remaining": remaining, **({"resetAt": reset_at} if reset_at else {})},
            "sevenDay": {"supported": False},
        },
    }


def test_unknown_quota_is_eligible_but_explicit_exhaustion_is_blocked():
    unknown = account("unknown", quota=None)
    exhausted = account("exhausted", quota=quota(0, reset_at=4102444800))
    assert account_pool.account_eligibility(unknown)["eligible"] is True
    result = account_pool.account_eligibility(exhausted, now=1700000000)
    assert result["eligible"] is False
    assert result["reason"] == "quota_exhausted"
    assert result["reset_at"] == 4102444800
    assert result["recovery_at"] == 4102444800


def test_expired_access_token_can_refresh_but_without_refresh_is_blocked():
    expired = account("expired", expires_at=1000)
    refreshable = account("refreshable", expires_at=1000, refresh_token="refresh")
    assert account_pool.account_eligibility(expired, now=2000)["reason"] == "access_token_expired"
    assert account_pool.account_eligibility(refreshable, now=2000)["eligible"] is True


def test_rank_accounts_prefers_known_remaining_and_filters_provider():
    rows = account_pool.rank_accounts([
        account("unknown", quota=None),
        account("high", quota=quota(90)),
        account("blocked", quota=quota(0, reset_at=4102444800)),
        account("claude", provider="claude", quota=quota(80)),
    ], provider="codex")
    assert [row["id"] for row in rows] == ["high", "unknown", "blocked"]
    assert all(row["provider"] == "codex" for row in rows)
    assert rows[-1]["eligibility"]["reason"] == "quota_exhausted"


def test_blocked_accounts_are_ordered_by_earliest_recovery():
    rows = account_pool.rank_accounts([
        account("late", quota=quota(0, reset_at=4102444800)),
        account("early", quota=quota(0, reset_at=2000000000)),
        account("unknown-reset", quota=quota(0)),
    ], now=1700000000)
    assert [row["id"] for row in rows] == ["early", "late", "unknown-reset"]
    assert rows[0]["next_reset_at"] == 2000000000
    assert rows[-1]["next_reset_at"] is None


def test_recovery_time_unknown_if_any_exhausted_window_has_no_reset():
    item = account("partial-reset", quota=quota(0, reset_at=2000000000))
    item["quota"]["windows"]["sevenDay"] = {"supported": True, "remaining": 0}
    result = account_pool.account_eligibility(item, now=1700000000)
    assert result["eligible"] is False
    assert result["recovery_at"] is None


def test_last_exhausted_window_controls_recovery_and_elapsed_values_are_unknown():
    item = account('dual', quota=quota(0, reset_at=1800000000))
    item['quota']['windows']['sevenDay'] = dict(supported=True, remaining=0, resetAt=1900000000000)
    other = account('other', quota=quota(0, reset_at=1950000000))
    other['quota']['windows']['sevenDay'] = dict(supported=True, remaining=99)
    ranked = account_pool.rank_accounts([other, item], now=1700000000)
    assert [row['next_reset_at'] for row in ranked] == [1900000000, 1950000000]
    midway = account_pool.account_eligibility(item, now=1800000000)
    assert not midway['eligible'] and midway['windows']['fiveHour']['state'] == 'unknown'
    assert account_pool.account_eligibility(item, now=1900000000)['eligible']
    ranked = account_pool.rank_accounts([account('old', quota=quota(99, reset_at=1800000000)),
                                         account('current', quota=quota(1))], now=1800000001)
    assert ranked[0]['id'] == 'current'


@pytest.mark.parametrize('invalid', [True, False, 'nan', 'inf', 10**400])
def test_malformed_quota_cannot_invent_a_balance_or_deadline(invalid):
    from core import account_quota
    assert account_quota._codex_window(invalid, invalid, invalid) is None
    assert not account_quota._claude_window(dict(utilization=invalid, resets_at=invalid))['supported']
    assert account_pool.account_eligibility(account('bad', quota=quota(invalid)))['windows']['fiveHour']['state'] == 'unknown'
    assert account_pool.rank_accounts([account('broken', quota='not a snapshot')])[0]['quota_status'] == 'unknown'


def test_non_finite_quota_values_remain_unknown():
    item = account("nan", quota=quota(float("nan")))
    result = account_pool.account_eligibility(item)
    assert result["eligible"] is True
    assert result["windows"]["fiveHour"]["state"] == "unknown"


def test_local_recheck_precedes_recovery_when_two_windows_block(monkeypatch):
    from types import SimpleNamespace

    now = 1_800_000_000
    monkeypatch.setattr(account_pool, 'time', SimpleNamespace(time=lambda: now))
    item = account('dual', quota=quota(0, reset_at=now + 2))
    item['quota']['windows']['sevenDay'] = dict(supported=True, remaining=0, resetAt=now + 9)
    snapshot = account_pool.pool_snapshot([item])
    assert snapshot['recheck_after_ms'] == 2000
    assert snapshot['accounts'][0]['next_reset_at'] == now + 9
    now += 2
    snapshot = account_pool.pool_snapshot([item])
    assert snapshot['recheck_after_ms'] == 7000 and snapshot['blocked'] == 1
    now += 7
    snapshot = account_pool.pool_snapshot([item])
    assert snapshot['recheck_after_ms'] is None and snapshot['eligible'] == 1
    assert snapshot['reasons'] == {'quota_unknown': 1}
    plan = account_pool.selection_plan([item, account('tiny', quota=quota(.01))], provider='codex')
    assert plan['selected']['id'] == 'tiny'
    assert plan['candidates'][0]['eligibility'] == snapshot['accounts'][0]['eligibility']


@pytest.mark.parametrize('status', ['unknown', None, 'stale'])
def test_non_authoritative_snapshots_cannot_block_or_promote(status):
    item = account('old', quota=quota(0, reset_at=4102444800))
    item['quota']['status'] = status
    item['quota']['windows']['sevenDay'] = dict(supported=True, remaining=99)
    snapshot = account_pool.pool_snapshot([item])
    assert snapshot['recheck_after_ms'] is None and snapshot['eligible'] == 1
    assert snapshot['reasons'] == {'quota_unknown': 1}
    assert all(w['state'] == 'unknown' for w in snapshot['accounts'][0]['eligibility']['windows'].values())


def test_invalid_percent_or_reset_never_invents_capacity_or_recovery():
    invalid = account('invalid', quota=quota(101))
    blocked = account('blocked', quota=quota(0, reset_at=1e100))
    disabled = account('disabled', status='disabled', quota=quota(50))
    snapshot = account_pool.pool_snapshot([invalid, blocked, disabled])
    assert snapshot['recheck_after_ms'] is None
    assert snapshot['reasons'] == {'quota_unknown': 1, 'quota_exhausted': 1, 'account_disabled': 1}
    rows = {r['id']: r for r in snapshot['accounts']}
    assert rows['blocked']['next_reset_at'] is None
    assert rows['disabled']['eligibility']['windows']['fiveHour']['remaining'] == 50


def test_error_snapshot_does_not_reuse_stale_exhausted_windows():
    item = account("stale-error", quota=quota(0, reset_at=4102444800))
    item["quota"]["status"] = "error"
    item["quota"]["lastError"] = "Bearer TOP-SECRET access_token=ALSO-SECRET HTTP 503"
    result = account_pool.account_eligibility(item, now=1700000000)
    assert result["eligible"] is True
    assert result["reason"] == "quota_error"
    assert all(window["state"] == "unknown" for window in result["windows"].values())
    assert result["quota_error"] == "Bearer [redacted] access_token=[redacted] HTTP 503"


def test_unsupported_snapshot_does_not_reuse_stale_exhausted_windows():
    item = account("stale-unsupported", quota=quota(0, reset_at=4102444800))
    item["quota"]["status"] = "unsupported"
    result = account_pool.account_eligibility(item, now=1700000000)
    assert result["eligible"] is True
    assert result["reason"] == "quota_unsupported"
    assert result["recovery_at"] is None


def test_pool_snapshot_never_exposes_credentials():
    item = account("one", quota=quota(80))
    item["quota"]["source"] = "official"
    result = account_pool.pool_snapshot([item])
    serialized = repr(result)
    assert "secret-one" not in serialized
    assert "refresh_token" not in serialized
    assert result["eligible"] == 1 and result["blocked"] == 0
    assert result["reasons"] == {"available": 1}
    assert result["accounts"][0]["quota_source"] == "official"


def test_pool_snapshot_reports_block_reasons_and_refresh_diagnostics():
    blocked = account("blocked", quota=quota(0, reset_at=4102444800))
    blocked["last_error"] = "refresh failed"
    unknown = account("unknown", quota={"status": "error", "lastError": "HTTP 401"})
    result = account_pool.pool_snapshot([blocked, unknown])
    assert result["blocked"] == 1
    assert result["reasons"] == {"quota_exhausted": 1, "quota_error": 1}
    rows = {row["id"]: row for row in result["accounts"]}
    assert rows["blocked"]["refresh_error"] == "refresh failed"
    assert rows["unknown"]["quota_error"] == "HTTP 401"


def test_selection_plan_retains_an_eligible_current_account():
    rows = [account("current", quota=quota(20)), account("higher", quota=quota(90))]
    result = account_pool.selection_plan(rows, provider="codex", current_account_id="current")
    assert result["selected"]["id"] == "current"
    assert [row["id"] for row in result["candidates"]] == ["higher"]
    assert result["blocked"] == []
    assert result["switch_reason"] == "current_account_eligible"
    assert result["will_change_account"] is False
    assert result["dispatch_ready"] is False


def test_selection_plan_chooses_best_candidate_when_current_is_blocked():
    rows = [
        account("current", quota=quota(0, reset_at=4102444800)),
        account("best", quota=quota(80)),
        account("unknown", quota=None),
    ]
    result = account_pool.selection_plan(rows, provider="codex", current_account_id="current")
    assert result["selected"]["id"] == "best"
    assert [row["id"] for row in result["candidates"]] == ["unknown"]
    assert [row["id"] for row in result["blocked"]] == ["current"]
    assert result["switch_reason"] == "current_account_blocked"
    assert result["will_change_account"] is True


def test_selection_plan_reports_provider_mismatch_and_no_candidate():
    rows = [account("claude", provider="claude", quota=quota(80))]
    result = account_pool.selection_plan(rows, provider="codex", current_account_id="claude")
    assert result["selected"] is None
    assert result["candidates"] == []
    assert result["blocked"] == []
    assert result["switch_reason"] == "current_account_provider_mismatch"
    assert result["will_change_account"] is False


def test_selection_plan_fails_closed_without_provider():
    result = account_pool.selection_plan([account("codex", quota=quota(90))], current_account_id="codex")
    assert result["selected"] is None
    assert result["candidates"] == []
    assert result["blocked"] == []
    assert result["switch_reason"] == "provider_required"
    assert result["dispatch_ready"] is False


@pytest.mark.parametrize("current_id,rows,reason", [
    ("", [], "no_current_account_no_candidate"),
    ("missing", [], "current_account_missing_no_candidate"),
    ("blocked", [account("blocked", status="disabled")], "current_account_blocked_no_candidate"),
    ("missing", [account("best", quota=quota(80))], "current_account_missing_from_pool"),
    ("", [account("best", quota=None)], "no_current_account"),
    ("claude", [account("claude", provider="claude"), account("best", quota=quota(80))],
     "current_account_provider_mismatch"),
])
def test_selection_plan_explains_missing_blocked_and_initial_choices(current_id, rows, reason):
    before = copy.deepcopy(rows)
    result = account_pool.selection_plan(rows, provider="openai", current_account_id=current_id, now=1700000000)
    assert result["provider"] == "codex"
    assert result["switch_reason"] == reason
    assert (result["selected"] or {}).get("id") == ("best" if any(row["id"] == "best" for row in rows) else None)
    assert result["will_change_account"] is bool(result["selected"])
    assert result["eligible"] == len(result["candidates"]) + int(result["selected"] is not None)
    assert result["blocked_count"] == len(result["blocked"])
    assert result["dispatch_ready"] is False
    assert rows == before


def test_refresh_singleflight_calls_underlying_refresh_once(monkeypatch):
    calls = []

    def refresh(account_id):
        calls.append(account_id)
        import time
        time.sleep(0.03)
        return {"status": "supported", "account": account_id}

    monkeypatch.setattr("core.account_quota.refresh_and_store", refresh)
    account_pool._REFRESH_INFLIGHT.clear()
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as executor:
        results = list(executor.map(lambda _: account_pool.refresh_and_store_singleflight("same"), range(8)))
    assert calls == ["same"]
    assert results == [{"status": "supported", "account": "same"}] * 8


def test_sequential_refresh_requests_are_not_cached(monkeypatch):
    calls = []
    monkeypatch.setattr("core.account_quota.refresh_and_store", lambda ident: calls.append(ident) or {"status": "ok"})
    account_pool._REFRESH_INFLIGHT.clear()
    assert account_pool.refresh_and_store_singleflight("short") == {"status": "ok"}
    assert account_pool.refresh_and_store_singleflight("short") == {"status": "ok"}
    assert calls == ["short", "short"]
