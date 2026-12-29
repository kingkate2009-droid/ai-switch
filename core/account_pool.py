"""Quota-aware OAuth account pool helpers.

This module deliberately stays separate from gateway API-key members.  OAuth
accounts only become request credentials after an adapter's official wire
contract is verified.  Until then, this layer provides conservative eligibility
and refresh coordination without treating unknown quota as zero.
"""
from __future__ import annotations

import datetime as _dt
import math
import re
import threading
import time
from typing import Optional


_REFRESH_LOCK = threading.RLock()
_REFRESH_INFLIGHT: dict[str, dict] = {}


def _number(value) -> Optional[float]:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _timestamp(value) -> Optional[float]:
    if value in (None, ""):
        return None
    number = _number(value)
    if number is not None:
        return number / 1000 if number > 10_000_000_000 else number
    try:
        return _dt.datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError, OverflowError):
        return None


def _diagnostic_text(value) -> str:
    """Keep diagnostics useful without returning credential-shaped values."""
    text = str(value or "").strip()
    if not text:
        return ""
    text = re.sub(r"(?i)(bearer\s+)[^\s,;]+", r"\1[redacted]", text)
    text = re.sub(r"(?i)((?:access|refresh|id|sso)[_-]?token\s*[:=]\s*)[^\s,;]+", r"\1[redacted]", text)
    return text[:160]


def _window_state(window: object, now: float) -> dict:
    """Normalize one quota window without inventing support or availability."""
    if not isinstance(window, dict):
        return {"supported": False, "state": "unknown", "reason": "window_unknown"}
    if window.get("supported") is not True:
        return {"supported": False, "state": "unknown", "reason": "window_unsupported"}
    remaining = _number(window.get("remaining"))
    reset_at = _timestamp(window.get("resetAt") or window.get("reset_at"))
    if reset_at is not None and not 0 < reset_at < 253402300800:  # Unix seconds before year 10000
        reset_at = None
    if reset_at is not None and reset_at <= now:
        # The snapshot describes the previous window, not the new balance.
        return {"supported": True, "state": "unknown", "reason": "window_elapsed", "reset_at": reset_at}
    if remaining is None or remaining > 100:
        return {"supported": True, "state": "unknown", "reason": "remaining_unknown", "reset_at": reset_at}
    if remaining > 0:
        return {"supported": True, "state": "available", "remaining": remaining, "reset_at": reset_at}
    return {"supported": True, "state": "exhausted", "remaining": 0.0, "reset_at": reset_at}


def account_eligibility(account: dict, *, now: Optional[float] = None) -> dict:
    """Return conservative, secret-free eligibility for one stored account.

    Unsupported, missing, and errored quota snapshots remain eligible.  Only a
    supported window with an explicit non-positive remaining value blocks an
    account, and an expired access token blocks only when no refresh token is
    available.
    """
    now = time.time() if now is None else now
    quota = account.get("quota") if isinstance(account.get("quota"), dict) else {}
    quota_status = str(quota.get("status") or "unknown").strip().lower()
    if quota_status not in ("supported", "unsupported", "error"):
        quota_status = "unknown"
    # A failed or unknown snapshot may still contain a previous probe's windows.
    raw = quota.get("windows") if quota_status == "supported" else None
    windows = {name: _window_state(raw.get(name) if isinstance(raw, dict) else None, now)
               for name in ("fiveHour", "sevenDay")}
    diagnostics = {
        "windows": windows,
        "quota_status": quota_status,
        "quota_error": _diagnostic_text(quota.get("lastError") or account.get("last_error")),
        "reset_at": None,
        "recovery_at": None,
    }
    status = str(account.get("status") or "active").lower()
    if status not in ("active", "ready", ""):
        return {**diagnostics, "eligible": False, "reason": "account_" + status}

    expires_at = _timestamp(account.get("expires_at"))
    has_refresh = bool(str(account.get("refresh_token") or "").strip())
    if expires_at is not None and expires_at <= now and not has_refresh:
        return {**diagnostics, "eligible": False, "reason": "access_token_expired"}

    exhausted = [name for name, state in windows.items() if state["state"] == "exhausted"]
    if exhausted:
        resets = [windows[name].get("reset_at") for name in exhausted]
        recovery_at = max(resets) if all(reset is not None for reset in resets) else None
        return {
            **diagnostics,
            "eligible": False,
            "reason": "quota_exhausted",
            "reset_at": recovery_at,
            "recovery_at": recovery_at,
        }
    reason = "quota_" + quota_status if quota_status in ("error", "unsupported") else "quota_unknown"
    if any(window["state"] == "available" for window in windows.values()):
        reason = "available"
    return {**diagnostics, "eligible": True, "reason": reason}


def rank_accounts(accounts: list, *, provider: str = "", now: Optional[float] = None) -> list:
    """Return accounts ordered for selection, retaining every diagnostic.

    The first sort key keeps eligible accounts ahead of blocked ones.  Among
    eligible accounts, accounts with an explicit larger remaining quota rank
    first; unknown quota deliberately ranks after known positive quota but
    remains usable. Blocked accounts with a known reset time rank before those
    whose recovery time is unknown. No token or raw provider response is copied
    to the result.
    """
    from core.accounts import _norm_provider

    wanted = _norm_provider(provider) if provider else ""
    rows = []
    for account in accounts or []:
        if wanted and _norm_provider(account.get("provider")) != wanted:
            continue
        eligibility = account_eligibility(account, now=now)
        quota = account.get('quota') if isinstance(account.get('quota'), dict) else {}
        known_remaining = [
            state["remaining"] for state in eligibility["windows"].values()
            if state.get("state") == "available" and state.get("remaining") is not None
        ]
        score = min(known_remaining) if known_remaining else -1.0
        recovery_at = eligibility.get("recovery_at")
        rows.append({
            "id": str(account.get("id") or ""),
            "provider": str(account.get("provider") or ""),
            "label": str(account.get("label") or ""),
            "email": str(account.get("email") or ""),
            "plan_type": str(account.get("plan_type") or ""),
            "status": str(account.get("status") or "active"),
            "eligibility": eligibility,
            "quota_status": eligibility["quota_status"],
            "last_sync_at": quota.get("lastSyncAt"),
            "quota_source": str(quota.get("source") or ""),
            "quota_error": eligibility.get("quota_error") or "",
            "refresh_error": _diagnostic_text(account.get("last_error")),
            "next_reset_at": recovery_at,
            "score": score,
        })
    rows.sort(key=lambda row: (
        not row["eligibility"]["eligible"],
        row["eligibility"]["eligible"] and row["score"] < 0,
        -row["score"] if row["eligibility"]["eligible"] else 0,
        row["next_reset_at"] is None,
        row["next_reset_at"] if row["next_reset_at"] is not None else float("inf"),
        row["id"],
    ))
    for row in rows:
        row.pop("score", None)
    return rows


def pool_snapshot(accounts: Optional[list] = None, *, provider: str = "") -> dict:
    if accounts is None:
        from core.accounts import list_accounts
        accounts = list_accounts()
    now = time.time()
    rows = rank_accounts(accounts, provider=provider, now=now)
    # Re-evaluate at the first changing window, even when a later window
    # will continue to block the account. No provider refresh is required.
    next_reset = min((w['reset_at'] for row in rows for w in row['eligibility']['windows'].values()
                      if w['state'] != 'unknown' and w.get('reset_at') is not None), default=None)
    reasons = {}
    for row in rows:
        reason = row["eligibility"].get("reason") or "unknown"
        reasons[reason] = reasons.get(reason, 0) + 1
    return {
        "provider": provider or "",
        "recheck_after_ms": math.ceil((next_reset - now) * 1000) if next_reset is not None else None,
        "accounts": rows,
        "eligible": sum(1 for row in rows if row["eligibility"]["eligible"]),
        "blocked": sum(1 for row in rows if not row["eligibility"]["eligible"]),
        "reasons": reasons,
    }


def selection_plan(
    accounts: Optional[list] = None,
    *,
    provider: str = "",
    current_account_id: str = "",
    now: Optional[float] = None,
) -> dict:
    """Build a read-only account choice for a future request adapter.

    This function only ranks stored, secret-free account metadata. It never
    refreshes a token, changes a tool credential, or dispatches an upstream
    request. An eligible current account is retained to avoid an unnecessary
    identity change; otherwise the best eligible row is recommended.
    """
    from core.accounts import _norm_provider

    wanted = _norm_provider(provider) if provider else ""
    if not wanted:
        return {
            "format": "ai-switch-account-selection-plan",
            "version": 1,
            "provider": "",
            "current_account_id": str(current_account_id or "").strip(),
            "selected": None,
            "candidates": [],
            "blocked": [],
            "eligible": 0,
            "blocked_count": 0,
            "reasons": {},
            "switch_reason": "provider_required",
            "will_change_account": False,
            "dispatch_ready": False,
        }
    if accounts is None:
        from core.accounts import list_accounts
        accounts = list_accounts(migrate=False)

    rows = rank_accounts(accounts, provider=provider, now=time.time() if now is None else now)
    current_id = str(current_account_id or "").strip()
    current_row = next((row for row in rows if row["id"] == current_id), None) if current_id else None

    selected = None
    switch_reason = "no_current_account"
    current_source = next(
        (account for account in accounts if str(account.get("id") or "") == current_id),
        None,
    ) if current_id else None
    if current_row and current_row["eligibility"]["eligible"]:
        selected = current_row
        switch_reason = "current_account_eligible"
    else:
        eligible = [row for row in rows if row["eligibility"]["eligible"]]
        selected = eligible[0] if eligible else None
        if selected is not None:
            if current_id and current_row is not None:
                switch_reason = "current_account_blocked"
            elif current_id:
                if current_source is not None and wanted:
                    switch_reason = "current_account_provider_mismatch"
                else:
                    switch_reason = "current_account_missing_from_pool"
            else:
                switch_reason = "no_current_account"
        elif current_row and not current_row["eligibility"]["eligible"]:
            switch_reason = "current_account_blocked_no_candidate"
        elif current_id:
            switch_reason = (
                "current_account_provider_mismatch"
                if current_source is not None and wanted
                else "current_account_missing_no_candidate"
            )
        else:
            switch_reason = "no_current_account_no_candidate"

    candidates = [
        row for row in rows
        if row["eligibility"]["eligible"] and (selected is None or row["id"] != selected["id"])
    ]
    blocked = [row for row in rows if not row["eligibility"]["eligible"]]
    reasons = {}
    for row in rows:
        reason = row["eligibility"].get("reason") or "unknown"
        reasons[reason] = reasons.get(reason, 0) + 1
    return {
        "format": "ai-switch-account-selection-plan",
        "version": 1,
        "provider": wanted,
        "current_account_id": current_id,
        "selected": selected,
        "candidates": candidates,
        "blocked": blocked,
        "eligible": sum(1 for row in rows if row["eligibility"]["eligible"]),
        "blocked_count": len(blocked),
        "reasons": reasons,
        "switch_reason": switch_reason,
        "will_change_account": bool(selected and selected["id"] != current_id),
        "dispatch_ready": False,
    }


def refresh_and_store_singleflight(account_id: str) -> dict:
    """Coalesce concurrent refreshes without caching later manual requests."""
    key = str(account_id)
    with _REFRESH_LOCK:
        flight = _REFRESH_INFLIGHT.get(key)
        owner = flight is None
        if owner:
            flight = {"event": threading.Event(), "result": None}
            _REFRESH_INFLIGHT[key] = flight
    if not owner:
        flight["event"].wait()
        return dict(flight["result"] or {"status": "error", "lastError": "refresh result unavailable"})

    try:
        from core.account_quota import refresh_and_store
        result = refresh_and_store(key)
        if not isinstance(result, dict):
            result = {"status": "error", "lastError": "invalid quota result"}
    except Exception as exc:  # pragma: no cover - defensive boundary
        result = {"status": "error", "lastError": str(exc)[:160]}
    with _REFRESH_LOCK:
        flight["result"] = dict(result)
        if _REFRESH_INFLIGHT.get(key) is flight:
            _REFRESH_INFLIGHT.pop(key, None)
        flight["event"].set()
    return result
