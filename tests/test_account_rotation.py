import pytest

from core import account_rotation
from core import account_pool


def account(ident, *, remaining=80, provider="codex"):
    return {
        "id": ident,
        "provider": provider,
        "label": ident,
        "email": ident + "@example.test",
        "status": "active",
        "quota": {
            "status": "supported",
            "windows": {
                "fiveHour": {"supported": True, "remaining": remaining},
                "sevenDay": {"supported": False},
            },
        },
    }


def plan(rows, current="current", provider="codex"):
    return account_pool.selection_plan(
        rows,
        provider=provider,
        current_account_id=current,
        now=1_700_000_000,
    )


def test_rotation_is_disabled_by_default_and_explains_reason():
    result = account_rotation.rotation_plan(
        [account("current", remaining=0), account("next", remaining=80)],
        provider="codex",
        current_account_id="current",
        now=1_700_000_000,
    )
    assert result["selection"]["selected"]["id"] == "next"
    assert result["rotation"]["switch_required"] is True
    assert result["rotation"]["switch_allowed"] is False
    assert result["rotation"]["reason"] == "auto_rotation_disabled"
    assert result["dispatch_ready"] is False


def test_rotation_allows_one_change_when_enabled_and_outside_cooldown():
    result = account_rotation.rotation_decision(
        plan([account("current", remaining=0), account("next")]),
        provider="codex",
        enabled=True,
        cooldown_seconds=300,
        max_switches_per_hour=3,
        switch_history=[],
        now=1_700_000_000,
    )
    assert result["switch_allowed"] is True
    assert result["reason"] == "rotation_allowed"
    assert result["cooldown_remaining_seconds"] == 0
    assert result["switches_last_hour"] == 0


def test_rotation_cooldown_blocks_recent_switch():
    result = account_rotation.rotation_decision(
        plan([account("current", remaining=0), account("next")]),
        provider="codex",
        enabled=True,
        cooldown_seconds=300,
        switch_history=[{
            "provider": "codex",
            "from_account_id": "old",
            "to_account_id": "current",
            "at": 1_699_999_850,
        }],
        now=1_700_000_000,
    )
    assert result["switch_allowed"] is False
    assert result["reason"] == "cooldown_active"
    assert result["cooldown_remaining_seconds"] == 150
    assert result["retry_after_seconds"] == 150


def test_rotation_hourly_limit_blocks_but_ignores_other_provider_history():
    history = [
        {"provider": "codex", "from_account_id": "a", "to_account_id": "b", "at": 1_699_999_900},
        {"provider": "codex", "from_account_id": "b", "to_account_id": "c", "at": 1_699_999_950},
        {"provider": "claude", "from_account_id": "x", "to_account_id": "y", "at": 1_699_999_990},
    ]
    result = account_rotation.rotation_decision(
        plan([account("current", remaining=0), account("next")]),
        provider="codex",
        enabled=True,
        cooldown_seconds=0,
        max_switches_per_hour=2,
        switch_history=history,
        now=1_700_000_000,
    )
    assert result["switch_allowed"] is False
    assert result["reason"] == "hourly_switch_limit"
    assert result["switches_last_hour"] == 2
    assert result["retry_after_seconds"] == 3500


def test_rotation_does_not_switch_when_current_account_is_still_eligible():
    result = account_rotation.rotation_plan(
        [account("current", remaining=10), account("next", remaining=90)],
        provider="openai",
        current_account_id="current",
        enabled=True,
        now=1_700_000_000,
    )
    assert result["selection"]["provider"] == "codex"
    assert result["rotation"]["switch_required"] is False
    assert result["rotation"]["reason"] == "no_change_required"
    assert result["rotation"]["switch_allowed"] is False


def test_rotation_fails_closed_if_selection_provider_does_not_match():
    wrong_plan = {
        "provider": "claude",
        "selected": {"id": "next", "provider": "claude"},
        "will_change_account": True,
    }
    result = account_rotation.rotation_decision(
        wrong_plan,
        provider="codex",
        enabled=True,
        cooldown_seconds=0,
        now=1_700_000_000,
    )
    assert result["switch_allowed"] is False
    assert result["reason"] == "provider_mismatch"


def test_rotation_rejects_invalid_or_future_history():
    base = plan([account("current", remaining=0), account("next")])
    with pytest.raises(ValueError, match="actual account change"):
        account_rotation.rotation_decision(
            base,
            provider="codex",
            enabled=True,
            switch_history=[{"provider": "codex", "from_account_id": "same", "to_account_id": "same", "at": 1_699_999_900}],
            now=1_700_000_000,
        )
    with pytest.raises(ValueError, match="non-future"):
        account_rotation.rotation_decision(
            base,
            provider="codex",
            enabled=True,
            switch_history=[{"provider": "codex", "from_account_id": "a", "to_account_id": "b", "at": 1_700_000_001}],
            now=1_700_000_000,
        )


def history_entry(at, provider="codex"):
    return {"provider": provider, "from_account_id": "a", "to_account_id": "b", "at": at}


@pytest.mark.parametrize("cooldown,cap,stamps,reason,retry", [
    (300, 1, [1_699_999_900], "cooldown_active", 3500),
    (4000, 1, [1_699_999_900], "cooldown_active", 3900),
    (0, 2, [1_699_997_000, 1_699_998_000, 1_699_999_000], "hourly_switch_limit", 1600),
    (300, 3, [1_699_999_700], "rotation_allowed", None),
    (0, 1, [1_699_996_400], "rotation_allowed", None),
    (0, 0, [], "hourly_switch_limit", None),
])
def test_rotation_retry_waits_for_all_limits(cooldown, cap, stamps, reason, retry):
    result = account_rotation.rotation_decision(
        plan([account("current", remaining=0), account("next")]),
        provider="codex", enabled=True, cooldown_seconds=cooldown,
        max_switches_per_hour=cap,
        switch_history=[history_entry(stamp) for stamp in reversed(stamps)],
        now=1_700_000_000,
    )
    assert result["reason"] == reason
    assert result["retry_after_seconds"] == retry
    assert result["switch_allowed"] is (reason == "rotation_allowed")


@pytest.mark.parametrize("history", [
    {}, "", False, [None], [{}],
    [history_entry(True)], [history_entry(-1)],
    [history_entry(float("inf"))], [history_entry(10 ** 400)],
    [history_entry(1_699_999_900)] * (account_rotation.MAX_HISTORY_ITEMS + 1),
])
def test_rotation_rejects_malformed_history(history):
    with pytest.raises(ValueError):
        account_rotation.rotation_decision(
            plan([account("next")]), provider="codex", enabled=True,
            switch_history=history, now=1_700_000_000,
        )


@pytest.mark.parametrize("options", [
    {"enabled": "false"}, {"cooldown_seconds": True},
    {"cooldown_seconds": -1}, {"cooldown_seconds": 604801},
    {"cooldown_seconds": 1.5}, {"max_switches_per_hour": "3"},
    {"max_switches_per_hour": 101}, {"max_switches_per_hour": -1},
])
def test_rotation_rejects_invalid_policy(options):
    with pytest.raises(ValueError):
        account_rotation.rotation_decision(
            plan([account("next")]), provider="codex", now=1_700_000_000, **options,
        )


def test_rotation_no_candidate_and_ineligible_candidate_fail_closed():
    result = account_rotation.rotation_plan([], provider="codex", enabled=True, now=1_700_000_000)
    assert result["rotation"]["reason"] == "no_candidate"
    assert result["rotation"]["switch_allowed"] is False
    selected_plan = plan([account("next")])
    selected_plan["selected"]["eligibility"]["eligible"] = False
    result = account_rotation.rotation_decision(
        selected_plan, provider="codex", enabled=True, now=1_700_000_000,
    )
    assert result["reason"] == "candidate_not_eligible"
    assert result["switch_allowed"] is False
