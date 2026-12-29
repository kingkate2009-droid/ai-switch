"""Non-image outputs. Reports are local counts, never credential/config exports."""
import base64
from collections import Counter
import json
import hashlib
import math
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
import os
import uuid

from core import chat, data


def text_result(prepared, on_usage=None):
    from core.scheduled_tasks import TaskError, _media_failure, MAX_BYTES
    parts, size, done, ready = [], 0, False, False
    for frame in chat.stream_chat(prepared):
        event = next((line[7:].strip() for line in frame.splitlines() if line.startswith('event: ')), '')
        payload = json.loads('\n'.join(line[6:] for line in frame.splitlines() if line.startswith('data: ')))
        if event == 'ready':
            ready = True
        if event == 'error':
            code = _media_failure(payload)
            if parts or done or (ready and code in ('generation_timeout', 'upstream_connection_failed')):
                raise TaskError('incomplete_text_result')
            raise TaskError(code)
        if event == 'tool':
            # Scheduled text is not an agent: never execute returned tool calls.
            raise TaskError('text_tools_unsupported')
        if event == 'delta':
            text = payload.get('text', '')
            if not isinstance(text, str):
                raise TaskError('incomplete_text_result')
            size += len(text.encode('utf-8'))
            if size > MAX_BYTES:
                raise TaskError('text_result_too_large')
            parts.append(text)
        if event == 'done':
            done = True
            if callable(on_usage):
                on_usage(payload.get('cost_status', 'unknown'), payload.get('cost_usd'), payload.get('usage'))
    text = ''.join(parts)
    if not done or not text.strip():
        raise TaskError('incomplete_text_result')
    return text


def inventory_report():
    from core.scheduled_tasks import _now
    vendors = data.get_vendors(include_archived=True)
    keys = [key for vendor in vendors for key in vendor.get('keys', [])]
    counts = {
        'suppliers': len(vendors),
        'archived_suppliers': sum(bool(v.get('archived')) for v in vendors),
        'api_keys': len(keys),
        'enabled_api_keys': sum(k.get('enabled') is not False for k in keys),
        'health_monitor_opt_outs': sum(bool(k.get('skip_health_monitoring')) for k in keys),
        'model_entries': sum(len(data.list_model_ids(k)) for k in keys),
    }
    return ('# AI Switch — Local inventory report\n\n' + _now().isoformat() + '\n\n'
            + '\n'.join(f'- {key}: {value}' for key, value in counts.items())
            + '\n\nLocal inventory only. No network health probe. Counts are not evidence of provider availability.\n')


def _day(task):
    from core.scheduled_tasks import _now
    zone = ZoneInfo(task.get('timezone', 'Asia/Shanghai'))
    return zone, _now().astimezone(zone).date() - timedelta(days=1)


def _local_date(value, zone):
    try:
        stamp = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    except ValueError:
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp.astimezone(zone).date()


def _cost_totals(zone, *days):
    rows = data.load_kv_payload('usage', [])
    if isinstance(rows, dict):
        rows = rows['records']
    costs = {day: [] for day in days}
    unknown = dict.fromkeys(days, 0)
    for row in rows:
        if row.get('_sample') or row.get('_synthetic'):
            continue
        day = _local_date(row.get('timestamp'), zone)
        if day not in costs:
            continue
        try:
            raw = row.get('cost')
            value = 0 if isinstance(raw, bool) else float(raw)
        except (ValueError, TypeError, OverflowError):
            value = 0
        if math.isfinite(value) and value > 0:
            costs[day].append(value)
        else:
            unknown[day] += 1
    return {day: (math.fsum(costs[day]), len(costs[day]), unknown[day]) for day in days}


def cost_report(task):
    zone, day = _day(task)
    total, count, unknown = _cost_totals(zone, day)[day]
    return (f'# AI Switch — 费用日报 · {day} ({zone})\n\n- 本地用量记录：{count+unknown}\n'
            f'- 已记录正费用合计 (USD)：{total:.6f}\n- 零或未知费用记录：{unknown}\n'
            '\n仅汇总本地记录（可能含估算），不代表实际账单。\n')


def health_report(task):
    zone, day = _day(task)
    return f'# AI Switch — 健康日报 · {day} ({zone})\n\n' + _health_summary(zone, day)


def _health_summary(zone, day):
    from core import health_history
    runs = [r for r in health_history._read_all() if _local_date(r.get('finished_at'), zone) == day]
    return (f'- 已留存轮次：{len(runs)}\n'
            + ''.join(f'- {key}: {sum(int(r.get(key) or 0) for r in runs)}\n'
                      for key in ('ok', 'fail', 'unknown', 'skipped'))
            + '\n按检查次数统计，同一条目可多次计数。\n')


def model_report(task):
    return '# AI Switch — 模型变化报告\n\n' + _model_summary(task)


def _model_summary(task):
    current = {hashlib.sha256(json.dumps([str(v['id']), str(k['id']), m]).encode()).hexdigest()
               for v in data.get_vendors(include_archived=True) for k in v.get('keys', [])
               for m in data.list_model_ids(k)}
    previous = set(task.get('_baseline', []))
    changes = ('首次建立基线' if '_baseline' not in task else
               f'新增：{len(current - previous)}\n- 移除：{len(previous - current)}')
    task['_baseline'] = sorted(current)
    return f'- 当前库存条目（含归档）：{len(current)}\n- {changes}\n'


def inspection_report(task):
    # Anchor all daily stages to one clock reading, even across midnight.
    zone, day = _day(task)
    previous = day - timedelta(days=1)
    health = _health_summary(zone, day)
    totals = _cost_totals(zone, day, previous)
    lines = [f'# AI Switch — 综合巡检 · {day} ({zone})', '', '## 健康检查记录', '', health,
             '## 费用对比', '']
    for date in (day, previous):
        total, count, unknown = totals[date]
        lines.append(f'- {date}：本地用量 {count + unknown} 条，正费用 {total:.6f} USD，零或未知 {unknown} 条')
    if all(count and not unknown for _, count, unknown in totals.values()):
        lines.append(f'- 较前一天变化：{totals[day][0] - totals[previous][0]:+.6f} USD')
    else:
        lines.append('- 缺少记录或存在零或未知费用，暂不计算差额。')
    lines.extend(['', '仅汇总本地记录（可能含估算），不代表实际账单。', '',
                  '## 模型变化（相对本任务上次成功巡检）', '', _model_summary(task)])
    return '\n'.join(lines)


def gateway_report(task):
    from core import gateway
    zone, day = _day(task)
    traces = gateway.traces()
    rows = [r for r in traces if _local_date(r.get('at'), zone) == day]
    labels = {'success': '成功', 'failed': '失败', 'timeout': '超时', 'cancelled': '取消',
              'interrupted': '中断', 'truncated': '流未完整结束', 'other': '其他'}
    statuses = Counter(r.get('status') if r.get('status') in labels else 'other' for r in rows)
    # Gateway adds usage (even an empty dict) only on attempts entering send().
    sends = [sum('usage' in a for a in r.get('attempts', [])) for r in rows]
    times = sorted(r['elapsed_ms'] for r in rows if type(r.get('elapsed_ms')) is int and r['elapsed_ms'] >= 0)
    p95 = f'{times[math.ceil(len(times) * .95) - 1]} ms' if times else '无样本'
    lines = [f'# AI Switch — 网关路由日报 · {day} ({zone})', '', f'- 留存请求：{len(rows)}']
    lines.extend(f'- {label}：{statuses[key]}' for key, label in labels.items())
    lines.extend([f'- 成员发送尝试：{sum(sends)}', f'- 多次尝试的请求：{sum(n > 1 for n in sends)}',
                  f'- 请求耗时 P95：{p95}（{len(times)} 条）', '',
                  '按请求开始时间统计，基于最近 500 条本地跟踪，可能不覆盖全天。跳过的候选不计发送尝试。'])
    if not rows:
        lines.append('该日无留存样本，不能据此判断当日没有请求。')
    return '\n'.join(lines) + '\n'


def pricing_report(task):
    from core import pricing
    table = pricing.get_pricing_table()
    models = {m.strip().lower() for v in data.get_vendors() for key in v.get('keys', [])
              if key.get('enabled') is not False for m in data.list_model_ids(key) if m.strip()}
    exact = bare = prefix = 0
    for model in models:
        matched = pricing.matching_price_key(model, table)
        if matched == model:
            exact += 1
        elif matched == model.rsplit('/', 1)[-1]:
            bare += 1
        elif matched is not None:
            prefix += 1
    return ('# AI Switch — 定价覆盖巡检\n\n'
            f'- 去重模型：{len(models)}\n- 完整 ID 匹配：{exact}\n- 去前缀后匹配：{bare}\n'
            f'- 仅系列前缀匹配：{prefix}\n- 无匹配：{len(models) - exact - bare - prefix}\n\n'
            '按未归档、未停用 Key 的库存统计。仅核对本地 Token 价格表，系列匹配需复核；'
            '通用回退价不计为匹配，未匹配也不表示免费。图片、音视频等按次或时长计费的模型需另查报价。\n')


REPORTS = {'inventory_report': lambda task: inventory_report(), 'cost_report': cost_report,
           'health_report': health_report, 'model_report': model_report,
           'inspection_report': inspection_report, 'gateway_report': gateway_report,
           'pricing_report': pricing_report}
DATED_REPORTS = ('cost_report', 'health_report', 'inspection_report', 'gateway_report')


def speech_result(prepared):
    from core import chat_av
    from core.scheduled_tasks import TaskError, _media_failure
    prefix = 'data:audio/wav;base64,'
    raw, done = None, False
    for frame in chat_av.stream(prepared):
        event = next((line[7:].strip() for line in frame.splitlines() if line.startswith('event: ')), '')
        payload = json.loads('\n'.join(line[6:] for line in frame.splitlines() if line.startswith('data: ')))
        if event == 'error':
            raise TaskError('invalid_media_response' if raw is not None or done else _media_failure(payload))
        if event == 'media':
            assets = payload.get('assets') or []
            if raw is not None or len(assets) != 1 or assets[0].get('kind') != 'audio':
                raise TaskError('invalid_media_response')
            url = assets[0].get('url', '')
            if not url.startswith(prefix):
                raise TaskError('invalid_media_response')
            raw = base64.b64decode(url[len(prefix):], validate=True)
            chat_av.duration(raw)
        if event == 'done':
            done = True
    if not done or not raw:
        raise TaskError('invalid_media_response')
    return raw


def save_markdown(text, task, run, result):
    return save_output(text.encode('utf-8'), 'md', task, run, result)


def save_output(raw, extension, task, run, result):
    from core.scheduled_tasks import output_directory
    path = output_directory(task['output_dir']) / f'ai-switch-{task["id"]}-{run["id"]}-{result["index"]}-{uuid.uuid4().hex}.{extension}'
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0), 0o600)
    with os.fdopen(fd, 'wb') as output:
        output.write(raw)
        output.flush()
        os.fsync(output.fileno())
    return {'path': str(path), 'bytes': len(raw)}
