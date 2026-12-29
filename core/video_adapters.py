"""Explicit video wire contracts; documented in docs/chat.md."""
from urllib.parse import urlsplit, urlunsplit, quote


def adapter_for(base):
    host = urlsplit(base).hostname
    if host == 'api.free.ai':
        return 'free_ai'
    return 'moark' if host in ('ai.gitee.com', 'api.moark.com') else 'openai'


def moark_url(base, path):
    parsed = urlsplit(base)
    return urlunsplit((parsed.scheme, parsed.netloc, path, '', ''))


def task_url(base, ident, adapter):
    if adapter == 'free_ai':
        return moark_url(base, '/v1/status/' + quote(ident, safe='') + '/')
    if adapter == 'moark':
        return moark_url(base, '/v1/task/' + quote(ident, safe=''))
    return base.rstrip('/') + '/' + quote(ident, safe='')


def normalize(result, adapter, expected=None):
    if adapter == 'free_ai':
        ident = result.get('job_id') or result.get('id') or expected
        if expected and ident != expected:
            raise ValueError('Video task ID mismatch')
        normalized = dict(result)
        if ident:
            normalized['id'] = ident
        if result.get('video_url'):
            normalized['status'] = 'completed'
        elif ident and not result.get('status') and expected is None:
            normalized['status'] = 'queued'
        return normalized
    if adapter != 'moark':
        return result
    ident = result.get('task_id') or result.get('id') or expected
    if not isinstance(ident, str) or not ident or len(ident) > 256 or (expected and ident != expected):
        raise ValueError('Video task ID mismatch')
    status = result.get('status', 'waiting' if expected is None else '')
    mapping = {'waiting':'queued', 'in_progress':'in_progress', 'success':'completed',
               'failure':'failed', 'failed':'failed', 'cancelled':'cancelled'}
    if status not in mapping:
        raise ValueError('Video task status invalid')
    normalized = {'id':ident, 'status':mapping[status]}
    if status == 'success':
        output = result.get('output')
        url = output.get('file_url') if isinstance(output, dict) else None
        if not isinstance(url, str) or urlsplit(url).scheme not in ('https','http'):
            raise ValueError('Video task missing output URL')
        normalized['video_url'] = url
    return normalized
