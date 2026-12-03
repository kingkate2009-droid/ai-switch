"""Local, non-executing account-rotation policy decisions.

The policy accepts switch history and account selection data from its caller.
It intentionally does not persist history, refresh credentials, switch tools, or
dispatch gateway requests. OAuth request authentication remains provider-owned.
"""
from __future__ import annotations

import math
import time
from typing import Optional

from core.account_pool import _timestamp, selection_plan
from core.accounts import _norm_provider


MAX_COOLDOWN_SECONDS = 7 * 24 * 60 * 60
MAX_SWITCHES_PER_HOUR = 100
MAX_HISTORY_ITEMS = 10_000


def _bounded_int(value, *, name: str, minimum: int, maximum: int) -> int:
    if type(value) is not int:
        raise ValueError(f"{name} must be an integer")
    if value < minimum or value > maximum:
        raise ValueError(f"{name} must be between {minimum} and {maximum}")
    return value


def _normalized_switch_history(history, provider: str, now: float) -> list[float]:
    if not isinstance(history, list) or len(history) > MAX_HISTORY_ITEMS:
        raise ValueError("switch_history must be a list with at most 10000 entries")
    timestamps = []
    for item in history:
        if not isinstance(item, dict):
            raise ValueError("switch_history entries must be objects")
        item_provider = item.get("provider")
        if not isinstance(item_provider, str) or not item_provider.strip():
            raise ValueError("switch history entries need a provider")
        if _norm_provider(item_provider) != provider:
            continue
        raw_at = item.get("at", item.get("timestamp"))
        try:
            at = _timestamp(raw_at)
        except (OverflowError, OSError):
            at = None
        if isinstance(raw_at, bool) or at is None or not math.isfinite(at) or at < 0 or at > now:
            raise ValueError("matching switch history entries need a valid non-future timestamp")
        source = str(item.get("from_account_id") or "").strip()
        target = str(item.get("to_account_id") or "").strip()
        if not source or not target or source == target:
            raise ValueError("switch history entries must describe an actual account change")
        timestamps.append(at)
    return timestamps


def rotation_decision(
    plan: dict,
    *,
    provider: str,
    enabled: bool = False,
    cooldown_seconds: int = 300,
    max_switches_per_hour: int = 3,
    switch_history: Optional[list] = None,
    now: Optional[float] = None,
) -> dict:
    """Evaluate whether a planned account change may proceed; never execute it."""
    normalized_provider = _norm_provider(provider)
    if not normalized_provider:
        raise ValueError("provider is required")
    if not isinstance(enabled, bool):
        raise ValueError("enabled must be a boolean")
    cooldown = _bounded_int(
        cooldown_seconds, name="cooldown_seconds", minimum=0, maximum=MAX_COOLDOWN_SECONDS,
    )
    max_per_hour = _bounded_int(
        max_switches_per_hour, name="max_switches_per_hour", minimum=0,
        maximum=MAX_SWITCHES_PER_HOUR,
    )
    now = time.time() if now is None else float(now)
    if not math.isfinite(now):
        raise ValueError("now must be finite")

    history = _normalized_switch_history(
        [] if switch_history is None else switch_history, normalized_provider, now,
    )
    window_start = now - 3600
    recent = [stamp for stamp in history if window_start < stamp <= now]
    latest = max(history) if history else None
    cooldown_remaining = max(0, math.ceil(latest + cooldown - now)) if latest is not None and cooldown else 0
    hourly_limited = len(recent) >= max_per_hour
    # At least len(recent) - cap + 1 records must leave the rolling window
    # before another change fits. A zero cap never expires by waiting.
    hourly_remaining = (
        max(1, math.ceil(sorted(recent)[len(recent) - max_per_hour] + 3600 - now))
        if max_per_hour and hourly_limited else None
    )
    selected = plan.get("selected") if isinstance(plan, dict) else None
    has_candidate = isinstance(selected, dict) and bool(selected.get("id"))
    switch_required = bool(plan.get("will_change_account")) if isinstance(plan, dict) else False
    plan_provider = _norm_provider((plan or {}).get("provider")) if isinstance(plan, dict) else ""
    candidate_provider = _norm_provider(selected.get("provider")) if has_candidate else ""
    eligibility = selected.get("eligibility") if has_candidate else None
    candidate_eligible = isinstance(eligibility, dict) and eligibility.get("eligible") is True

    allowed = False
    reason = "no_candidate"
    if has_candidate and (plan_provider != normalized_provider or candidate_provider != normalized_provider):
        reason = "provider_mismatch"
    elif has_candidate and not candidate_eligible:
        reason = "candidate_not_eligible"
    elif has_candidate and not switch_required:
        reason = "no_change_required"
    elif has_candidate and not enabled:
        reason = "auto_rotation_disabled"
    elif has_candidate and cooldown_remaining:
        reason = "cooldown_active"
    elif has_candidate and hourly_limited:
        reason = "hourly_switch_limit"
    elif has_candidate:
        allowed = True
        reason = "rotation_allowed"

    retry_after = None
    if reason in ("cooldown_active", "hourly_switch_limit") and max_per_hour:
        retry_after = max(cooldown_remaining, hourly_remaining or 0) or None
    return {
        "provider": normalized_provider,
        "enabled": enabled,
        "switch_required": switch_required,
        "switch_allowed": allowed,
        "reason": reason,
        "cooldown_seconds": cooldown,
        "cooldown_remaining_seconds": cooldown_remaining,
        "switches_last_hour": len(recent),
        "max_switches_per_hour": max_per_hour,
        "hourly_limit_remaining_seconds": hourly_remaining,
        "retry_after_seconds": retry_after,
        "dispatch_ready": False,
    }


def rotation_plan(
    accounts: list,
    *,
    provider: str,
    current_account_id: str = "",
    enabled: bool = False,
    cooldown_seconds: int = 300,
    max_switches_per_hour: int = 3,
    switch_history: Optional[list] = None,
    now: Optional[float] = None,
) -> dict:
    """Combine the existing account choice with local rotation policy."""
    now = time.time() if now is None else now
    plan = selection_plan(
        accounts,
        provider=provider,
        current_account_id=current_account_id,
        now=now,
    )
    decision = rotation_decision(
        plan,
        provider=provider,
        enabled=enabled,
        cooldown_seconds=cooldown_seconds,
        max_switches_per_hour=max_switches_per_hour,
        switch_history=switch_history,
        now=now,
    )
    return {
        "format": "ai-switch-account-rotation-plan",
        "version": 1,
        "selection": plan,
        "rotation": decision,
        "dispatch_ready": False,
    }
