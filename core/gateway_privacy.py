"""Request-local reversible masking for text-only Chat Completions groups."""
import json
import re
import secrets


_PII = re.compile(
    r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]{1,64}@(?:[A-Za-z0-9-]{1,63}\.){1,8}[A-Za-z]{2,63}(?![A-Za-z0-9-])"
    r"|(?<![0-9])(?:\+86[ -]?)?1[3-9][0-9][ -]?[0-9]{4}[ -]?[0-9]{4}(?![0-9])")
_START = '⟦'
_END = '⟧'


class Mask:
    def __init__(self):
        self.nonce = secrets.token_hex(8)
        self.values = {}
        self.pending = {}

    def _replace(self, match):
        if len(self.values) >= 4096:
            raise ValueError
        token = f'{_START}AIS{self.nonce}:{len(self.values)}{_END}'
        self.values[token] = match.group()
        return token

    def request(self, body):
        messages = body.get('messages')
        if not isinstance(messages, list) or not messages:
            raise ValueError
        # Do not forward encoded attachments or split text parts unexamined.
        for message in messages:
            if not isinstance(message, dict) or not isinstance(message.get('content'), (str, type(None))):
                raise ValueError
        if any(k in body for k in ('audio', 'modalities', 'input', 'files', 'prediction')):
            raise ValueError

        def visit(value, depth=0):
            if depth > 48:
                raise ValueError
            if isinstance(value, str):
                if _START in value or _END in value:
                    raise ValueError
                return _PII.sub(self._replace, value)
            if isinstance(value, dict):
                if any(_PII.search(k) for k in value):
                    raise ValueError
                return {k: visit(v, depth+1) for k, v in value.items()}
            if isinstance(value, list):
                return [visit(v, depth+1) for v in value]
            return value
        return visit(body)

    def _field(self, obj, name, channel):
        if obj.get(name) is None:
            return
        if not isinstance(obj[name], str):
            raise ValueError
        key = (*channel, name)
        text = self.pending.pop(key, '') + obj[name]
        pieces = []
        pos = 0
        while True:
            start = text.find(_START, pos)
            if start < 0:
                pieces.append(text[pos:])
                break
            pieces.append(text[pos:start])
            end = text.find(_END, start+1)
            if end < 0:
                if len(text)-start > 32 or len(self.pending) >= 256:
                    raise ValueError
                self.pending[key] = text[start:]
                break
            pieces.append(self.values[text[start:end+1]])
            pos = end+1
        obj[name] = ''.join(pieces)

    def restore(self, obj, *, stream=False):
        if not isinstance(obj, dict) or obj.get('error') or not isinstance(obj.get('choices'), list):
            raise ValueError
        for choice in obj['choices']:
            idx = choice.get('index', 0)
            message = choice.get('delta' if stream else 'message', {})
            for name in ('content', 'reasoning_content', 'refusal'):
                self._field(message, name, (idx,))
            for i, tool in enumerate(message.get('tool_calls') or []):
                self._field(tool.get('function', {}), 'arguments', (idx, tool.get('index', i)))
            if message.get('function_call'):
                self._field(message['function_call'], 'arguments', (idx, 'legacy'))
            if choice.get('finish_reason') and any(key[0] == idx for key in self.pending):
                raise ValueError
        if self.pending and not stream:
            raise ValueError
        encoded = json.dumps(obj, ensure_ascii=False, allow_nan=False, separators=(',', ':'))
        if _START in encoded or _END in encoded:
            raise ValueError
        return encoded.encode()

    def events(self, chunks):
        """Only parse complete SSE data lines; defer partial markers per delta channel."""
        buf = b''
        for chunk in chunks:
            lines = (buf + chunk).split(b'\n')
            buf = lines.pop()
            if len(buf) > 2 * 1024 * 1024:
                raise ValueError
            for line in lines:
                line = line.strip()
                if not line or line.startswith(b':'):
                    continue
                if not line.startswith(b'data:'):
                    raise ValueError
                data = line[5:].strip()
                if data == b'[DONE]':
                    if self.pending:
                        raise ValueError
                    yield b'data: [DONE]\n\n'
                    return
                yield b'data: ' + self.restore(json.loads(data), stream=True) + b'\n\n'
        raise ValueError
