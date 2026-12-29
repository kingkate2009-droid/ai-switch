"""Bounded, observable evaluation jobs. No model calls on status polling."""
from copy import deepcopy
import threading
import time
import uuid

from core.model_quality import evaluate_model_quality, evaluate_key_quality

MAX_RUNNING = 2
RETENTION_SECONDS = 3600
STALL_SECONDS = 150  # two 60s requests (agentic fallback) plus processing margin
CLIENT_LEASE_SECONDS = 120  # allow background-tab timer throttling
_lock = threading.RLock()
_jobs = {}


def _snapshot(job):
    return deepcopy({k: v for k, v in job.items() if not k.startswith('_')})


def _expire():
    now = time.monotonic()
    for ident, job in list(_jobs.items()):
        if job['status'] == 'running' and (now - job['_activity'] > STALL_SECONDS
                                          or now - job['_polled'] > CLIENT_LEASE_SECONDS):
            job['_cancel'].set()
            job.update(status='failed', error='Evaluation stalled; execution stopped', finished_at=time.time())
        if job['_exited'] and now - job['_activity'] > RETENTION_SECONDS:
            del _jobs[ident]


def start_job(vendor_id, key_id, model_id=None, *, profile='standard', repeats=1, case_ids=None):
    case_ids = tuple(sorted(case_ids)) if case_ids is not None else None
    identity = (vendor_id, key_id, model_id, profile, repeats, case_ids)
    with _lock:
        _expire()
        for job in _jobs.values():
            if job['_identity'] == identity and not job['_exited']:
                return _snapshot(job)
        # Cancelled/timed-out workers still count until the network call exits.
        if sum(not job['_exited'] for job in _jobs.values()) >= MAX_RUNNING:
            raise ValueError('Evaluation workers busy; wait for a running request to finish')
        ident = uuid.uuid4().hex
        job = {'id': ident, 'status': 'running', 'vendor_id': vendor_id, 'key_id': key_id,
               'model': model_id, 'started_at': time.time(), 'progress': {'phase': 'starting', 'completed': 0, 'total': 0},
               '_activity': time.monotonic(), '_polled': time.monotonic(),
               '_identity': identity, '_cancel': threading.Event(), '_exited': False}
        _jobs[ident] = job

    def progress(event):
        with _lock:
            if job['status'] == 'running':
                job['progress'] = {**event, 'updated_at': time.time()}
                job['_activity'] = time.monotonic()

    def run():
        try:
            kwargs = dict(profile=profile, repeats=repeats, progress=progress, cancelled=job['_cancel'].is_set,
                          job_id=ident)
            if case_ids is not None:
                kwargs['case_ids'] = case_ids
            result = (evaluate_model_quality(vendor_id, key_id, model_id, **kwargs) if model_id is not None
                      else evaluate_key_quality(vendor_id, key_id, **kwargs))
            with _lock:
                # Include completed evidence even on cancellation, without claiming success.
                job['result'] = result
                if job['status'] == 'running':
                    job.update(status='failed' if result.get('error') else 'completed', error=result.get('error'))
        except Exception as exc:
            with _lock:
                if job['status'] == 'running':
                    # Exception messages can contain credentials or upstream
                    # bodies. Expose only the exception class for diagnosis.
                    job.update(status='failed', error=(
                        'Evaluation worker failed: ' + type(exc).__name__
                    ))
        finally:
            with _lock:
                job.update(_exited=True, _activity=time.monotonic(), finished_at=time.time())

    threading.Thread(target=run, name='quality-' + ident[:8], daemon=True).start()
    def watch():
        while True:
            with _lock:
                _expire()
                if job['_exited'] or job['status'] != 'running':
                    return
            # Independent of the browser: a closed tab must stop future samples.
            job['_cancel'].wait(1)
    threading.Thread(target=watch, name='quality-watch-' + ident[:8], daemon=True).start()
    with _lock:
        return _snapshot(job)


def get_job(ident):
    with _lock:
        _expire()
        if ident in _jobs:
            _jobs[ident]['_polled'] = time.monotonic()
        return _snapshot(_jobs[ident]) if ident in _jobs else None


def list_jobs():
    """List retained jobs without touching client leases or starting work."""
    with _lock:
        return [_snapshot(job) for job in sorted(_jobs.values(), key=lambda item: item['started_at'], reverse=True)]


def cancel_job(ident):
    with _lock:
        job = _jobs.get(ident)
        if not job:
            return None
        if job['status'] == 'running':
            job['_cancel'].set()
            job.update(status='cancelled', finished_at=time.time())
        return _snapshot(job)
