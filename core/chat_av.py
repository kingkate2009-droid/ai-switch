"""Single-turn inline media and speech for explicitly selected direct targets."""
import base64
import io
import json
import subprocess
import time
import wave
from urllib.parse import quote

import requests

from core.gateway_transport import GatewayCancelled, GuardedAdapter, RequestGuard
from core.endpoints import audio_model_task
from core.providers import _openai_versioned_path, wire_path

MODES = ('listen', 'watch', 'transcribe', 'speak')
LIMIT = 4 * 1024 * 1024
SECONDS = 60


def protocols(record, mode):
    source, target, endpoints = {
        'listen': ('audio', 'text', ('openai_chat', 'gemini_generate')),
        'watch': ('video', 'text', ('gemini_generate',)),
        'transcribe': ('audio', 'text', ('openai_audio',)),
        'speak': ('text', 'audio', ('openai_audio',)),
    }[mode]
    task = audio_model_task(record.get('model'))
    if mode != 'watch' and task == 'realtime':
        return ()  # Session transports are not the bounded file APIs below.
    direction = [record[side][kind] for side, kind in [('inputs', source), ('outputs', target)]]
    if not all(cap.get('supported') is True for cap in direction):
        return ()  # Explicit contradictory metadata always wins over a name.
    if all(cap.get('source') == 'metadata' for cap in direction):
        return endpoints
    # Only a known directional name may fill missing metadata. This remains an
    # untested inventory candidate, never gateway or health-check evidence.
    return endpoints if mode == task else ()


def duration(raw, video=False):
    if not 0 < len(raw) <= LIMIT:
        raise ValueError('Media must be at most 4 MiB')
    if not video:
        try:
            with wave.open(io.BytesIO(raw)) as wav:
                frames = wav.getnframes()
                seconds = frames / wav.getframerate()
                size = frames * wav.getsampwidth() * wav.getnchannels()
                if size > len(raw) or len(wav.readframes(frames)) != size:
                    raise ValueError('Incomplete WAV')
        except (wave.Error, EOFError, ZeroDivisionError) as exc:
            raise ValueError('Expected PCM WAV') from exc
    else:
        if raw[4:8] != b'ftyp':
            raise ValueError('Expected MP4 video')
        try:
            # Fixed demuxer and pipe-only input; do not resolve external file references.
            result = subprocess.run(['ffprobe', '-v', 'error', '-protocol_whitelist', 'pipe',
                '-f', 'mov', '-enable_drefs', '0', '-i', 'pipe:0', '-select_streams', 'v:0',
                '-show_entries', 'stream=codec_type,duration:format=duration', '-of', 'json'],
                input=raw, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=5, check=True)
            meta = json.loads(result.stdout)
            track = meta['streams'][0]
            if track['codec_type'] != 'video':
                raise ValueError('Missing video track')
            seconds = max(float(v) for v in (track.get('duration'), meta['format'].get('duration')) if v is not None)
        except FileNotFoundError as exc:
            raise ValueError('MP4 inspection requires ffprobe') from exc
        except (subprocess.SubprocessError, IndexError, KeyError, ValueError) as exc:
            raise ValueError('Invalid MP4 video or unknown duration') from exc
    if not 0 < seconds <= SECONDS:
        raise ValueError('Media duration must be at most 60 seconds')
    return seconds


def prepare(mode, endpoint, model, base, headers, key, text, clip):
    mime = 'video/mp4' if mode == 'watch' else 'audio/wav'
    headers.update({'Accept': 'application/json', 'Authorization': 'Bearer ' + key['api_key']})
    if mode != 'speak':
        if not isinstance(clip, str) or len(clip) > 4*((LIMIT+2)//3):
            raise ValueError('One inline WAV or MP4 is required (4 MiB maximum)')
        raw = base64.b64decode(clip, validate=True)
        duration(raw, mode == 'watch')
    if mode == 'speak':
        if clip is not None or len(text) > 4096:
            raise ValueError('Speech requires text only (up to 4096 characters)')
        url = _openai_versioned_path(base, 'audio/speech')
        headers['Accept'] = 'audio/wav'
        args = {'json': dict(model=model, voice='alloy', input=text, response_format='wav')}
    elif mode == 'transcribe':
        url = _openai_versioned_path(base, 'audio/transcriptions')
        headers.pop('Content-Type', None)
        args = {'data': {'model': model, 'response_format': 'json'}, 'files': {'file': ('clip.wav', raw, mime)}}
    elif endpoint == 'gemini_generate':
        headers.pop('Authorization'); headers['x-goog-api-key'] = key['api_key']
        root = base if base.endswith(('/v1beta', '/v1')) else base + '/v1beta'
        url = root + '/models/' + quote(model.removeprefix('models/'), safe='') + ':generateContent'
        args = {'json': {'contents': [{'role': 'user', 'parts': [{'text': text}, {'inlineData': {'mimeType': mime, 'data': clip}}]}]}}
    else:
        url = _openai_versioned_path(base, wire_path(base, 'chat/completions'))
        args = {'json': dict(model=model, messages=[dict(role='user', content=[{'type':'text', 'text':text},
            {'type':'input_audio','input_audio':{'data':clip, 'format':'wav'}}])], stream=False)}
    return dict(kind='av', mode=mode, endpoint=endpoint, url=url, headers=headers, args=args)


def stream(prepared, client_socket=None):
    from core.chat import sse
    mode, endpoint = prepared['mode'], prepared['endpoint']
    started = time.monotonic()
    yield sse('ready', endpoint=endpoint)
    guard = RequestGuard(started + 60, client_socket)
    received_response = False
    try:
        with requests.Session() as session:
            adapter = GuardedAdapter(guard)
            for scheme in ('http://', 'https://'):
                session.mount(scheme, adapter)
            with session.post(prepared['url'], headers=prepared['headers'], **prepared['args'], stream=True,
                              timeout=guard.timeout(), allow_redirects=False) as response:
                received_response = True
                if response.status_code != 200:
                    yield sse('error', message=f'Upstream HTTP {response.status_code}')
                    return
                raw = bytearray()
                for chunk in response.iter_content(16384):
                    guard.check()
                    if len(raw) + len(chunk) > (LIMIT if mode == 'speak' else 512 * 1024):
                        raise ValueError('Response too large')
                    raw.extend(chunk)
        guard.check()
        if mode == 'speak':
            duration(raw)
            yield sse('media', assets=[{'kind':'audio', 'url':'data:audio/wav;base64,' + base64.b64encode(raw).decode()}])
        else:
            obj = json.loads(raw)
            if mode == 'transcribe':
                text = obj['text']
            elif endpoint == 'gemini_generate':
                text = ''.join(p['text'] for p in obj['candidates'][0]['content']['parts'] if 'text' in p and not p.get('thought'))
            else:
                text = obj['choices'][0]['message']['content']
            if not isinstance(text, str) or not text.strip():
                raise ValueError('Missing text')
            yield sse('delta', text=text)
        yield sse('done', duration_ms=round((time.monotonic()-started)*1000))
    except (requests.Timeout, requests.ConnectionError) as exc:
        if mode == 'speak' and not received_response:
            yield sse('error', message='Media generation timed out' if isinstance(exc, requests.Timeout)
                      else 'Media upstream connection failed')
        else:
            yield sse('error', message='Media request interrupted or invalid upstream response')
    except (ValueError, TypeError, KeyError, IndexError, requests.RequestException, TimeoutError, GatewayCancelled):
        yield sse('error', message='Media request interrupted or invalid upstream response')
    finally:
        guard.close()
