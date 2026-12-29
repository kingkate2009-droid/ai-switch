"""Images and asynchronous OpenAI-compatible video generation for chat."""
import json
import copy
import secrets
import time
from urllib.parse import quote, urlparse

import requests
from itsdangerous import URLSafeTimedSerializer, BadSignature

from core.data import get_vendor
from core.providers import _openai_versioned_path, wire_path
from core import chat_video_refs
from core import video_adapters

_signer = URLSafeTimedSerializer(secrets.token_hex(32), salt='chat-video')


def prepare_media(body, vendor, key, base, headers, model, endpoint, prompt):
    headers['Authorization'] = 'Bearer ' + key['api_key']
    headers['Accept'] = 'application/json'
    payload = {'model': model, 'prompt': prompt}
    size = body.get('size') or ''
    if endpoint == 'openai_videos' and video_adapters.adapter_for(base) == 'free_ai':
        if size or body.get('seconds'):
            raise ValueError('Free.ai video currently requires default size and duration')
        return (_openai_versioned_path(base, 'video/generate') + '/', dict(headers), payload, endpoint,
                {'vendor_id': str(vendor['id']), 'key_id': str(key['id']), 'adapter': 'free_ai'})
    if endpoint == 'openai_videos' and video_adapters.adapter_for(base) == 'moark':
        if size or body.get('seconds'):
            raise ValueError('Gitee AI / Moark video currently requires default size and duration')
        return (video_adapters.moark_url(base, '/v1/async/videos/generations'), dict(headers), payload, endpoint,
                {'vendor_id':str(vendor['id']), 'key_id':str(key['id']), 'adapter':'moark'})
    if endpoint == 'openai_images':
        if size not in ('', 'auto', '1024x1024', '1536x1024', '1024x1536', '1792x1024', '1024x1792'):
            raise ValueError('Invalid image size')
        # Free.ai documents a native image contract, not /images/generations.
        # Bind to its exact host; never try alternate billable creation URLs.
        if urlparse(base).hostname == 'api.free.ai':
            if size not in ('', 'auto'):
                payload['aspect_ratio'] = {'1024x1024': '1:1', '1536x1024': '3:2',
                    '1024x1536': '2:3', '1792x1024': '16:9', '1024x1792': '9:16'}[size]
            return (_openai_versioned_path(base, 'image/generate') + '/', dict(headers), payload, endpoint,
                    {'vendor_id': str(vendor['id']), 'key_id': str(key['id'])})
        payload['n'] = 1
        path = wire_path(base, 'images/generations')
    else:
        if size not in ('', '720x1280', '1280x720', '1024x1792', '1792x1024'):
            raise ValueError('Invalid video size')
        seconds = str(body.get('seconds') or '')
        if seconds not in ('', '4', '8', '12'):
            raise ValueError('Invalid video duration')
        if seconds:
            payload['seconds'] = seconds
        path = 'videos'
        # Use the path that passed the recorded probe; never retry creation
        # across alternate paths after a potentially billable request.
        message = str((((key.get('endpoint_capabilities') or {}).get(model) or {}).get('checks', {}).get(endpoint) or {}).get('message') or '')
        for candidate in ('videos/generations', 'video/generations'):
            if 'videos:' + candidate + ':' in message:
                path = candidate
                break
    if size:
        payload['size'] = size
    url = _openai_versioned_path(base, path)
    if path.endswith('/'):
        url += '/'
    return (url, dict(headers), payload, endpoint,
            {'vendor_id': str(vendor['id']), 'key_id': str(key['id'])})


def read_json(response):
    if response.status_code not in (200, 201, 202):
        raise ValueError('Upstream HTTP ' + str(response.status_code))
    chunks, count = [], 0
    for chunk in response.iter_content(65536):
        count += len(chunk)
        if count > 32 * 1024 * 1024:
            raise ValueError('Media response too large')
        chunks.append(chunk)
    data = json.loads(b''.join(chunks))
    if not isinstance(data, dict) or data.get('error'):
        raise ValueError('Upstream media generation failed')
    return data


def media_items(data, kind):
    items = data.get('data')
    if not isinstance(items, list):
        items = [data]
    result = []
    for item in items[:4]:
        if not isinstance(item, dict):
            continue
        url = item.get('url') or item.get('video_url' if kind == 'video' else 'image_url')
        encoded = item.get('b64_json')
        if kind == 'image' and isinstance(encoded, str):
            import base64
            raw = base64.b64decode(encoded, validate=True)
            mime = 'image/jpeg' if raw.startswith(b'\xff\xd8') else 'image/webp' if raw.startswith(b'RIFF') else 'image/png'
            url = 'data:' + mime + ';base64,' + encoded
        if isinstance(url, str) and (url.startswith('data:image/') or urlparse(url).scheme in ('https', 'http')):
            result.append({'kind': kind, 'url': url})
    return result


def stream_media(prepared):
    from core.chat import sse
    url, headers, payload, endpoint, identity = prepared
    started = time.monotonic()
    kind = 'image' if endpoint == 'openai_images' else 'video'
    adapter = identity.get('adapter', 'openai')
    # Capture the original connection binding before starting a paid creation.
    original_vendor = copy.deepcopy(get_vendor(identity['vendor_id'])) if kind == 'video' else None
    original_key = next((k for k in (original_vendor or {}).get('keys', [])
                         if str(k['id']) == identity['key_id']), None)
    yield sse('ready', endpoint=endpoint)
    received_response = False
    try:
        with requests.Session() as session:
            session.verify = False
            # The official Videos API accepts multipart form fields.
            args = {'json': payload}
            if kind == 'video' and urlparse(url).hostname == 'api.openai.com':
                headers = {k: v for k, v in headers.items() if k.lower() != 'content-type'}
                args = {'files': {k: (None, str(v)) for k, v in payload.items()}}
            with session.post(url, headers=headers, stream=True, timeout=(10, 180), allow_redirects=False, **args) as response:
                received_response = True
                data = read_json(response)
            if kind == 'video':
                data = video_adapters.normalize(data, adapter)
            assets = media_items(data, kind)
            if kind == 'video' and (not assets or adapter == 'moark'):
                job_id = data.get('id')
                if not isinstance(job_id, str) or not job_id or len(job_id) > 256:
                    raise ValueError('Video response missing task ID')
                task_url = video_adapters.task_url(url, job_id, adapter)
                if not original_key:
                    raise ValueError('Video original key unavailable')
                native = adapter in ('moark', 'free_ai')
                token = chat_video_refs.save(identity, task_url if native else task_url + '/content',
                                             original_vendor, original_key, task_id=job_id, model=payload.get('model'),
                                             adapter=adapter, task_url=task_url if native else None)
                yield sse('progress', status=str(data.get('status') or 'queued')[:40], job_id=job_id, task_ref=token)
                while True:
                    status = data.get('status') or 'queued'
                    if status in ('failed', 'cancelled', 'canceled', 'error'):
                        raise ValueError('Video task ' + status)
                    if status in ('completed', 'succeeded', 'success'):
                        assets = media_items(data, kind)
                        if not assets:
                            if native:
                                raise ValueError('Video task missing output URL')
                            assets = [{'kind': 'video', 'url': '/api/chat/media/content/' + token}]
                        break
                    if status not in ('queued', 'pending', 'in_progress', 'processing', 'running'):
                        raise ValueError('Video task status unknown; query the original task before creating another video')
                    if time.monotonic() - started > 1200:
                        raise ValueError('Video task timed out')
                    progress = data.get('progress')
                    yield sse('progress', status=str(status)[:40], progress=progress if isinstance(progress, (float, int)) else None, job_id=job_id)
                    time.sleep(5 if adapter == 'moark' else 2)
                    with session.get(task_url, headers=headers, stream=True, timeout=(10, 60), allow_redirects=False) as response:
                        data = read_json(response)
                    data = video_adapters.normalize(data, adapter, job_id)
                    if data.get('id') != job_id:
                        raise ValueError('Video task ID mismatch')
                    assets = media_items(data, kind)
                    if assets:
                        break
            if not assets:
                raise ValueError('Upstream returned no media')
            yield sse('media', assets=assets)
            yield sse('done', duration_ms=int((time.monotonic() - started) * 1000))
    except requests.RequestException as exc:
        # A broken response body may already represent a paid image.
        if kind == 'image' and (received_response or not isinstance(exc, (requests.Timeout, requests.ConnectionError))):
            yield sse('error', message='Invalid media response')
        else:
            yield sse('error', message='Media generation timed out' if isinstance(exc, requests.Timeout)
                      else 'Media upstream connection failed')
    except (ValueError, TypeError, KeyError, AttributeError) as exc:
        # Only our controlled messages, never upstream content/credentials.
        message = str(exc)
        allowed = ('Upstream HTTP ', 'Media response too large', 'Upstream media generation failed', 'Video response missing task ID', 'Video task ', 'Upstream returned no media')
        yield sse('error', message=message if message.startswith(allowed) else 'Invalid media response')


def video_task_status(token, *, cancel=False):
    """One status read of an existing task; never create or automatically retry."""
    from core.data import vendor_headers
    info = chat_video_refs.lookup(token)
    if not info or not info.get('task_url'):
        return {'error': 'Video task reference expired or unavailable'}, 410
    vendor = get_vendor(info['vendor_id'])
    key = next((k for k in (vendor or {}).get('keys', []) if str(k['id']) == info['key_id']), None)
    if not key or vendor.get('archived') or key.get('enabled') is False or key.get('archived'):
        return {'error': 'Key unavailable'}, 404
    if info['binding'] != chat_video_refs.binding(vendor, key):
        return {'error': 'Original video connection changed'}, 409
    headers = requests.structures.CaseInsensitiveDict(vendor_headers(vendor))
    for name in ('Authorization', 'x-api-key', 'x-goog-api-key', 'Content-Type'):
        headers.pop(name, None)
    headers['Authorization'] = 'Bearer ' + key['api_key']
    try:
        adapter = info.get('adapter', 'openai')
        if cancel:
            if adapter != 'moark':
                return {'error':'Video task cancellation unsupported'}, 409
            cancel_url = video_adapters.moark_url(info['task_url'], '/api/v1/task/' + quote(info['task_id'], safe='') + '/cancel')
            with requests.post(cancel_url, headers=headers, timeout=(10, 60), stream=True,
                               verify=False, allow_redirects=False) as response:
                if response.status_code not in (200, 201, 202, 204):
                    return {'error':'Video task cancellation unconfirmed'}, 502
            # The documented cancel response has no authoritative state schema.
            # A successful HTTP status is not proof that processing has stopped.
            return {'cancel_requested':True, 'task_ref':token}
        with requests.get(info['task_url'], headers=headers, stream=True, timeout=(10, 60),
                          verify=False, allow_redirects=False) as response:
            result = read_json(response)
        result = video_adapters.normalize(result, adapter, info['task_id'])
        status = result.get('status')
        if result.get('id') != info['task_id'] or status not in (
                'queued', 'in_progress', 'processing', 'completed', 'succeeded', 'success',
                'failed', 'cancelled', 'canceled', 'error'):
            raise ValueError('Invalid video task response')
        assets = []
        if status in ('completed', 'succeeded', 'success'):
            assets = media_items(result, 'video')
            if not assets:
                if adapter in ('moark', 'free_ai'):
                    raise ValueError('Video task missing output URL')
                assets = [{'kind': 'video', 'url': '/api/chat/media/content/' + token}]
        return {'status': status, 'job_id': info['task_id'], 'task_ref': token, 'assets': assets,
                'cancel_supported':adapter == 'moark' and status in ('queued','in_progress')}
    except (requests.RequestException, ValueError, TypeError, KeyError):
        return {'error': 'Video task status unavailable'}, 502


def video_content(token):
    """Fetch a durable reference (or a legacy signature) using its bound Key."""
    from flask import Response, request, stream_with_context
    from core.data import vendor_headers
    if token.startswith('v1-'):
        info = chat_video_refs.lookup(token)
        if not info:
            return {'error': 'Video content reference expired or unavailable'}, 410
    else:
        try:
            info = _signer.loads(token, max_age=86400)
        except BadSignature:
            return {'error': 'Legacy video link expired or unavailable'}, 410
    vendor = get_vendor(info['vendor_id'])
    key = next((k for k in (vendor or {}).get('keys', []) if str(k['id']) == info['key_id']), None)
    if not key or vendor.get('archived') or key.get('enabled') is False or key.get('archived'):
        return {'error': 'Key unavailable'}, 404
    if info.get('binding') and info['binding'] != chat_video_refs.binding(vendor, key):
        return {'error': 'Original video connection changed'}, 409
    if info.get('adapter') in ('moark', 'free_ai'):
        return {'error':'Query video task status for its current output link'}, 409
    headers = requests.structures.CaseInsensitiveDict(vendor_headers(vendor))
    for name in ('Authorization', 'x-api-key', 'x-goog-api-key', 'Content-Type'):
        headers.pop(name, None)
    headers['Authorization'] = 'Bearer ' + key['api_key']
    if request.headers.get('Range'):
        headers['Range'] = request.headers['Range']
    try:
        upstream = requests.get(info['url'], headers=headers, stream=True, timeout=(10, 60), verify=False,
                                allow_redirects=False)
    except requests.RequestException:
        return {'error': 'Video download failed'}, 502
    if upstream.status_code not in (200, 206):
        upstream.close()
        return {'error': 'Video download unavailable'}, 502
    def chunks():
        try:
            yield from upstream.iter_content(65536)
        finally:
            upstream.close()
    response = Response(stream_with_context(chunks()), status=upstream.status_code, mimetype='video/mp4')
    response.call_on_close(upstream.close)
    for name in ('Content-Length', 'Content-Range', 'Accept-Ranges'):
        if name in upstream.headers:
            response.headers[name] = upstream.headers[name]
    response.headers['Cache-Control'] = 'private, no-store'
    return response
