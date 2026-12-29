"""Detect repeatable quality regressions without scheduling model requests."""
from collections import Counter
from datetime import datetime
from functools import lru_cache
import hmac
import json
import secrets

MIN_DROP = 15.0
MIN_SHARED_LOSSES = 2
CONFIRM_RUNS = 2
VERSION = 4
MAX_SUITES = 6  # Three profiles, each with one or two repeats.
ROUTE_KEY = "quality_regression_signing_key"
PRIVATE_FIELDS = frozenset((ROUTE_KEY, "_regression_state", "_quality_route_revision",
                            "_quality_endpoint_revisions", "_quality_verified_endpoints"))
POLICY = {"min_drop": MIN_DROP, "min_shared_losses": MIN_SHARED_LOSSES, "runs": CONFIRM_RUNS}


def route_snapshot(vendor, key):
    from core.data import vendor_headers
    from core.providers import normalize_api_url

    # Header names are case insensitive. For duplicates, keep the value that
    # requests' case-insensitive header map will actually send.
    headers = {name.lower(): value for name, value in vendor_headers(vendor).items()}
    return (str(vendor.get("id") or ""), str(key.get("id") or ""), str(vendor.get("provider") or ""),
            normalize_api_url(vendor.get("proxy_target") or vendor.get("api_url") or ""),
            vendor.get("endpoint_type"), sorted(headers.items()), str(key.get("api_key") or ""),
            vendor.get("_quality_route_revision"), key.get("_quality_route_revision"))


def evaluation_snapshot(vendor, key, model_id):
    return route_snapshot(vendor, key), model_id, (key.get("_quality_endpoint_revisions") or {}).get(model_id)


def rotate_route(target):
    target["_quality_route_revision"] = secrets.token_hex(16)


def vendor_route_changed(vendor):
    rotate_route(vendor)
    for key in vendor.get("keys") or []:
        invalidate(key)


def route_marker(snapshot, *, create=False):
    """Use a local salt kept outside reports and configuration exports."""
    from core.data import edit_kv_payload, load_kv_payload

    salt = load_kv_payload(ROUTE_KEY)
    if not salt and create:
        with edit_kv_payload(ROUTE_KEY, {}) as entry:
            salt = {"salt": entry.setdefault("salt", secrets.token_hex(32))}
    if not salt:
        return None
    return hmac.digest(bytes.fromhex(salt["salt"]), json.dumps(snapshot).encode(), "sha256").hex()


def _time(value):
    try:
        result = datetime.fromisoformat(value)
        return result if result.tzinfo is not None else None
    except (ValueError, TypeError):
        return None


@lru_cache(maxsize=MAX_SUITES)
def _suite(profile, repeats):
    from core.quality_benchmarks import select_cases, suite_id

    return suite_id(profile, repeats), {(case["id"], repeat): case["category"]
                                        for case in select_cases(profile) for repeat in range(1, repeats + 1)}


def _suite_slots(record):
    from core.quality_benchmarks import BENCHMARK_VERSION

    profile, repeats = record.get("profile"), record.get("repeats")
    if (record.get("benchmark_version") != BENCHMARK_VERSION or profile not in ("quick", "standard", "community", "center")
            or type(repeats) is not int or repeats not in (1, 2)):
        return None
    if profile == 'center':
        from core.quality_benchmarks import select_cases, suite_id
        try:
            cases = select_cases(profile, record.get('case_ids'))
        except ValueError:
            return None
        if suite_id(profile, repeats, cases=cases) != record.get('suite_id'):
            return None
        return {(c['id'], n): c['category'] for c in cases for n in range(1, repeats + 1)}
    ident, slots = _suite(profile, repeats)
    return slots if record.get("suite_id") == ident else None


def _answers(record):
    """Use fully graded sheets only; retries can change the request shape."""
    slots = _suite_slots(record)
    if not slots or record.get("status") != "completed":
        return None
    expected = dict(slots)
    rows = record.get("results")
    if (not isinstance(rows, list) or len(rows) != len(expected)
            or record.get("completed") != len(expected) or record.get("total") != len(expected)):
        return None
    counts = Counter()
    correct = Counter()
    categories = Counter(expected.values())
    repeats = record.get("repeats")
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("id"), str) or type(row.get("repeat")) is not int:
            return None
        slot = (row.get("id"), row.get("repeat"))
        if (slot not in expected or expected.pop(slot) != row.get("category")
                or row.get("status") not in ("passed", "failed") or row.get("truncated")
                or type(row.get("attempts")) is not int or row["attempts"] != 1
                or type(row.get("request_count")) is not int or row["request_count"] != 1
                or row.get("correct") is not (row["status"] == "passed")):
            return None
        if row["correct"]:
            counts[row["id"]] += 1
            correct[row["category"]] += 1
    dimensions = [round(correct[category] / total * 100, 1) for category, total in categories.items()]
    score = round(sum(dimensions) / len(dimensions), 1)
    return score, sorted(case for case, count in counts.items() if count == repeats)


def _observation(record, score=None):
    return {"at": record.get("checked_at"), "job_id": record.get("job_id"), "score": score}


def _state(record):
    state = record.get("_regression_state") if isinstance(record, dict) else None
    return state if isinstance(state, dict) and state.get("version") == VERSION else {}


def report_is_older(record, previous):
    checked = _time(record.get("checked_at"))
    latest = (_time(previous.get("checked_at")), _time(_state(previous).get("through")))
    return bool(checked and any(at and checked <= at for at in latest))


def _public(state, latest):
    baseline = state.get("baseline") or []
    return {
        "status": latest["status"], "active": bool(state.get("active")), "latest": latest, "baseline": baseline,
        "baseline_score": round(sum(run["score"] for run in baseline) / len(baseline), 1) if baseline else None,
        "confirmation": state.get("confirmation", []), "confirmed_cases": state.get("confirmed_cases", []),
        "events": state.get("events", []),
    }


def advance(record, previous, route_marker):
    """Advance the matching suite; protocol/settings changes reset prior cohorts."""
    old = _state(previous)
    started, checked = _time(record.get("started_at")), _time(record.get("checked_at"))
    through = max(filter(None, (_time(old.get("through")), _time(previous.get("checked_at")))), default=None)
    latest = dict(_observation(record), suite_id=record.get("suite_id"), endpoint=record.get("endpoint"),
                  profile=record.get("profile"), repeats=record.get("repeats"),
                  benchmark_version=record.get("benchmark_version"))
    if record.get('profile') == 'center':
        latest['case_ids'] = record.get('case_ids')
    if not started or not checked or checked <= started or not _suite_slots(record):
        return old, _public({}, dict(latest, status="inconclusive", drop=None))
    suite = record["suite_id"]
    context = [record.get("endpoint"), record.get("settings")]
    suites = {ident: cohort for ident, cohort in old.get("suites", {}).items()
              if old.get("route") == route_marker and cohort.get("context") == context}
    conditions_changed = len(suites) != len(old.get("suites", {}))
    prior = suites.pop(suite, None)
    state = dict(prior) if prior else {
        "context": context, "seed": None, "baseline": [], "stable_passes": [],
        "pending": None, "confirmation": [], "recovery": None, "active": False,
    }
    overlapping = bool(through and started < through)
    answers = None if overlapping else _answers(record)
    drop = None
    if not answers:
        state.update(pending=None, recovery=None)
        status = "overlapping" if overlapping else "inconclusive"
    elif not state["baseline"]:
        seed = state["seed"]
        score, passes = answers
        latest["score"] = score
        if seed and round(abs(seed["run"]["score"] - score), 1) <= MIN_DROP:
            state.update(seed=None, baseline=[seed["run"], latest],
                         stable_passes=sorted(set(seed["passes"]) & set(passes)))
            status = "stable"
        else:
            state["seed"] = {"run": latest, "passes": passes}
            status = "conditions_changed" if conditions_changed else "collecting"
    else:
        score, passes = answers
        latest["score"] = score
        baseline_score = round(sum(run["score"] for run in state["baseline"]) / len(state["baseline"]), 1)
        drop = round(baseline_score - score, 1)
        losses = sorted(set(state["stable_passes"]) - set(passes))
        pending = state["pending"]
        if drop >= MIN_DROP and len(losses) >= MIN_SHARED_LOSSES:
            state["recovery"] = None
            shared = sorted(set(pending["lost_cases"]) & set(losses)) if pending else []
            current = dict(latest, drop=drop, lost_cases=losses)
            if len(shared) >= MIN_SHARED_LOSSES and not state["active"]:
                state.update(active=True, confirmation=[pending, current], confirmed_cases=shared)
            state["pending"] = current
            status = "degraded" if state["active"] else "suspected"
            latest["lost_cases"] = losses
        else:
            state["pending"] = None
            if not state["active"]:
                status = "unconfirmed" if drop >= MIN_DROP else "stable"
            elif drop >= MIN_DROP:
                state["recovery"] = None
                status = "unconfirmed"
            elif state["recovery"] is None:
                state["recovery"] = latest
                status = "recovering"
            else:
                state.update(active=False, recovery=None)
                status = "recovered"
    latest = dict(latest, status=status, drop=drop)
    state["events"] = state.get("events", [])[-7:] + [dict(latest, active=state["active"])]
    suites[suite] = state
    if len(suites) > MAX_SUITES:
        # SQLite serializes dicts with sorted keys in some paths: evict by time, not key order.
        suites.pop(min(suites, key=lambda ident: _time(suites[ident]["events"][-1]["at"])))
    return {"version": VERSION, "route": route_marker, "through": max(through or checked, checked).isoformat(),
            "suites": suites}, _public(state, latest)


def public_report(record):
    return {k: v for k, v in record.items() if k not in PRIVATE_FIELDS}


def has_state(record):
    return bool(_state(record))


def invalidate(key, model_id=None):
    """Keep report contents/history, but detach locally comparable evidence."""
    scores = key.get("quality_scores")
    if not isinstance(scores, dict):
        return
    updated = dict(scores)
    for mid, record in scores.items():
        if ((model_id is None or mid == model_id) and isinstance(record, dict)
                and {"_regression_state", "regression", "regressions"}.intersection(record)):
            public = current_report(record, None, '', {})
            public.pop("regressions")
            updated[mid] = public
    key["quality_scores"] = updated


def endpoint_changed(key, model_id):
    revisions = dict(key.get("_quality_endpoint_revisions") or {})
    revisions[model_id] = secrets.token_hex(16)
    key["_quality_endpoint_revisions"] = revisions
    invalidate(key, model_id)


def strip_workspace_state(body):
    """Strip local comparison state from an import/export copy, preserving reports."""
    for fields in (body, body.get("settings")):
        if isinstance(fields, dict):
            for name in PRIVATE_FIELDS:
                fields.pop(name, None)
    for vendor in body.get("vendors") or []:
        if not isinstance(vendor, dict):
            continue
        for name in PRIVATE_FIELDS:
            vendor.pop(name, None)
        for key in vendor.get("keys") or []:
            if not isinstance(key, dict):
                continue
            invalidate(key)
            for name in PRIVATE_FIELDS:
                key.pop(name, None)


def current_report(record, marker, endpoint, settings):
    """Read saved evidence, suppressing alerts from superseded/restored conditions."""
    public = public_report(record)
    state = _state(record)
    suites = []
    if marker and state.get("route") == marker:
        for cohort in state.get("suites", {}).values():
            latest = cohort["events"][-1]
            if cohort["context"] == [endpoint, settings] and _suite_slots(latest):
                suites.append(_public(cohort, latest))
        suites.sort(key=lambda item: _time(item["latest"]["at"]), reverse=True)
    latest = public.pop("regression", None)
    if isinstance(latest, dict):
        match = next((item for item in suites if item["latest"]["suite_id"] == record.get("suite_id") and
                      _time(item["latest"]["at"]) == _time(record.get("checked_at"))), None)
        if match:
            public["regression"] = match
        elif _suite_slots(record):
            status = latest.get("status")
            if status not in ("inconclusive", "overlapping"):
                status = "conditions_changed"
            public["regression"] = _public({}, dict(_observation(record), status=status, drop=None,
                suite_id=record.get("suite_id"), endpoint=record.get("endpoint"),
                profile=record.get("profile"), repeats=record.get("repeats")))
    public["regressions"] = suites
    return public


def catalog_status(status):
    return {k: status.get(k) for k in ("status", "active", "baseline_score", "latest")} if isinstance(status, dict) else None
