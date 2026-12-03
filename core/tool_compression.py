"""Opt-in, reversible representations for plain-text tool results only."""
from itertools import groupby
import json
import re

MARK = '[AI Switch '
PATH = re.compile(r'(?:[A-Za-z0-9_.-]+/)+[A-Za-z0-9_.-]+')
MAX_FIELD = 256_000
MAX_REQUEST = 1_000_000


def compact_text(text):
    if not 64 <= len(text) <= MAX_FIELD or MARK in text or '\r' in text or '\x00' in text:
        return text
    if text.lstrip().startswith(('{', '[')):
        # Structured tool replies may rely on being parsable downstream.
        return text
    lines = text.split('\n')
    tail = lines[-1] == ''
    entries = lines[:-1] if tail else lines
    if entries and all(PATH.fullmatch(s) for s in entries):
        output = []
        for parent, group in groupby(entries, lambda s: s.rsplit('/', 1)[0] + '/'):
            paths = list(group)
            packed = MARK + 'directory] ' + json.dumps([parent, [p[len(parent):] for p in paths]], separators=(',', ':'))
            output.extend([packed] if len(packed) < sum(map(len, paths)) + len(paths) - 1 else paths)
    else:
        output = []
        for line, group in groupby(entries):
            count = sum(1 for _ in group)
            packed = f'{MARK}repeat x{count}] {line}'
            if count > 1 and len(packed) < (len(line) + 1) * count - 1:
                output.append(packed)
            else:
                output.extend([line] * count)
    return '\n'.join(output) + ('\n' if tail else '')


def compact_request(body, protocol):
    """Copy only supported result fields. Never traverse arbitrary text/JSON or mutate the caller."""
    stats = dict(before_chars=0, after_chars=0, fields=0, changed=0, skipped=0)
    budget = MAX_REQUEST

    def transform(obj, field):
        nonlocal budget
        text = obj.get(field)
        if not isinstance(text, str):
            return obj
        stats['fields'] += 1
        stats['before_chars'] += len(text)
        if len(text) <= min(budget, MAX_FIELD):
            result = compact_text(text)
            budget -= len(text)
        else:
            stats['skipped'] += 1
            result = text
        stats['after_chars'] += len(result)
        if result == text:
            return obj
        stats['changed'] += 1
        return {**obj, field: result}

    field = 'input' if protocol == 'openai_responses' else 'messages'
    items = body.get(field)
    if protocol not in ('openai_chat', 'openai_responses', 'anthropic_messages') or not isinstance(items, list):
        return body, stats
    out = []
    for item in items:
        if isinstance(item, dict):
            if protocol == 'openai_chat' and item.get('role') == 'tool':
                item = transform(item, 'content')
            elif protocol == 'openai_responses' and item.get('type') == 'function_call_output':
                item = transform(item, 'output')
            elif protocol == 'anthropic_messages' and item.get('role') == 'user' and isinstance(item.get('content'), list):
                item = dict(item, content=[transform(p, 'content') if isinstance(p, dict) and p.get('type') == 'tool_result'
                                           and not p.get('is_error') else p for p in item['content']])
        out.append(item)
    return ({**body, field: out} if stats['changed'] else body), stats
