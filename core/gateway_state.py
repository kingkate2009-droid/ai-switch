"""Bounded durable scheduling state in the local gateway database."""
import json
import time

from core.data import edit_kv_payload, load_kv_payload


def _key(scope):
    return json.dumps(scope, separators=(',', ':'))


def _make_room(rows, key, now):
    if key not in rows and len(rows) >= 4096:
        for k in [k for k, (_, expires) in rows.items() if expires <= now]:
            del rows[k]
        if len(rows) >= 4096:
            del rows[min(rows, key=lambda k: rows[k][1])]


def next_turn(scope, modulo=None):
    key = _key(scope)
    with edit_kv_payload('gateway_turns', {}) as rows:
        now = time.time()
        _make_room(rows, key, now)
        cursor, expires = rows.get(key, (0, 0))
        turn = cursor if expires > now else 0
        rows[key] = [(turn + 1) % modulo if modulo else turn + 1, now + 7 * 86400]
        return turn % modulo if modulo else turn


def binding(scope):
    member, expires = load_kv_payload('gateway_bindings', {}).get(_key(scope), (None, 0))
    return member if expires > time.time() else None


def remember(scope, member):
    key = _key(scope)
    with edit_kv_payload('gateway_bindings', {}) as rows:
        now = time.time()
        _make_room(rows, key, now)
        rows[key] = [member, now + 1800]
