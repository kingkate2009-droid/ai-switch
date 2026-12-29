"""Optional background health-check scheduler with pause/status/history."""
from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timezone
from typing import Any, Optional

log = logging.getLogger(__name__)

_stop = threading.Event()
_pause = threading.Event()  # set = paused (skip runs, keep thread)
_wake = threading.Event()
_thread: Optional[threading.Thread] = None
_lock = threading.Lock()
_run_lock = threading.Lock()

_state: dict[str, Any] = {
    "last_started_at": None,
    "last_finished_at": None,
    "last_error": None,
    "last_summary": None,
    "last_run_id": None,
    "running_now": False,
    "next_run_at": None,
    "runs_count": 0,
    "thread_started_at": None,
    "current_completed": 0,
    "current_total": 0,
    "current_updated_at": None,
}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _epoch() -> float:
    return time.time()


# Budget alerts must fire even when scheduled health checks are off, so they get
# their own throttled tick inside the loop below.
_BUDGET_CHECK_INTERVAL = 300
_budget_last_check = 0.0


def _maybe_notify_budgets() -> None:
    """Evaluate budget limits and push alerts. Never raises."""
    global _budget_last_check
    now = _epoch()
    if now - _budget_last_check < _BUDGET_CHECK_INTERVAL:
        return
    _budget_last_check = now
    try:
        from core import budget, notify

        if not notify.is_enabled():
            return
        snap = budget.snapshot()
        budget.notify_alerts(snap.get("alerts") or [])
    except Exception as e:
        log.warning("Budget notification check failed: %s", e)


def _set_next_run(seconds: float) -> None:
    if seconds is None or seconds < 0:
        _state["next_run_at"] = None
        return
    _state["next_run_at"] = datetime.fromtimestamp(
        _epoch() + float(seconds), tz=timezone.utc
    ).isoformat()


def run_health_check(
    *,
    source: str = "manual",
    include_disabled: bool = True,
    only_due: bool = False,
    force: bool = False,
) -> dict:
    """Run a health check once, record history. Thread-safe (skips if busy).

    only_due: skip keys not yet due (adaptive interval). Scheduled runs use this.
    force: ignore due schedule (manual full sweep).
    """
    if not _run_lock.acquire(blocking=False):
        return {
            "ok": False,
            "busy": True,
            "error": "health check already running",
            "summary": _state.get("last_summary"),
        }
    try:
        _state["running_now"] = True
        _state["last_started_at"] = _now_iso()
        _state["last_error"] = None
        _state["current_completed"] = 0
        _state["current_total"] = 0
        _state["current_updated_at"] = _state["last_started_at"]
        started = _epoch()
        from core.health_checker import check_all_keys
        from core.health_history import append_run, summarize_results

        # manual default = force full; scheduled = only_due
        if source == "manual" and not only_due:
            force = True
        def _progress(completed: int, total: int, phase: str = "") -> None:
            _state["current_completed"] = int(completed)
            _state["current_total"] = int(total)
            _state["current_updated_at"] = _now_iso()
            if phase:
                _state["current_phase"] = phase

        _state["current_phase"] = "probing"
        # Manual bulk also uses quick key-health (1–2 models, fail-fast). Full
        # per-model matrices stay on "check models" / single-model endpoint probe.
        results = check_all_keys(
            include_disabled=include_disabled,
            only_due=only_due,
            force=force,
            quick=True,
            concurrency=16 if source == "scheduled" else 8,
            max_round_seconds=1800 if source == "scheduled" else 0,
            progress_callback=_progress,
        )
        _state["current_phase"] = "history"
        summary = summarize_results(results)
        elapsed_ms = int((_epoch() - started) * 1000)
        # compact per-key for history (no secrets / large model lists)
        compact = []
        for r in results or []:
            compact.append({
                "vendor_id": r.get("vendor_id"),
                "key_id": r.get("key_id"),
                "healthy": r.get("healthy"),
                "latency_ms": r.get("latency_ms"),
                "error": (r.get("error") or "")[:200] if r.get("healthy") is False else None,
                "skipped": bool(r.get("skipped")),
                "ok_streak": r.get("ok_streak"),
                "fail_streak": r.get("fail_streak"),
                "schedule_mode": r.get("schedule_mode"),
            })
        rec = append_run({
            "source": source,
            "started_at": _state["last_started_at"],
            "finished_at": _now_iso(),
            "duration_ms": elapsed_ms,
            "ok": summary["ok"],
            "fail": summary["fail"],
            "unknown": summary["unknown"],
            "skipped": summary.get("skipped", 0),
            "probed": summary.get("probed", summary["total"]),
            "total": summary["total"],
            "failures": summary["failures"],
            "results": compact,
        })
        _state["last_finished_at"] = rec.get("finished_at")
        _state["last_summary"] = {
            "ok": summary["ok"],
            "fail": summary["fail"],
            "unknown": summary["unknown"],
            "skipped": summary.get("skipped", 0),
            "probed": summary.get("probed", summary["total"]),
            "total": summary["total"],
            "duration_ms": elapsed_ms,
            "source": source,
        }
        _state["last_run_id"] = rec.get("id")
        _state["runs_count"] = int(_state.get("runs_count") or 0) + 1
        log.info(
            "Health check done source=%s ok=%s fail=%s (%sms)",
            source, summary["ok"], summary["fail"], elapsed_ms,
        )
        # Push failing keys / dead vendors out to the configured channels.
        try:
            from core.health_checker import notify_health_failures

            notify_health_failures(results)
        except Exception as e:
            log.warning("Health failure notify skipped: %s", e)
        return {"ok": True, "busy": False, "run_id": rec.get("id"), "summary": _state["last_summary"], "results": results}
    except Exception as e:
        log.warning("Health check failed: %s", e)
        _state["last_error"] = str(e)[:300]
        _state["last_finished_at"] = _now_iso()
        try:
            from core.health_history import append_run
            rec = append_run({
                "source": source,
                "started_at": _state.get("last_started_at"),
                "finished_at": _state["last_finished_at"],
                "error": str(e)[:300],
                "ok": 0,
                "fail": 0,
                "total": 0,
            })
            _state["last_run_id"] = rec.get("id")
        except Exception:
            pass
        return {"ok": False, "busy": False, "error": str(e), "summary": _state.get("last_summary")}
    finally:
        _state['current_phase'] = 'done'
        _state["running_now"] = False
        _run_lock.release()


def _loop() -> None:
    # Do not compete with first-page reads immediately after process startup.
    # Explicit manual runs still start at once through run_health_check().
    initial_wait = True
    while not _stop.is_set():
        try:
            from core.data import get_settings
            settings = get_settings() or {}
            enabled = bool(settings.get("health_check_enabled"))
            interval = int(settings.get("check_interval_seconds") or 300)
            if interval < 60:
                interval = 60

            # Independent of the health-check schedule: push budget alerts.
            _maybe_notify_budgets()

            if not enabled:
                _set_next_run(None)
                _wake.wait(5)
                _wake.clear()
                continue

            if _pause.is_set():
                _set_next_run(None)
                _wake.wait(2)
                _wake.clear()
                continue

            if initial_wait:
                initial_wait = False
                # Recover overdue keys shortly after restart, rather than
                # postponing them by another full configured interval.
                _set_next_run(5)
                _wake.wait(5)
                _wake.clear()
                if _stop.is_set():
                    return
                continue

            log.info("Scheduled health check starting (base interval=%ss, due-only)", interval)
            # only_due: keys with consecutive ok/fail streaks use longer next_check_at
            run_health_check(source="scheduled", include_disabled=True, only_due=True)
            # Per-key next_check_at controls probe frequency. A short dispatcher
            # tick also honours adaptive intervals shorter than the base and
            # promptly resumes keys deferred by the round deadline.
            _set_next_run(min(interval, 60))
            _wake.wait(min(interval, 60))
            _wake.clear()
        except Exception as e:
            log.warning("Scheduler loop error: %s", e)
            _state["last_error"] = str(e)[:300]
            _wake.wait(10)
            _wake.clear()


def start_scheduler() -> None:
    global _thread
    with _lock:
        if _thread and _thread.is_alive():
            _stop.clear()
            _wake.set()
            return
        _stop.clear()
        _wake.clear()
        _thread = threading.Thread(target=_loop, name="ai-switch-health-scheduler", daemon=True)
        _thread.start()
        _state["thread_started_at"] = _now_iso()
        log.info("Background scheduler thread started (health checks off until health_check_enabled=true; budget notifications run regardless)")


def stop_scheduler() -> None:
    _stop.set()
    _wake.set()


def restart_scheduler() -> None:
    """Ensure thread is running; loop re-reads settings."""
    # The loop re-reads settings. Stopping then sleeping briefly could leave
    # a live thread with _stop set, so start_scheduler refused to replace it.
    start_scheduler()
    _wake.set()


def pause_scheduler() -> dict:
    """Temporarily pause scheduled runs (does not change settings)."""
    _pause.set()
    _wake.set()
    _set_next_run(None)
    return get_status()


def resume_scheduler() -> dict:
    """Resume after pause; does not force-enable settings."""
    _pause.clear()
    from core.data import get_settings
    if (get_settings() or {}).get("health_check_enabled"):
        start_scheduler()
    _wake.set()
    return get_status()


def is_paused() -> bool:
    return _pause.is_set()


def is_thread_alive() -> bool:
    return bool(_thread and _thread.is_alive())


def enable_monitoring(*, interval: Optional[int] = None) -> dict:
    """Turn on scheduled health checks in settings and ensure thread + not paused."""
    from core.data import update_settings, get_settings
    kwargs: dict[str, Any] = {"health_check_enabled": True}
    if interval is not None:
        iv = max(60, int(interval))
        kwargs["check_interval_seconds"] = iv
    update_settings(**kwargs)
    _pause.clear()
    if not is_thread_alive():
        start_scheduler()
    _wake.set()
    # set approximate next run
    s = get_settings() or {}
    iv = int(s.get("check_interval_seconds") or 300)
    if not _state.get("running_now"):
        _set_next_run(min(iv, 5))  # loop picks up within a few seconds when enabled
    return get_status()


def disable_monitoring() -> dict:
    """Turn off scheduled health checks; keep thread for quick re-enable."""
    from core.data import update_settings
    update_settings(health_check_enabled=False)
    _wake.set()
    _set_next_run(None)
    return get_status()


def get_status(*, storage_status: Optional[dict] = None) -> dict:
    from core.data import get_settings
    # A status probe must remain useful while another process holds SQLite.
    # Callers that already ran the bounded storage probe can avoid a second
    # blocking document read and still report thread liveness accurately.
    storage_available = storage_status is None or (
        storage_status.get("responsive") and storage_status.get("readable")
    )
    if not storage_available:
        settings = {}
    else:
        try:
            settings = get_settings() or {}
        except Exception as exc:
            settings = {}
            storage_available = False
            storage_status = {**(storage_status or {}), 'readable': False, 'error': type(exc).__name__}
    enabled = bool(settings.get("health_check_enabled"))
    interval = int(settings.get("check_interval_seconds") or 300)
    if interval < 60:
        interval = 60
    paused = _pause.is_set()
    alive = is_thread_alive()
    # derive human state
    if not storage_available:
        state = "storage_unavailable"
    elif _state.get("running_now"):
        state = "running"
    elif not enabled:
        state = "stopped"
    elif paused:
        state = "paused"
    elif alive:
        state = "watching"
    else:
        state = "idle"

    return {
        "state": state,
        "enabled": enabled if storage_available else None,
        "paused": paused,
        "thread_alive": alive,
        "running_now": bool(_state.get("running_now")),
        "interval_seconds": interval if storage_available else None,
        "last_started_at": _state.get("last_started_at"),
        "last_finished_at": _state.get("last_finished_at"),
        "last_error": _state.get("last_error"),
        "last_summary": _state.get("last_summary"),
        "last_run_id": _state.get("last_run_id"),
        "next_run_at": _state.get("next_run_at") if enabled and not paused else None,
        "runs_count_session": int(_state.get("runs_count") or 0),
        "current_completed": int(_state.get("current_completed") or 0),
        "current_phase": _state.get('current_phase'),
        "current_total": int(_state.get("current_total") or 0),
        "current_updated_at": _state.get("current_updated_at"),
        "thread_started_at": _state.get("thread_started_at"),
        "health_auto_disable": bool(settings.get("health_auto_disable")),
        "health_auto_failover": bool(settings.get("health_auto_failover")),
        "storage": storage_status,
    }
