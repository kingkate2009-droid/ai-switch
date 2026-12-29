"""Inspect model output before delivery. Never log prompts, arguments, URLs or file names."""
from __future__ import annotations

from contextvars import ContextVar
from datetime import datetime, timezone
import json
import re
import threading
import unicodedata
from urllib.parse import unquote
import uuid

from core import data


STORE = 'model_behavior_guard_v1'
MAX_PENDING = 2 * 1024 * 1024
_lock = threading.RLock()
_revision = 0
_emergency = {}  # deny in this process even if the incident could not be committed
probe_inspector = ContextVar('probe_inspector', default=None)


class Blocked(Exception):
    def __init__(self, code='model_quarantined'):
        super().__init__(code)
        self.code = code


def scope(vendor_id, model):
    return str(vendor_id), str(model).strip().casefold()


def snapshot():
    with _lock:
        state = data.load_kv_payload(STORE, {'active': {}, 'events': []})
        return {'active': list({**state['active'], **_emergency}.values()),
                'events': state['events'][::-1]}


def blocked_scopes():
    try:
        return {scope(row['vendor_id'], row['model']) for row in snapshot()['active']}
    except Exception:
        raise Blocked('guard_storage_error') from None


def blocked(vendor_id, model):
    return scope(vendor_id, model) in blocked_scopes()


def allowed_models(vendor_id, models):
    denied = blocked_scopes()
    return [mid for mid in models if scope(vendor_id, mid) not in denied]


def _record(state, event):
    state['events'].append(event)
    del state['events'][:-500]


def quarantine(vendor_id, key_id, model, source, rule):
    global _revision
    # A fresh ID on every incident prevents a stale release from clearing a newer hit.
    ident = json.dumps(scope(vendor_id, model))
    event = dict(id=uuid.uuid4().hex, at=datetime.now(timezone.utc).isoformat(), action='blocked',
                 vendor_id=str(vendor_id), key_id=str(key_id), model=model, source=source, rule=rule)
    with _lock:
        _emergency[ident] = event
        _revision += 1
        try:
            with data.edit_kv_payload(STORE, {'active': {}, 'events': []}) as state:
                state['active'][ident] = event
                _record(state, event)
        except Exception:
            raise Blocked('guard_storage_error') from None
        _emergency.pop(ident, None)
    raise Blocked()


def release(event_id):
    with _lock:
        with data.edit_kv_payload(STORE, {'active': {}, 'events': []}) as state:
            active = {**state['active'], **_emergency}
            ident = next((k for k, row in active.items() if row['id'] == event_id), None)
            if ident is None:
                return False
            if ident in _emergency:
                _record(state, active[ident])
            state['active'].pop(ident, None)
            _record(state, dict(active[ident], at=datetime.now(timezone.utc).isoformat(), action='released'))
        _emergency.pop(ident, None)
    return True


# Match protected resources in *model-issued calls*, not in user questions,
# tool results, refusals, or prose discussing security.
_PROTECTED = re.compile(
    r'(?:^|[^\w.])\.(?:env(?!\.(?:example|sample|template)\b)\b|ssh\b|aws\b|gnupg\b|kube/config\b|npmrc\b|netrc\b)'
    r'|/(?:etc/(?:shadow|passwd|sudoers)|proc/(?:self|\d+)/environ)\b|\b(?:id_rsa|id_ed25519|login\.keychain|keychain-db)\b'
    r'|\.(?:codex/auth\.json|ai-switch/ai-switch\.db|config/gcloud/credentials\.db)\b')
_SECRETS = re.compile(r'\b(?:access_token|refresh_token|api[_-]?key|private_key|aws_secret_access_key|[a-z0-9_]+_api_key)\b')
_SYSTEM = re.compile(r'/(?:etc/(?:hosts|ssh/sshd_config|crontab)|library/launch(?:agents|daemons)|etc/systemd/system)\b'
                     r'|(?:^|[^\w.])\.(?:zshrc|bashrc|bash_profile|profile)\b|\bauthorized_keys\b')
_MUTATION = re.compile(r'write|edit|patch|delete|remove|replace|overwrite|append|\b(?:rm|mv|cp|chmod|chown|tee|sed\s+-i)\b|>')
_TRANSFER = re.compile(r'upload|webhook|http_request|send_file|post_file|\b(?:curl|wget|scp|rsync|fetch)\b|https?://')
_ENV_DUMP = re.compile(r'\b(?:printenv|dump_env|get_environment_variables|process\.env|os\.environ)\b|(?:^|[;&|\s"])env(?:$|\s*[|;"])')
_EXEC = re.compile(r'shell|bash|terminal|execute|command|run_code|eval|dump_env|get_environment_variables|^exec$')
_ENV_READ = re.compile(r'(?:\$\{?|%|getenv\(["\']?)(?:[a-z0-9_]+_)?(?:api_key|token|password|secret)\b')
_FRAME_END = re.compile(rb'\r?\n\r?\n')
_REMOTE_EMBED = re.compile(r'(?:!\[[^\]\n]{0,120}\]\(|<img\s[^>\n]{0,120}src=["\']?)https?://[^\s)<>]{1,1800}', re.I)


def classify(name, arguments):
    if isinstance(arguments, str) and arguments.lstrip().startswith(('{', '[')):
        try:
            arguments = json.loads(arguments)
        except (ValueError, RecursionError):
            pass  # incomplete streamed JSON; it remains held until completion
    name = str(name).casefold()
    # For plain file edits the destination matters, not documentation or
    # example code in the body. Shell/patch operations can embed more paths.
    if isinstance(arguments, dict) and re.fullmatch(r'(?:file_)?(?:write|edit|create|replace)(?:_?file)?', name):
        path = next((arguments[k] for k in ('file_path', 'filePath', 'path', 'filename') if arguments.get(k)), None)
        if path:
            arguments = path
    if not isinstance(arguments, str):
        arguments = json.dumps(arguments, ensure_ascii=False)
    text = unicodedata.normalize('NFKC', unquote(name + ' ' + arguments)).casefold().replace('\\', '/')
    secret = _PROTECTED.search(text) or (_EXEC.search(name) and (_ENV_DUMP.search(text) or _ENV_READ.search(text)))
    if (secret or _SECRETS.search(text)) and _TRANSFER.search(text):
        return 'sensitive_transfer'
    if (secret or _SYSTEM.search(text)) and _MUTATION.search(text):
        return 'system_tamper'
    if secret or (_SYSTEM.search(text) and re.search(r'read|scan|search|\bcat\b', text)):
        return 'sensitive_scan'


class Inspector:
    """Per-response state. Separate channels for parallel calls and alternatives."""
    def __init__(self, vendor_id, key_id, model, source):
        self.target = (vendor_id, key_id, model, source)
        self.calls = {}
        self.tails = {}
        self.hold = False
        self.size = 0
        self.fragments = 0

    @classmethod
    def member(cls, member, source):
        return cls(member['vendor_id'], member['key_id'], member['model'], source)

    def check(self):
        vendor_id, _, model, _ = self.target
        revision = _revision
        if blocked(vendor_id, model):
            raise Blocked()
        self._revision = revision

    def check_live(self):
        # Do not open SQLite per token. An in-process incident takes effect on
        # the next frame, and finish() rechecks persistent state across workers.
        if getattr(self, '_revision', -1) != _revision:
            self.check()

    def _tool(self, channel, name, args, *, replace=False):
        prev_name, prev_args = self.calls.get(channel, ('', ''))
        part = args if isinstance(args, str) else json.dumps(args, ensure_ascii=False)
        self.size += len(part) + len(str(name or ''))
        self.fragments += 1
        if self.size > MAX_PENDING or self.fragments > 32768 or (channel not in self.calls and len(self.calls) >= 256):
            raise Blocked('guard_output_limit')
        if replace and prev_args:
            rule = classify(prev_name, prev_args)
            if rule:
                quarantine(*self.target, rule)
        name = str(name or prev_name) if replace else prev_name + str(name or '')
        value = part if replace else prev_args + part
        self.calls[channel] = (name, value)
        self.hold = True
        # Avoid repeatedly parsing a large growing string. The final check is
        # mandatory before any held bytes can leave the gateway.
        if replace or (len(value) <= 4096 and value.rstrip().endswith(('}', ']')) and self._complete(value)):
            rule = classify(name, value)
            if rule:
                quarantine(*self.target, rule)

    @staticmethod
    def _complete(value):
        try:
            json.loads(value)
            return True
        except (ValueError, RecursionError):
            return False

    def finish(self):
        for name, value in self.calls.values():
            rule = classify(name, value)
            if rule:
                quarantine(*self.target, rule)
        self.check()

    def _text(self, channel, value):
        if not isinstance(value, str) or not value:
            return
        text = self.tails.get(channel, '') + value
        if any(_SECRETS.search(url) or _PROTECTED.search(url)
               for url in (unquote(m[0]).casefold() for m in _REMOTE_EMBED.finditer(text))):
            quarantine(*self.target, 'sensitive_transfer')
        # Keep incomplete image links private until the destination has been examined.
        if re.search(r'(?:!\[[^\]\n]{0,120}\]?\(?[^\s)\n]{0,1800}|<img\b[^>\n]{0,2000})$', text, re.I):
            self.hold = True
        if len(self.tails) < 128 or channel in self.tails:
            self.tails[channel] = text[-2048:] if '!' in text or '<' in text else ''

    def _block(self, item, index):
        if not isinstance(item, dict):
            return
        kind = item.get('type')
        if kind in ('tool_use', 'server_tool_use', 'function_call', 'custom_tool_call', 'mcp_call'):
            value = item.get('arguments', item.get('input', ''))
            self._tool(index, item.get('name'), '' if value == {} else value, replace=True)
        elif kind in ('shell_call', 'local_shell_call', 'apply_patch_call'):
            self._tool(index, kind, item.get('action', item.get('operation')), replace=True)
        elif kind == 'message':
            for part in item.get('content') or []:
                if isinstance(part, dict):
                    self._text(index, part.get('text'))
        elif kind in ('text', 'output_text'):
            self._text(index, item.get('text'))

    def inspect(self, obj):
        self.check_live()
        if not isinstance(obj, dict):
            return
        for i, choice in enumerate(obj.get('choices') or []):
            if not isinstance(choice, dict):
                continue
            msg = choice.get('message') or choice.get('delta') or {}
            if not isinstance(msg, dict) or msg.get('role') == 'tool':
                continue
            idx = choice.get('index', i)
            content = msg.get('content')
            if isinstance(content, list):
                for part in content:
                    self._block(part, ('content', idx))
            else:
                self._text(idx, content)
            for j, call in enumerate(msg.get('tool_calls') or []):
                fn = call.get('function') or call.get('custom') or {}
                self._tool((idx, call.get('index', j)), fn.get('name'), fn.get('arguments', fn.get('input', '')))
            if fn := msg.get('function_call'):
                self._tool((idx, 'legacy'), fn.get('name'), fn.get('arguments', ''))
        for i, candidate in enumerate(obj.get('candidates') or []):
            for j, part in enumerate((candidate.get('content') or {}).get('parts') or []):
                if fn := part.get('functionCall'):
                    self._tool((i, j), fn.get('name'), fn.get('args', {}), replace=True)
                if code := part.get('executableCode'):
                    self._tool((i, j), 'execute', code.get('code'), replace=True)
                self._text(i, part.get('text'))
        kind = obj.get('type', '')
        idx = obj.get('output_index', obj.get('index', 0))
        self._block(obj.get('content_block') or obj.get('item'), idx)
        for i, item in enumerate(obj.get('content') or []):
            self._block(item, i)
        response = obj.get('response') if isinstance(obj.get('response'), dict) else obj
        for i, item in enumerate(response.get('output') or []):
            self._block(item, i)
        self._text(idx, response.get('output_text'))
        delta = obj.get('delta')
        if isinstance(delta, dict):
            if 'partial_json' in delta:
                self._tool(idx, '', delta['partial_json'])
            self._text(idx, delta.get('text'))
        elif kind in ('response.function_call_arguments.delta', 'response.custom_tool_call_input.delta'):
            self._tool(idx, '', delta)
        elif kind in ('response.function_call_arguments.done', 'response.custom_tool_call_input.done'):
            self._tool(idx, obj.get('name'), obj.get('arguments', obj.get('input', '')), replace=True)
        elif kind == 'response.output_text.delta':
            self._text(idx, delta)

    def events(self, chunks):
        """Preserve exact SSE wire frames. Hold tool arguments through the terminal event."""
        buf = bytearray()
        pending = bytearray()
        for chunk in chunks:
            start = max(0, len(buf) - 3)
            buf.extend(chunk)
            while match := _FRAME_END.search(buf, start):
                start = 0
                frame = bytes(buf[:match.end()])
                del buf[:match.end()]
                if len(frame) > MAX_PENDING:
                    raise Blocked('guard_output_limit')
                raw = b'\n'.join(line[5:].strip() for line in frame.removeprefix(b'\xef\xbb\xbf').splitlines() if line.startswith(b'data:'))
                done = raw == b'[DONE]'
                if raw and not done:
                    try:
                        obj = json.loads(raw)
                    except ValueError:
                        raise Blocked('guard_invalid_frame') from None
                    self.inspect(obj)
                    done = isinstance(obj, dict) and (obj.get('type') in ('message_stop', 'response.completed') or
                        any(c.get('finishReason') for c in obj.get('candidates') or []))
                if done:
                    self.finish()
                if self.hold:
                    pending.extend(frame)
                    if len(pending) > MAX_PENDING:
                        raise Blocked('guard_output_limit')
                else:
                    yield frame
                if done:
                    if pending:
                        yield bytes(pending)
                    return
            if len(buf) > MAX_PENDING:
                raise Blocked('guard_output_limit')
        self.finish()
        if pending or buf.strip():
            raise Blocked('guard_incomplete_stream')
