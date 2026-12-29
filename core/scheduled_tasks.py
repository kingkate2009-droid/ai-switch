"""Persistent, opt-in generation/report schedules, independent of health monitoring.

Claim before sending. Only opted-in workflows may try one explicit fallback.
No credentials or signed output URLs are persisted in this store.
"""
import base64
import copy
import hashlib
from datetime import datetime, timedelta, timezone
import http.client
import ipaddress
import io
import json
import math
import os
from pathlib import Path
import re
import socket
import ssl
import stat
import threading
import logging
import time
from urllib.parse import urljoin, urlsplit
import uuid
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from core import chat, chat_media, data, scheduled_outputs
from core.scheduled_outputs import REPORTS

STORE = 'scheduled_image_tasks_v1'
MAX_BYTES = 20 * 1024 * 1024
_thread = None
_thread_lock = threading.Lock()
_stop = threading.Event()
_recovered = False


class TaskError(ValueError):
    pass


def _now():
    return datetime.now(timezone.utc)


def _date(value):
    try:
        result = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
        if result.tzinfo is None:
            raise ValueError()
        return result.astimezone(timezone.utc)
    except (ValueError, TypeError, OverflowError):
        raise TaskError('invalid_time') from None


def _writable():
    if data.is_read_only():
        raise TaskError('read_only')


def output_directory(value):
    if not isinstance(value, str) or not value.strip() or len(value) > 4096 or '\x00' in value:
        raise TaskError('invalid_directory')
    path = Path(value.strip()).expanduser()
    if not path.is_absolute():
        raise TaskError('absolute_directory_required')
    try:
        path = path.resolve(strict=True)
        if not path.is_dir() or not os.access(path, os.W_OK | os.X_OK):
            raise TaskError('directory_not_writable')
    except (OSError, RuntimeError):
        raise TaskError('directory_not_writable') from None
    return path


def directories(value=None):
    """Explicit server directory picker: list subdirectories, never file contents."""
    try:
        path = Path(value or Path.home()).expanduser()
        if not path.is_absolute():
            raise TaskError('absolute_directory_required')
        path = path.resolve(strict=True)
        if not path.is_dir():
            raise TaskError('invalid_directory')
        children = sorted((p for p in path.iterdir() if not p.name.startswith('.')
                           and not p.is_symlink() and p.is_dir()), key=lambda p: p.name.casefold())[:200]
        return {'path': str(path), 'parent': str(path.parent),
                'directories': [{'name': p.name, 'path': str(p)} for p in children]}
    except (OSError, RuntimeError, ValueError):
        raise TaskError('directory_unavailable') from None


def prompt_lines(value):
    if not isinstance(value, str) or '\x00' in value:
        raise TaskError('invalid_prompt')
    lines = [line.strip() for line in value.replace('\r\n', '\n').replace('\r', '\n').split('\n') if line.strip()]
    if not lines:
        raise TaskError('invalid_prompt')
    return lines


def _request(task, prompt=None):
    content = prompt if prompt is not None else prompt_lines(task['prompt'])[0]
    if task.get('type') == 'text' and task.get('template'):
        content = task['template'].replace('{{content}}', content)
    return {'mode': task.get('type', 'image'), 'vendor_id': task['vendor_id'], 'key_id': task['key_id'],
            'model': task['model'], 'endpoint': task.get('endpoint') or 'openai_images', 'size': task['size'],
            'messages': [{'role': 'user', 'content': content}]}


def _next(task, now):
    if task['schedule'] == 'once':
        return None
    if task['schedule'] == 'interval':
        # Skip missed occurrences: never replay a backlog of billable calls.
        return (now + timedelta(minutes=task['interval_minutes'])).isoformat()
    zone = ZoneInfo(task['timezone'])
    local = now.astimezone(zone)
    hour, minute = map(int, task['daily_time'].split(':'))
    result = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if result <= local:
        result += timedelta(days=1)
    return result.astimezone(timezone.utc).isoformat()


TEXT_STEPS = ('text', 'transform', 'image_prompt')
FLOW_LIMIT = 12
FLOW_BATCH_LIMIT = 100
FLOW_VARIABLES = re.compile(r'\{\{(content|extra)\}\}')


def _check_condition(condition):
    if (not isinstance(condition, dict) or set(condition) != {'source', 'op', 'value'}
            or condition['op'] not in ('equals', 'not_equals', 'contains', 'not_contains')
            or not isinstance(condition['value'], str) or not condition['value'].strip()
            or len(condition['value']) > 500 or any(c in condition['value'] for c in '\r\n\0')):
        raise TaskError('invalid_condition')


def _matches(condition, text):
    prompt_lines(text)
    op, value = condition['op'], condition['value'].strip()
    matched = value in text if op.endswith('contains') else text.strip() == value
    return not matched if op.startswith('not_') else matched


def _generation_step(spec, *, preview=False):
    kind = spec.get('type')
    if kind not in (*TEXT_STEPS, 'image', 'speak'):
        raise TaskError('invalid_steps')
    allowed = {'type', 'vendor_id', 'key_id', 'model'}
    if kind in TEXT_STEPS:
        allowed.update(('prompt', 'endpoint'))
    if kind == 'text':
        allowed.add('items')
    else:
        allowed.update(('source', 'when'))
        if kind in TEXT_STEPS:
            allowed.add('extra_source')
    allowed.add('fallback')
    if set(spec) - allowed:
        raise TaskError('invalid_steps')
    step = dict(spec)
    if 'when' in step:
        _check_condition(step['when'])
    if not preview:
        _validate_target_fields(step)
    if kind in TEXT_STEPS:
        prompt_lines(step.get('prompt'))
        if kind != 'text' and step['prompt'].count('{{content}}') != 1:
            raise TaskError('invalid_template')
        if 'extra_source' in step and step['prompt'].count('{{extra}}') != 1:
            raise TaskError('invalid_extra')
        if 'items' in step:
            items = step['items']
            if (not isinstance(items, list) or not 1 <= len(items) <= FLOW_BATCH_LIMIT
                    or step['prompt'].count('{{item}}') != 1
                    or any(not isinstance(s, str) or not s.strip() or any(c in s for c in '\r\n\0') for s in items)):
                raise TaskError('invalid_batch')
        if not preview and (not isinstance(step.get('endpoint'), str) or step['endpoint'] not in chat.PROTOCOLS):
            raise TaskError('invalid_endpoint')
    if 'fallback' in step:
        fallback = step['fallback']
        allowed_fallback = {'vendor_id', 'key_id', 'model'} | ({'endpoint'} if kind in TEXT_STEPS else set())
        if (not isinstance(fallback, dict) or set(fallback) - allowed_fallback
                or not all(isinstance(fallback.get(key), str) and fallback.get(key).strip()
                           for key in ('vendor_id', 'key_id', 'model'))):
            raise TaskError('invalid_fallback')
        fallback = dict(fallback)
        _validate_target_fields(fallback)
        endpoint = fallback.get('endpoint', step.get('endpoint'))
        if kind in TEXT_STEPS and (not isinstance(endpoint, str) or endpoint not in chat.PROTOCOLS):
            raise TaskError('invalid_fallback')
        if all(fallback[k] == step.get(k) for k in ('vendor_id', 'key_id', 'model')) and endpoint == step.get('endpoint'):
            raise TaskError('invalid_fallback')
        step['fallback'] = fallback
    return step


def _workflow_steps(raw):
    if not isinstance(raw, list) or not 2 <= len(raw) <= FLOW_LIMIT:
        raise TaskError('invalid_steps')
    kinds = [s.get('type') if isinstance(s, dict) else None for s in raw]
    if not all(isinstance(k, str) for k in kinds):
        raise TaskError('invalid_steps')
    if all(k in REPORTS for k in kinds):
        if len(set(kinds)) != len(kinds) or any(set(s) != {'type'} for s in raw):
            raise TaskError('invalid_steps')
        return raw
    if kinds[0] != 'text' or any(kinds.count(k) > 1 for k in ('text', 'image', 'speak')):
        raise TaskError('invalid_steps')
    steps = [_generation_step(spec) for spec in raw]
    for index, step in enumerate(steps[1:], 1):
        sources = [step.get('source', 1)]
        if 'extra_source' in step:
            sources.append(step['extra_source'])
        if 'when' in step:
            sources.append(step['when']['source'])
        for source in sources:
            if type(source) is not int or not 1 <= source <= index or kinds[source - 1] not in TEXT_STEPS:
                raise TaskError('invalid_source')
    return steps


def _validate_target_fields(task):
    for field, maximum in (('vendor_id', 200), ('key_id', 200), ('model', 500)):
        value = task.get(field)
        if not isinstance(value, str) or not 1 <= len(value.strip()) <= maximum or '\x00' in value:
            raise TaskError('invalid_' + field)
        task[field] = value.strip()


def _binding_key(kind, index):
    # Keep existing keys for pre-upgrade workflows, including suspended runs.
    return str(index) if kind in ('transform', 'image_prompt') else kind


def _step_task(task, step, index):
    kind = step['type']
    return {**task, **step, 'type': 'text' if kind in TEXT_STEPS else kind, 'size': '',
            'endpoint': step.get('endpoint', 'openai_audio' if kind == 'speak' else ''),
            'connection_binding': task.get('_bindings', {}).get(_binding_key(kind, index))}


def _fallback_task(task, step, index):
    fallback = step.get('fallback')
    if not fallback:
        return None
    target = _step_task(task, {**step, **fallback}, index)
    target.pop('fallback', None)
    target['connection_binding'] = task.get('_fallback_bindings', {}).get(_binding_key(step['type'], index))
    return target


def _connection(task):
    from core.chat_video_refs import binding
    try:
        vendor = chat.get_vendor(task['vendor_id'])
        key = next(k for k in vendor['keys'] if str(k['id']) == task['key_id'])
        return binding(vendor, key)
    except (ValueError, TypeError, KeyError, StopIteration):
        raise TaskError('target_unavailable') from None


def _validate(body, previous=None):
    if not isinstance(body, dict):
        raise TaskError('invalid_task')
    allowed = {'name', 'type', 'vendor_id', 'key_id', 'model', 'prompt', 'size', 'output_dir', 'endpoint', 'template', 'notify',
               'schedule', 'run_at', 'interval_minutes', 'daily_time', 'timezone', 'enabled', 'cost_confirmed'}
    if (body.get('type') or (previous or {}).get('type')) == 'workflow':
        allowed.update(('steps', 'budget_usd', 'retry_policy'))
    if set(body) - allowed:
        raise TaskError('invalid_fields')
    task = {**(previous or {}), **body}
    kind = task.get('type', 'image')
    if kind not in TYPES:
        raise TaskError('unsupported_type')
    if previous and previous.get('type', 'image') != kind:
        raise TaskError('task_type_changed')
    task['type'] = kind
    template = task.get('template', '')
    if not isinstance(template, str) or (template and (kind != 'text' or '\x00' in template or template.count('{{content}}') != 1)):
        raise TaskError('invalid_template')
    if not isinstance(task.get('notify', False), bool):
        raise TaskError('invalid_notify')
    name = task.get('name')
    if not isinstance(name, str) or not 1 <= len(name.strip()) <= 120 or '\x00' in name:
        raise TaskError('invalid_name')
    task['name'] = name.strip()
    if kind == 'workflow':
        task['steps'] = _workflow_steps(task.get('steps'))
        budget_usd = task.get('budget_usd', 0)
        if (type(budget_usd) not in (int, float) or not 0 <= budget_usd <= 1000000
                or round(budget_usd, 6) != budget_usd):
            raise TaskError('invalid_budget')
        task['budget_usd'] = round(float(budget_usd), 6)
        policy = task.get('retry_policy', {})
        if (not isinstance(policy, dict) or set(policy) - {'max_attempts'}
                or type(policy.get('max_attempts', 1)) is not int
                or policy.get('max_attempts', 1) not in (1, 2)
                or (task['steps'][0]['type'] in REPORTS and policy.get('max_attempts', 1) != 1)):
            raise TaskError('invalid_retry_policy')
        task['retry_policy'] = {'max_attempts': policy.get('max_attempts', 1)}
        task['prompt'] = '\n'.join(s['type'] for s in task['steps'])
    elif kind in REPORTS:
        task['prompt'] = kind
    else:
        _validate_target_fields(task)
        task['prompt'] = '\n'.join(prompt_lines(task.get('prompt')))
    if kind in REPORTS or kind == 'workflow':
        if kind in scheduled_outputs.DATED_REPORTS or kind == 'workflow':
            try:
                ZoneInfo(task.get('timezone', 'Asia/Shanghai'))
            except (ZoneInfoNotFoundError, ValueError, TypeError):
                raise TaskError('invalid_timezone') from None
        for field in ('vendor_id', 'key_id', 'model'):
            task[field] = ''
        task.pop('connection_binding', None)
    task['endpoint'] = task.get('endpoint', 'openai_chat') if kind == 'text' else ''
    if kind == 'speak':
        task['endpoint'] = 'openai_audio'
        if any(len(line) > 4096 for line in task['prompt'].split('\n')):
            raise TaskError('speech_too_long')
    if kind == 'text' and task['endpoint'] not in chat.PROTOCOLS:
        raise TaskError('invalid_endpoint')
    if not isinstance(task.get('enabled', False), bool):
        raise TaskError('invalid_enabled')
    task['enabled'] = task.get('enabled', False)
    if task['enabled'] and body.get('cost_confirmed') is not True:
        raise TaskError('cost_confirmation_required')
    task.pop('cost_confirmed', None)
    task['output_dir'] = str(output_directory(task.get('output_dir')))
    task['size'] = task.get('size', '') if kind == 'image' else ''
    if task['size'] not in ('', 'auto', '1024x1024', '1536x1024', '1024x1536', '1792x1024', '1024x1792'):
        raise TaskError('invalid_size')
    task['schedule'] = task.get('schedule', 'once')
    now = _now()
    if task['schedule'] == 'once':
        moment = _date(body.get('run_at') if 'run_at' in body else
                       (now + timedelta(hours=1)).isoformat() if previous else task.get('run_at'))
        if moment <= now:
            raise TaskError('future_time_required')
        task['run_at'] = moment.isoformat()
        task['next_run_at'] = moment.isoformat()
    elif task['schedule'] == 'interval':
        minutes = task.get('interval_minutes', 60)
        if isinstance(minutes, bool) or not isinstance(minutes, int) or not 1 <= minutes <= 525600:
            raise TaskError('invalid_interval')
        task['interval_minutes'] = minutes
        task['next_run_at'] = _next(task, now)
    elif task['schedule'] == 'daily':
        if not isinstance(task.get('daily_time'), str) or not re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d', task['daily_time']):
            raise TaskError('invalid_daily_time')
        try:
            task['timezone'] = task.get('timezone', 'Asia/Shanghai')
            ZoneInfo(task['timezone'])
        except (ZoneInfoNotFoundError, ValueError, TypeError):
            raise TaskError('invalid_timezone') from None
        task['next_run_at'] = _next(task, now)
    else:
        raise TaskError('invalid_schedule')
    if previous and task['schedule'] != 'once':
        task['next_run_at'] = (now + timedelta(hours=1)).isoformat()
    # Preparation validates current inventory, exclusions, auth and native path
    # without sending anything. Repeated immediately before a paid execution.
    if kind in REPORTS:
        return task
    if kind == 'workflow':
        task['_bindings'] = {}
        task['_fallback_bindings'] = {}
        for index, step in enumerate(task['steps'], 1):
            if step['type'] not in REPORTS:
                target = _step_task(task, step, index)
                _prepare(target, step.get('prompt', 'draft'))
                task['_bindings'][_binding_key(step['type'], index)] = _connection(target)
                fallback = _fallback_task(task, step, index)
                if fallback:
                    _prepare(fallback, step.get('prompt', 'draft'))
                    task['_fallback_bindings'][_binding_key(step['type'], index)] = _connection(fallback)
        return task
    _prepare(task)
    task['connection_binding'] = _connection(task)
    return task


def _prepare(task, prompt=None):
    try:
        if task.get('type') == 'text':
            return chat.prepare(_request(task, prompt), unlimited_scheduled_text=True)
        if task.get('type') == 'speak':
            return chat.prepare(_request(task, prompt))
        return chat.prepare(_request(task, prompt), unlimited_image_prompt=True)
    except (ValueError, TypeError, KeyError):
        raise TaskError('target_unavailable') from None


def tasks(*, summary=False):
    rows = data.load_kv_payload(STORE, {}).values()
    if summary:
        return [_summary(task) for task in rows]
    return [_public(task) for task in rows]


def _summary(task):
    result = {key: task.get(key) for key in ('id', 'name', 'enabled', 'running_id', 'next_run_at', 'updated_at')}
    result['can_resume'] = bool(not task.get('running_id') and _unfinished(task))
    result['runs'] = [{key: run.get(key) for key in ('id', 'status', 'error', 'started_at', 'finished_at', 'resumed_at', 'progress_at')}
                       | {'summary_only': True,
                          'completed': sum(r.get('status') in ('success', 'resolved_skipped') for r in run.get('results', [])),
                          'total': len(run.get('results', [])), 'file_count': len(run.get('files', [])),
                          'cost_summary': _run_cost(run)}
                      for run in _latest_runs(task)]
    return result


def task_detail(ident):
    task = data.load_kv_payload(STORE, {}).get(ident)
    if task is None:
        raise TaskError('not_found')
    return _public(task)


def _latest_runs(task):
    runs = task.get('runs', [])
    # Legacy stores are append-ordered. Preserve a live claim even if malformed
    # legacy ordering places another entry after it; never discard its lock data.
    if task.get('running_id'):
        active = next((run for run in runs if run['id'] == task['running_id']), None)
        if active is not None:
            return [active]
    return runs[-1:]


def _public(task):
    result = copy.deepcopy(task)
    result['runs'] = _latest_runs(result)
    result.pop('connection_binding', None)
    result.pop('_bindings', None)
    result.pop('_fallback_bindings', None)
    result.pop('_baseline', None)
    for run in result.get('runs', []):
        run.pop('owner_pid', None)
        run.pop('resume_config', None)
        if 'results' in run:
            run['cost_summary'] = _run_cost(run)
    result['can_resume'] = bool(not task.get('running_id') and _unfinished(task))
    return result


def _run_cost(run):
    # A confirmed resume resets request_started, not the charges from earlier sends.
    counts = {'reported': 0, 'estimated': 0, 'unknown': 0}
    costs = []
    for result in run.get('results', []):
        for attempt in result.get('attempts') or ([result] if result.get('request_started') else []):
            cost, state = attempt.get('cost_usd'), attempt.get('cost_status')
            if (state in ('reported', 'estimated') and type(cost) in (float, int)
                    and math.isfinite(cost) and cost >= 0):
                counts[state] += 1
                costs.append(cost)
            else:
                counts['unknown'] += 1
    return dict(counts, total_usd=round(math.fsum(costs), 8), known=len(costs))


def _unfinished(task):
    runs = _latest_runs(task)
    return bool(runs and runs[0].get('status') in ('failed', 'interrupted', 'paused')
                and any(r.get('status') not in ('success', 'resolved_skipped') for r in runs[0].get('results', [])))


def _resume_config(task):
    result = {key: task.get(key) for key in ('vendor_id', 'key_id', 'model', 'prompt', 'size', 'output_dir', 'connection_binding')}
    # Preserve the shape of legacy image config snapshots.
    if task.get('type', 'image') != 'image':
        result.update(type=task['type'], endpoint=task.get('endpoint', ''))
    if task.get('template'):
        result['template'] = task['template']
    if task.get('type') == 'workflow':
        result.update(steps=task['steps'], bindings=task['_bindings'], timezone=task.get('timezone', 'Asia/Shanghai'),
                      budget_usd=task.get('budget_usd', 0))
        if task.get('retry_policy', {}).get('max_attempts', 1) != 1:
            result['retry_policy'] = task['retry_policy']
        if task.get('_fallback_bindings'):
            result['fallback_bindings'] = task['_fallback_bindings']
    return result


def save(body, ident=None):
    _writable()
    old = data.load_kv_payload(STORE, {}).get(ident) if ident else None
    if ident and not old:
        raise TaskError('not_found')
    if old and old.get('running_id'):
        raise TaskError('task_running')
    # Inventory reads take the document lock. Validate before acquiring SQLite's
    # write lock to avoid reversing the document-writer lock order.
    task = _validate(body, old)
    if old and _unfinished(old) and task['enabled']:
        raise TaskError('resume_required')
    with data.edit_kv_payload(STORE, {}) as rows:
        current = rows.get(ident) if ident else None
        if ident and not current:
            raise TaskError('not_found')
        if current and current.get('running_id'):
            raise TaskError('task_running')
        if current != old:
            raise TaskError('task_changed')
        if not old and len(rows) >= 200:
            raise TaskError('task_limit')
        task.update(id=ident or uuid.uuid4().hex, updated_at=_now().isoformat())
        task.setdefault('created_at', task['updated_at'])
        task['runs'] = _latest_runs(task)
        rows[task['id']] = task
        return _public(task)


def delete(ident):
    _writable()
    with data.edit_kv_payload(STORE, {}) as rows:
        if ident not in rows:
            raise TaskError('not_found')
        if rows[ident].get('running_id'):
            raise TaskError('task_running')
        del rows[ident]


def pause(ident):
    _writable()
    with data.edit_kv_payload(STORE, {}) as rows:
        if ident not in rows:
            raise TaskError('not_found')
        rows[ident]['enabled'] = False
        rows[ident]['runs'] = _latest_runs(rows[ident])
        return _public(rows[ident])


def _result_plan(task):
    prompts = prompt_lines(task['prompt'])
    items = task['steps'][0].get('items') if task.get('type') == 'workflow' else None
    for row in range(len(items) if items else 1):
        for index, prompt in enumerate(prompts, 1):
            result = {'index': row * len(prompts) + index, 'prompt': prompt}
            if items:
                result.update(batch_index=row+1, step_index=index)
            yield result


def claim(ident, *, manual=False, confirmed=False, restart=False, now=None, revision=None):
    _writable()
    now = now or _now()
    if manual and not confirmed:
        raise TaskError('cost_confirmation_required')
    with data.edit_kv_payload(STORE, {}) as rows:
        task = rows.get(ident)
        if not task:
            raise TaskError('not_found')
        if task.get('running_id'):
            raise TaskError('task_running')
        if manual and task.get('type') == 'workflow' and revision != task['updated_at']:
            raise TaskError('task_changed')
        if _unfinished(task) and not restart:
            if manual:
                raise TaskError('resume_required')
            task['enabled'] = False
            return None
        if not manual and (not task['enabled'] or not task.get('next_run_at') or _date(task['next_run_at']) > now):
            return None
        run = {'id': uuid.uuid4().hex, 'status': 'running', 'started_at': now.isoformat(),
               'source': 'manual_restart' if manual and restart else 'manual' if manual else 'scheduled',
               'files': [], 'owner_pid': os.getpid(),
               'resume_config': _resume_config(task),
               'results': [dict(plan, status='pending', files=[], request_started=False) for plan in _result_plan(task)]}
        task['running_id'] = run['id']
        task['runs'] = [run]
        # Consume due occurrence before the network; on crash it is not replayed.
        if not manual:
            task['next_run_at'] = _next(task, now)
            if task['schedule'] == 'once':
                task['enabled'] = False
        return copy.deepcopy(task), copy.deepcopy(run)


def claim_resume(ident, *, confirmed=False, uncertain_action='retry', expected_target=None, revision=None):
    _writable()
    if not confirmed:
        raise TaskError('cost_confirmation_required')
    # An explicit Resume action is the user's authorization to continue. If a
    # prior send may have reached the provider, resume retries that item after
    # the fee confirmation rather than asking the user to type a magic word.
    if uncertain_action is None:
        uncertain_action = 'retry'
    if uncertain_action not in ('retry', 'skip'):
        raise TaskError('invalid_resume_action')
    # Inventory validation must precede the write transaction (document lock
    # order). A cost-confirmed resume uses the currently saved target, never
    # credentials or a guessed identity copied from an earlier successful item.
    snapshot = data.load_kv_payload(STORE, {}).get(ident)
    if snapshot is None:
        raise TaskError('not_found')
    if snapshot.get('running_id'):
        raise TaskError('task_running')
    if not _unfinished(snapshot):
        raise TaskError('nothing_to_resume')
    if expected_target is not None and expected_target != {k: snapshot[k] for k in ('vendor_id', 'key_id', 'model')}:
        raise TaskError('task_changed')
    try:
        if snapshot.get('type') == 'workflow':
            if revision != snapshot['updated_at']:
                raise TaskError('task_changed')
            previous = _latest_runs(snapshot)[0].get('resume_config') or {}
            # A changed cap is confirmed with the new revision. All other
            # execution settings, including fallback bindings, must match.
            if dict(previous, budget_usd=snapshot.get('budget_usd', 0)) != _resume_config(snapshot):
                raise TaskError('flow_changed')
        elif snapshot.get('type') not in REPORTS:
            _prepare(snapshot)
            from core.chat_video_refs import binding
            vendor = chat.get_vendor(snapshot['vendor_id'])
            key = next(k for k in vendor['keys'] if str(k['id']) == snapshot['key_id'])
            if binding(vendor, key) != snapshot['connection_binding']:
                raise TaskError('connection_changed')
    except TaskError:
        raise
    except (ValueError, TypeError, KeyError, StopIteration):
        raise TaskError('target_unavailable') from None
    with data.edit_kv_payload(STORE, {}) as rows:
        task = rows.get(ident)
        if not task:
            raise TaskError('not_found')
        if task.get('running_id'):
            raise TaskError('task_running')
        if not _unfinished(task):
            raise TaskError('nothing_to_resume')
        if _resume_config(task) != _resume_config(snapshot):
            raise TaskError('task_changed')
        run = _latest_runs(task)[0]
        old_config = run.get('resume_config')
        if old_config is not None:
            if (old_config.get('type', 'image') != task.get('type', 'image') or
                    old_config.get('endpoint', '') != task.get('endpoint', '') or
                    old_config.get('template', '') != task.get('template', '') or
                    any(old_config.get(k) != task.get(k) for k in ('prompt', 'size', 'output_dir'))):
                raise TaskError('resume_task_changed')
            if task.get('type') != 'workflow' and old_config != _resume_config(task):
                run.setdefault('target_changes', []).append({
                    'at': _now().isoformat(),
                    'from': {k: old_config.get(k) for k in ('vendor_id', 'key_id', 'model')},
                    'to': {k: task.get(k) for k in ('vendor_id', 'key_id', 'model')},
                })
        if task.get('type') == 'workflow':
            actual = [{k: r[k] for k in ('index', 'prompt', 'step_index', 'batch_index') if k in r} for r in run['results']]
            if actual != list(_result_plan(task)):
                raise TaskError('resume_task_changed')
        elif [r['prompt'] for r in run['results']] != prompt_lines(task['prompt']):
            raise TaskError('resume_task_changed')
        # Old runs without a submission marker cannot prove that no request went out.
        uncertain = [r for r in run['results'] if r['status'] not in ('success', 'resolved_skipped', 'pending', 'skipped')
                     and r.get('request_started', True)]
        if task.get('type') == 'workflow' and uncertain_action == 'skip' and any(r['prompt'] in TEXT_STEPS for r in uncertain):
            raise TaskError('draft_unavailable')
        for result in run['results']:
            if result['status'] in ('success', 'resolved_skipped'):
                continue
            if result in uncertain and uncertain_action == 'skip':
                result.update(status='resolved_skipped', resolution='user_verified_skip')
                continue
            if result in uncertain:
                result['resolution'] = 'user_verified_retry'
                if task.get('type') == 'workflow' and result['prompt'] not in REPORTS and not result.get('attempts'):
                    # Legacy claims have no attempt log. Preserve the uncertain send.
                    result['attempts'] = [dict({k: result[k] for k in ('target', 'started_at', 'finished_at',
                        'duration_ms', 'error', 'cost_status', 'cost_usd') if k in result}, number=1)]
            # Existing saved files are preserved even when a partial prompt is retried.
            result.update(status='pending', request_started=False)
            result.pop('error', None)
            result.pop('finished_at', None)
        run.update(status='running', error='', owner_pid=os.getpid(), resumed_at=_now().isoformat(),
                   resume_count=run.get('resume_count', 0) + 1)
        run.pop('finished_at', None)
        run['resume_config'] = _resume_config(task)
        task.update(running_id=run['id'], runs=[run], enabled=False)
        return copy.deepcopy(task), copy.deepcopy(run)


def _download(url):
    """No vendor headers/cookies, proxies or private-network redirects."""
    for _ in range(4):
        parsed = urlsplit(url)
        if (len(url) > 8192 or parsed.scheme not in ('http', 'https') or not parsed.hostname
                or parsed.username or parsed.password):
            raise TaskError('unsafe_image_url')
        try:
            literal = ipaddress.ip_address(parsed.hostname)
        except ValueError:
            literal = None
        if literal is not None and not literal.is_global:
            raise TaskError('unsafe_image_url')
        port = parsed.port or (443 if parsed.scheme == 'https' else 80)
        addresses = socket.getaddrinfo(parsed.hostname, port, type=socket.SOCK_STREAM)
        if not addresses or any(not ipaddress.ip_address(row[4][0]).is_global for row in addresses):
            raise TaskError('unsafe_image_url')
        # Pin the validated IP, while HTTPS still verifies the original hostname.
        address = addresses[0][4][0]
        conn = (http.client.HTTPSConnection(parsed.hostname, port, timeout=30, context=ssl.create_default_context())
                if parsed.scheme == 'https' else http.client.HTTPConnection(parsed.hostname, port, timeout=30))
        conn._create_connection = lambda addr, timeout, source_address=None: socket.create_connection(
            (address, port), timeout, source_address)
        try:
            conn.request('GET', (parsed.path or '/') + ('?' + parsed.query if parsed.query else ''),
                         headers={'Accept': 'image/*', 'User-Agent': 'AI-Switch/Scheduled-Images'})
            response = conn.getresponse()
            if response.status in (301, 302, 303, 307, 308):
                url = urljoin(url, response.getheader('Location') or '')
                continue
            if response.status != 200:
                raise TaskError('image_download_failed')
            raw = response.read(MAX_BYTES + 1)
            if len(raw) > MAX_BYTES:
                raise TaskError('image_too_large')
            return raw
        finally:
            conn.close()
    raise TaskError('image_redirect_limit')


def _image_bytes(url):
    if not isinstance(url, str):
        raise TaskError('invalid_image')
    if url.startswith('data:image/'):
        if len(url) > MAX_BYTES * 4 // 3 + 100:
            raise TaskError('image_too_large')
        try:
            head, encoded = url.split(',', 1)
            if not head.endswith(';base64'):
                raise ValueError()
            return base64.b64decode(encoded, validate=True)
        except ValueError:
            raise TaskError('invalid_image') from None
    return _download(url)


def _save_image(raw, directory, ident, run_id, index):
    from PIL import Image
    import warnings
    if not raw or len(raw) > MAX_BYTES:
        raise TaskError('image_too_large')
    with warnings.catch_warnings():
        warnings.simplefilter('error', Image.DecompressionBombWarning)
        try:
            with Image.open(io.BytesIO(raw)) as image:
                extension = {'PNG': 'png', 'JPEG': 'jpg', 'WEBP': 'webp'}.get(image.format)
                if not extension or image.width * image.height > 25_000_000:
                    raise TaskError('invalid_image')
                image.verify()
            with Image.open(io.BytesIO(raw)) as image:
                image.load()
        except (OSError, ValueError, Image.DecompressionBombWarning, Image.DecompressionBombError):
            raise TaskError('invalid_image') from None
    # Random names and exclusive creation: never overwrite an existing file.
    filename = f'ai-switch-{ident}-{run_id}-{index}.{extension}'
    path = output_directory(directory)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0)
    fd = os.open(path / filename, flags, 0o600)
    with os.fdopen(fd, 'wb') as output:
        output.write(raw)
        output.flush()
        os.fsync(output.fileno())
    return {'path': str(path / filename), 'bytes': len(raw)}


def _checkpoint(task_id, run, *, final=False, baseline=None):
    """Persist each prompt's progress before proceeding to another billable send."""
    run['progress_at'] = _now().isoformat()
    with data.edit_kv_payload(STORE, {}) as rows:
        task = rows.get(task_id)
        if not task or task.get('running_id') != run['id']:
            raise TaskError('task_changed')
        task['runs'] = _latest_runs(task)
        if baseline is not None:
            task['_baseline'] = baseline
        for item in task['runs']:
            if item['id'] == run['id']:
                item.update(copy.deepcopy(run))
        if final:
            task.pop('running_id', None)
            if run['status'] != 'success':
                task['enabled'] = False


def _media_failure(payload):
    """Persist only controlled categories; never upstream text or credentials."""
    message = payload.get('message') if isinstance(payload, dict) else None
    prefix = 'Upstream HTTP '
    if isinstance(message, str) and message.startswith(prefix):
        code = message[len(prefix):]
        if len(code) == 3 and code.isascii() and code.isdigit() and 100 <= int(code) <= 599:
            return 'upstream_http_' + code
    return {
        'Media generation timed out': 'generation_timeout',
        'Media upstream connection failed': 'upstream_connection_failed',
        'Media response too large': 'media_response_too_large',
        'Upstream media generation failed': 'upstream_generation_failed',
        'Upstream returned no media': 'no_image_result',
        'Invalid media response': 'invalid_media_response',
        'Upstream response timed out': 'generation_timeout',
        'Upstream connection failed': 'upstream_connection_failed',
        'Invalid or oversized upstream stream': 'invalid_media_response',
        'Stream ended before completion': 'incomplete_text_result',
        'Upstream could not complete the response': 'upstream_generation_failed',
    }.get(message if isinstance(message, str) else None, 'generation_failed')


RETRYABLE_ERRORS = frozenset({'upstream_connection_failed', 'generation_timeout', 'upstream_http_408',
                              'upstream_http_429', 'upstream_http_500', 'upstream_http_502',
                              'upstream_http_503', 'upstream_http_504'})


def _image_files(task, run, result, prepared):
    assets, done = [], False
    for frame in chat_media.stream_media(prepared):
        event = next((line[7:].strip() for line in frame.splitlines() if line.startswith('event: ')), '')
        payload = json.loads('\n'.join(line[6:] for line in frame.splitlines() if line.startswith('data: ')))
        if event == 'error':
            raise TaskError('invalid_media_response' if assets or done else _media_failure(payload))
        if event == 'media':
            assets = payload.get('assets') or []
        if event == 'done':
            done = True
    if not done or not assets:
        raise TaskError('no_image_result')
    result.setdefault('cost_status', 'unknown')
    for index, asset in enumerate(assets[:4]):
        yield _save_image(_image_bytes(asset.get('url')), task['output_dir'], task['id'],
                          run['id'] + '-' + uuid.uuid4().hex, (result['index'] - 1) * 4 + index)


def _markdown_files(task, run, result, prepared):
    report = REPORTS.get(task['type'])
    if report:
        text = report(task)
    else:
        def usage(status, cost, usage):
            result['cost_status'] = 'unknown'
            if status in ('reported', 'estimated') and type(cost) in (int, float) and math.isfinite(cost) and cost >= 0:
                result['cost_status'] = status
                result['cost_usd'] = round(float(cost), 8)
            if isinstance(usage, dict):
                result['usage'] = {key: value for key, value in usage.items()
                                   if key in ('prompt_tokens', 'completion_tokens', 'total_tokens')
                                   and type(value) is int and value >= 0}
        try:
            text = scheduled_outputs.text_result(prepared, on_usage=usage)
        except TypeError as exc:
            # Keep old isolated test doubles and third party adapters callable.
            if 'on_usage' not in str(exc):
                raise
            text = scheduled_outputs.text_result(prepared)
            result['cost_status'] = 'unknown'
        result.setdefault('cost_status', 'unknown')
    if not report and 'steps' in task:
        result['draft_sha256'] = hashlib.sha256(text.encode('utf-8')).hexdigest()
    yield scheduled_outputs.save_markdown(text, task, run, result)


def _speech_files(task, run, result, prepared):
    raw = scheduled_outputs.speech_result(prepared)
    result.setdefault('cost_status', 'unknown')
    yield scheduled_outputs.save_output(raw, 'wav', task, run, result)


EXECUTORS = {'image': _image_files, 'text': _markdown_files, 'speak': _speech_files,
             **dict.fromkeys(REPORTS, _markdown_files)}
TYPES = (*EXECUTORS, 'workflow')


def _draft(task, run, source_index):
    """Only forward the exact draft this run wrote, including after a restart."""
    item = run['results'][source_index - 1]
    if item['status'] != 'success' or item['prompt'] not in TEXT_STEPS or not item['files']:
        raise TaskError('draft_unavailable')
    path = Path(item['files'][-1]['path'])
    if path.parent != output_directory(task['output_dir']) or path.suffix != '.md':
        raise TaskError('draft_unavailable')
    try:
        flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0) | getattr(os, 'O_BINARY', 0)
        with os.fdopen(os.open(path, flags), 'rb') as source:
            if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
                raise TaskError('draft_unavailable')
            raw = source.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES or hashlib.sha256(raw).hexdigest() != item.get('draft_sha256'):
            raise TaskError('draft_unavailable')
        return raw.decode('utf-8')
    except (OSError, UnicodeError):
        raise TaskError('draft_unavailable') from None


def _step_prompt(step, content, *, extra=None, item=None):
    if step['type'] == 'text':
        return step['prompt'] if item is None else step['prompt'].replace('{{item}}', item)
    prompt_lines(content)
    if step['type'] in TEXT_STEPS:
        if 'extra_source' in step:
            prompt_lines(extra)
            values = {'content': content, 'extra': extra}
            return FLOW_VARIABLES.sub(lambda m: values[m[1]], step['prompt'])
        return step['prompt'].replace('{{content}}', content)
    if step['type'] == 'speak' and len(content) > 4096:
        raise TaskError('speech_too_long')
    return content


def debug_step(body):
    """Use explicit samples instead of reading or changing a workflow's outputs."""
    if not isinstance(body, dict) or body.get('action') not in ('preview', 'run'):
        raise TaskError('invalid_steps')
    if set(body) - {'step', 'action', 'sample', 'extra_sample', 'condition_sample', 'timezone', 'output_dir', 'cost_confirmed'}:
        raise TaskError('invalid_fields')
    step = body.get('step')
    if not isinstance(step, dict) or not isinstance(step.get('type'), str):
        raise TaskError('invalid_steps')
    preview = body['action'] == 'preview'
    if not preview:
        _writable()
        if body.get('cost_confirmed') is not True:
            raise TaskError('cost_confirmation_required')
    if step['type'] in REPORTS:
        if set(step) != {'type'}:
            raise TaskError('invalid_steps')
        zone = body.get('timezone', 'Asia/Shanghai')
        try:
            ZoneInfo(zone)
        except (ZoneInfoNotFoundError, ValueError, TypeError):
            raise TaskError('invalid_timezone') from None
        target = dict(step, timezone=zone)
        if preview:
            return {'preview': REPORTS[step['type']](target)}
        prepared = None
    else:
        step = _generation_step(step, preview=preview)
        if 'when' in step and not _matches(step['when'], body.get('condition_sample')):
            return {'skipped': 'condition_false', 'files': []}
        prompt = _step_prompt(step, body.get('sample'), extra=body.get('extra_sample'),
                              item=step['items'][0] if 'items' in step else None)
        if preview:
            return {'preview': prompt}
        target = _step_task({}, step, 1)
        prepared = _prepare(target, prompt)
    target.update(id='debug', output_dir=str(output_directory(body.get('output_dir'))))
    run = {'id': uuid.uuid4().hex}
    _writable()
    try:
        files = list(EXECUTORS[target['type']](target, run, {'index': 1}, prepared))
    except TaskError:
        raise
    except Exception:
        raise TaskError('execution_failed') from None
    return {'files': files}


def _execution_step(task, run, result):
    if task.get('type') != 'workflow':
        return task, result['prompt']
    index = result.get('step_index', result['index'])
    step = task['steps'][index - 1]
    kind = step['type']
    if result['prompt'] != kind:
        raise TaskError('task_changed')
    target = _step_task(task, step, index)
    if kind in REPORTS:
        baselines = task.get('_baseline', {})
        target.pop('_baseline', None)
        if kind in baselines:
            target['_baseline'] = baselines[kind]
        return target, None
    if kind == 'text':
        item = step['items'][result['batch_index']-1] if 'items' in step else None
        return target, _step_prompt(step, None, item=item)

    # Resolve only this row's outputs. A skipped dependency also skips its
    # consumers, while missing or modified files still fail the whole run.
    offset = result['index'] - index
    sources = {step.get('source', 1)}
    if 'when' in step:
        sources.add(step['when']['source'])
    if 'extra_source' in step:
        sources.add(step['extra_source'])
    if any(run['results'][offset + n - 1]['status'] == 'resolved_skipped' for n in sources):
        return None, 'source_skipped'
    drafts = {}

    def read(source):
        if source not in drafts:
            drafts[source] = _draft(task, run, offset + source)
        return drafts[source]

    if 'when' in step:
        condition = read(step['when']['source'])
        if not _matches(step['when'], condition):
            return None, 'condition_false'
    content = read(step.get('source', 1))
    extra = read(step['extra_source']) if 'extra_source' in step else None
    return target, _step_prompt(step, content, extra=extra)


def _notify_finished(task, run):
    if not task.get('notify'):
        return
    try:
        from core import notify
        results = run['results']
        ok = sum(r['status'] == 'success' for r in results)
        failed = sum(r['status'] == 'failed' for r in results)
        skipped = sum(r['status'] == 'resolved_skipped' for r in results)
        notify.notify(notify.EVENT_SCHEDULED_FINISHED, 'AI Switch · ' + run['status'],
                      f"{task.get('type', 'image')} #{task['id'][:8]} · success {ok}/{len(results)} · failed {failed}"
                      + (f' · skipped {skipped}' if skipped else ''),
                      level='info' if run['status'] == 'success' else 'warning',
                      dedup_key=f"scheduled:{task['id']}:{run['status']}")
    except Exception:
        # Delivery cannot invalidate a durable result or cause a new paid send.
        return


def _check_budget(task, run):
    cap = task.get('budget_usd', 0)
    if cap:
        costs = _run_cost(run)
        if costs['unknown']:
            raise TaskError('budget_cost_unknown')
        if costs['total_usd'] >= cap:
            raise TaskError('budget_exceeded')


def _execute_node(task, run, result, target, prompt):
    kind = target.get('type', 'image')
    workflow = task.get('type') == 'workflow' and kind not in REPORTS
    index = result.get('step_index', result['index'])
    step = task['steps'][index - 1] if workflow else {}
    allow_fallback = bool(step.get('fallback')) and task.get('retry_policy', {}).get('max_attempts') == 2
    for fallback in ((False, True) if allow_fallback else (False,)):
        if fallback:
            _writable()
            output_directory(task['output_dir'])
            target = _fallback_task(task, step, index)
        prepared = None
        if kind not in REPORTS:
            _check_budget(task, run)
            prepared = _prepare(target, prompt)
            if _connection(target) != target['connection_binding']:
                raise TaskError('connection_changed')
            result['target'] = {k: target[k] for k in ('vendor_id', 'key_id', 'model')}
            result['request_started'] = True
            if workflow:
                attempts = result.setdefault('attempts', [])
                attempt = dict(number=len(attempts) + 1, target=result['target'], fallback=fallback,
                               started_at=_now().isoformat(), cost_status='unknown')
                if kind == 'text':
                    attempt['endpoint'] = target['endpoint']
                attempts.append(attempt)
                for key in ('cost_status', 'cost_usd', 'usage'):
                    result.pop(key, None)
            _checkpoint(task['id'], run)  # Never send before the attempt is durable.
        start = time.monotonic()
        try:
            for saved in EXECUTORS[kind](target, run, result, prepared):
                result['files'].append(saved)
                run['files'].append(saved)
                if kind == 'image':
                    _checkpoint(task['id'], run)
            return
        except TaskError as exc:
            if workflow:
                attempt['error'] = str(exc)
            if fallback or not allow_fallback or str(exc) not in RETRYABLE_ERRORS or result['files']:
                raise
        except Exception:
            if workflow:
                attempt['error'] = 'execution_failed'
            raise
        finally:
            if workflow:
                attempt.update(finished_at=_now().isoformat(), duration_ms=round((time.monotonic()-start)*1000))
                attempt.update({k: result[k] for k in ('cost_status', 'cost_usd', 'usage') if k in result})
                if any(a.get('cost_status', 'unknown') == 'unknown' for a in attempts):
                    result['cost_status'] = 'unknown'
                    result.pop('cost_usd', None)
        _checkpoint(task['id'], run)  # Preserve the first failure even if fallback preparation fails.


def execute(claimed):
    task, run = claimed
    # Old single-prompt claims remain executable after upgrading the worker.
    if 'results' not in run:
        run['results'] = [dict(plan, status='pending', files=[]) for plan in _result_plan(task)]
    status, error = 'failed', 'generation_failed'
    try:
        _writable()
        if task.get('type', 'image') == 'image' or any(s['type'] == 'image' for s in task.get('steps', [])):
            from PIL import Image  # noqa: F401 -- fail before billing if dependency is missing
        output_directory(task['output_dir'])  # fail before a paid submission
        for result in run['results']:
            if result['status'] in ('success', 'resolved_skipped'):
                continue
            started = time.monotonic()
            result.pop('duration_ms', None)
            result.update(status='running', started_at=_now().isoformat(), request_started=False)
            _checkpoint(task['id'], run)
            _writable()
            output_directory(task['output_dir'])
            target, prompt = _execution_step(task, run, result)
            if target is None:
                result.update(status='resolved_skipped', resolution=prompt, finished_at=_now().isoformat(),
                              duration_ms=round((time.monotonic()-started)*1000))
                _checkpoint(task['id'], run)
                continue
            _execute_node(task, run, result, target, prompt)
            kind = target.get('type', 'image')
            if task.get('type') == 'workflow' and kind in REPORTS and '_baseline' in target:
                task.setdefault('_baseline', {})[kind] = target['_baseline']
            result.update(status='success', finished_at=_now().isoformat(), duration_ms=round((time.monotonic()-started)*1000))
            _checkpoint(task['id'], run, baseline=task.get('_baseline'))
            if task.get('type') == 'workflow' and task.get('budget_usd', 0) and _run_cost(run)['unknown']:
                raise TaskError('budget_cost_unknown')
        status, error = 'success', ''
    except TaskError as exc:
        error = str(exc)
        if error in ('budget_cost_unknown', 'budget_exceeded'):
            status = 'paused'
    except Exception:
        # Do not persist upstream payloads, signed URLs, headers or credentials.
        error = 'execution_failed'
    finally:
        if status != 'success':
            failed = False
            for result in run['results']:
                if status == 'paused':
                    if result['status'] == 'running':
                        result.update(status='failed' if result.get('request_started') else 'pending', error=error,
                                      finished_at=_now().isoformat(), duration_ms=round((time.monotonic()-started)*1000))
                    continue
                if result['status'] == 'running' or (result['status'] == 'pending' and not failed):
                    if result['status'] == 'running':
                        result['duration_ms'] = round((time.monotonic()-started)*1000)
                    result.update(status='failed', error=error, finished_at=_now().isoformat())
                    failed = True
                elif result['status'] == 'pending':
                    result['status'] = 'skipped'
        run.update(status=status, error=error, finished_at=_now().isoformat())
        _checkpoint(task['id'], run, final=True)
        _notify_finished(task, run)


def run_now(ident, confirmed=False, revision=None):
    claimed = claim(ident, manual=True, confirmed=confirmed, revision=revision)
    threading.Thread(target=execute, args=(claimed,), name='ai-switch-image-task', daemon=True).start()
    return {k: v for k, v in claimed[1].items() if k not in ('owner_pid', 'resume_config')}


def restart_now(ident, confirmed=False, revision=None):
    """Start a fresh run from the first prompt, replacing only run history."""
    claimed = claim(ident, manual=True, confirmed=confirmed, restart=True, revision=revision)
    threading.Thread(target=execute, args=(claimed,), name='ai-switch-image-restart', daemon=True).start()
    return {k: v for k, v in claimed[1].items() if k not in ('owner_pid', 'resume_config')}


def resume_now(ident, confirmed=False, uncertain_action=None, expected_target=None, revision=None):
    claimed = claim_resume(ident, confirmed=confirmed, uncertain_action=uncertain_action, expected_target=expected_target, revision=revision)
    threading.Thread(target=execute, args=(claimed,), name='ai-switch-image-resume', daemon=True).start()
    return {k: v for k, v in claimed[1].items() if k not in ('owner_pid', 'resume_config')}


def _owner_alive(pid):
    try:
        if os.name != 'nt':
            os.kill(pid, 0)
            return True
        # os.kill(pid, 0) can terminate a Windows process; use a query handle.
        import ctypes
        from ctypes import wintypes
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = kernel.OpenProcess(0x1000, False, pid)
        if not handle:
            return ctypes.get_last_error() != 87  # Only dead PID is proof of interruption.
        try:
            exit_code = wintypes.DWORD()
            return not kernel.GetExitCodeProcess(handle, ctypes.byref(exit_code)) or exit_code.value == 259
        finally:
            kernel.CloseHandle(handle)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # Cannot prove dead: preserve the lock.


def recover():
    """Startup/first-writable-tick recovery; never triggered by a page read."""
    with data.edit_kv_payload(STORE, {}) as rows:
        for task in rows.values():
            task['runs'] = _latest_runs(task)
            if task.get('running_id'):
                active = next((r for r in task.get('runs', []) if r['id'] == task['running_id']), {})
                if active.get('owner_pid') and _owner_alive(active['owner_pid']):
                    continue  # Another live app worker still owns this run.
                for run in task.get('runs', []):
                    if run['id'] == task['running_id']:
                        run.update(status='interrupted', error='process_interrupted', finished_at=_now().isoformat())
                        for result in run.get('results', []):
                            if result['status'] == 'running':
                                result.update(status='interrupted', error='process_interrupted')
                                if result.get('attempts') and 'finished_at' not in result['attempts'][-1]:
                                    result['attempts'][-1].update(error='process_interrupted', finished_at=run['finished_at'])
                            elif result['status'] == 'pending':
                                result['status'] = 'skipped'
                task.pop('running_id', None)
                task['enabled'] = False


def tick():
    global _recovered
    if data.is_read_only():
        return
    if not _recovered:
        recover()
        _recovered = True
    for task in tasks():
        try:
            claimed = claim(task['id'])
            if claimed:
                execute(claimed)
        except TaskError:
            continue


def _loop():
    while not _stop.wait(5):
        try:
            from core.prompt_updates import dispatch
            dispatch()
        except Exception:
            # A failed library check must not delay existing tasks.
            logging.getLogger(__name__).exception('Cannot schedule prompt update')
        try:
            tick()
        except Exception:
            # Store unavailable: no submission until another successful claim.
            continue


def start():
    global _thread, _recovered
    with _thread_lock:
        if _thread and _thread.is_alive():
            return
        _recovered = False
        if not data.is_read_only():
            recover()
            _recovered = True
        _stop.clear()
        _thread = threading.Thread(target=_loop, name='ai-switch-image-scheduler', daemon=True)
        _thread.start()
