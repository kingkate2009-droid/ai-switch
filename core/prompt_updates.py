"""Public prompt feeds. Never install files or submit evaluations in the scheduler."""
import base64
from datetime import datetime, timedelta, timezone
import hashlib
from html import unescape
from html.parser import HTMLParser
import json
import re
import threading
import time
from uuid import uuid4

import requests
from core import data

STORE = 'prompt_updates_v1'
TZ = timezone(timedelta(hours=8))
DEFAULT_TIME = '09:00'
LIMIT = 60


def _get(url, limit=512000):
    # Fixed public hosts only. Do not send cookies, workspace credentials or .netrc.
    with requests.Session() as session:
        session.trust_env = False
        with session.get(url, timeout=(4, 8), allow_redirects=False, stream=True,
                         headers={'User-Agent': 'AI-Switch-PromptLibrary/1.0'}) as response:
            if response.status_code != 200:
                raise ValueError('feed unavailable')
            raw = bytearray()
            start = time.monotonic()
            for chunk in response.iter_content(16384):
                raw.extend(chunk)
                if len(raw) > limit or time.monotonic() - start > 15:
                    raise ValueError('feed size or duration exceeded')
            return bytes(raw)


def _id(text):
    return hashlib.sha256(text.encode()).hexdigest()[:20]


def skills(previous, repo='obra/superpowers'):
    api = 'https://api.github.com/repos/' + repo
    try:
        tree = json.loads(_get(api + '/git/trees/main?recursive=1', 2500000))
        if tree.get('truncated') or not re.fullmatch('[0-9a-f]{40}', tree.get('sha', '')):
            raise ValueError('incomplete Git tree')
        files = [dict(name='/' + x['path'], size=x['size'], hash=x['sha'])
                 for x in tree['tree'] if x['type'] == 'blob']
        revision = tree['sha']
    except (requests.RequestException, ValueError, KeyError):
        revision = 'main'
        files = json.loads(_get('https://data.jsdelivr.com/v1/package/gh/' + repo + '@main/flat'))['files']

    def checksum(raw):
        if revision == 'main':
            return base64.b64encode(hashlib.sha256(raw).digest()).decode()
        return hashlib.sha1(b'blob %d\0' % len(raw) + raw).hexdigest()

    from core.prompt_center import BUILTINS
    known = {item['title']: item['body'] for item in BUILTINS.values() if item.get('repository') == repo}
    found = 0
    downloaded = 0
    failed = 0
    for entry in files:
        path = entry['name']
        match = re.fullmatch(r'/skills/([a-z0-9-]{1,80})/SKILL\.md', path)
        if not match or not 0 < entry['size'] <= 32000:
            continue
        found += 1
        name = match[1]
        ident = 'feed-skill-' + repo.split('/')[0] + '-' + name
        digest = entry['hash']
        old = previous.get(ident, {})
        if old.get('digest') == digest or (old.get('body') and checksum(old['body'].encode()) == digest):
            continue
        if name in known and checksum(known[name].encode()) == digest:
            continue
        if downloaded >= 8:
            break
        try:
            if revision != 'main' and not re.fullmatch('[0-9a-f]{40}', digest):
                raise ValueError('bad Git blob id')
            for url in ('https://raw.githubusercontent.com/' + repo + '/' + revision + path,
                        'https://cdn.jsdelivr.net/gh/' + repo + '@' + revision + path):
                try:
                    raw = _get(url, 32000)
                    if checksum(raw) == digest:
                        break
                except (requests.RequestException, ValueError):
                    continue
            else:
                if revision != 'main':
                    blob = json.loads(_get(api + '/git/blobs/' + digest, 64000))
                    raw = base64.b64decode(blob.get('content', ''))
                else:
                    raw = b''
            if len(raw) != entry['size'] or checksum(raw) != digest:
                raise ValueError('revision mismatch')
            body = raw.decode('utf-8')
            if not body.startswith('---') or '\0' in body:
                raise ValueError('invalid markdown')
        except (ValueError, requests.RequestException):
            failed += 1
            if failed >= 3:
                break
            continue
        downloaded += 1
        yield ident, dict(kind='skill', title=name, body=body, collection='github', repository=repo,
                          license='MIT', source='https://github.com/' + repo + '/blob/' + revision + path,
                          digest=digest, chat_supported=False)
    if failed or not found:
        raise ValueError('incomplete skill feed')


class _Text(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []

    def handle_data(self, text):
        self.parts.append(text)

    def handle_starttag(self, tag, attrs):
        if tag in ('p', 'li', 'br', 'pre'):
            self.parts.append('\n')


def puzzles(previous):
    url = ('https://api.stackexchange.com/2.3/questions?order=desc&sort=creation&tagged=mathematics'
           '&site=puzzling&filter=withbody&pagesize=25')
    for post in json.loads(_get(url))['items']:
        if not post.get('accepted_answer_id') or post.get('closed_date') or '<img' in post['body']:
            continue
        parser = _Text()
        parser.feed(post['body'])
        parser.close()
        text = ''.join(parser.parts).strip()
        if not 40 <= len(text) <= 5000:
            continue
        number = int(post['question_id'])
        yield 'feed-puzzle-' + str(number), dict(
            kind='prompt', collection='quality', title=unescape(post['title'])[:150], body=text,
            repository='Puzzling · ' + unescape(post['owner']['display_name'])[:80],
            source=f'https://puzzling.stackexchange.com/q/{number}', license=post['content_license'],
            review_mode='人工观察', rubric='对照原帖采纳答案，核验解法与推理。', adaptation='HTML → text')


def trivia(previous):
    # Community-verified questions; keep the answer local and randomise neither order nor grading.
    result = json.loads(_get('https://opentdb.com/api.php?amount=10&category=18&difficulty=hard&type=multiple'))
    if result.get('response_code') != 0:
        raise ValueError('question feed unavailable')
    for row in result['results']:
        title = unescape(row['question']).strip()
        right = unescape(row['correct_answer']).strip()
        choices = sorted([right] + [unescape(v).strip() for v in row['incorrect_answers']])
        if not title or len(title) > 600 or len(choices) != 4 or len(set(choices)) != 4 or not all(0 < len(x) <= 300 for x in choices):
            continue
        prompt = title + '\n' + '\n'.join(f'{k}. {v}' for k, v in zip('ABCD', choices)) + '\n只回复正确选项的字母。'
        expected = 'ABCD'[choices.index(right)]
        yield 'feed-' + _id(prompt + expected), dict(kind='prompt', collection='quality', title=title[:140], body=prompt,
            source='https://opentdb.com/', repository='Open Trivia DB', license='CC BY-SA 4.0',
            review_mode='自动评分', adaptation='选项排序，限定单字母回答', expected=expected)


FEEDS = {
    'GitHub · obra/superpowers': skills,
    'GitHub · vercel-labs/agent-skills': lambda previous: skills(previous, 'vercel-labs/agent-skills'),
    'Puzzling': puzzles,
    'Open Trivia DB': trivia,
}


def items():
    return data.load_kv_payload(STORE, {}).get('items', {})


def graded():
    for ident, item in items().items():
        if item.get('expected') in ('A', 'B', 'C', 'D') and item.get('repository') == 'Open Trivia DB':
            yield dict(id=ident, category='code', title=item['title'],
                       prompt=item['body'], expected=item['expected'], scorer='exact', source=item['source'],
                       license=item['license'], adaptation=item['adaptation'])


def _running(state, now):
    return bool(state.get('owner') and state.get('expires', 0) > now.timestamp())


def _due(state, now):
    hour, minute = map(int, state.get('time', DEFAULT_TIME).split(':'))
    return now.replace(hour=hour, minute=minute, second=0, microsecond=0)


def status():
    state = data.load_kv_payload(STORE, {})
    now = datetime.now(TZ)
    due = _due(state, now)
    if state.get('day', '') >= now.date().isoformat():
        due += timedelta(days=1)
    enabled = state.get('enabled', False)
    return dict(enabled=enabled, time=state.get('time', DEFAULT_TIME), running=_running(state, now),
                next_run_at=due.isoformat() if enabled else None, history=state.get('history', []),
                count=len(state.get('items', {})), sources=list(FEEDS))


def configure(body):
    if (not isinstance(body, dict) or type(body.get('enabled')) is not bool
            or not isinstance(body.get('time'), str) or not re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d', body['time'])):
        raise ValueError('Expected enabled and HH:MM (UTC+8)')
    with data.edit_kv_payload(STORE, {}) as state:
        state.update(enabled=body['enabled'], time=body['time'])
    return status()


def _refresh(token, previous):
    changed, results = {}, []
    for name, feed in FEEDS.items():
        count = 0
        error = None
        try:
            for ident, item in feed(previous):
                if not item.get('body') or '\0' in item['body']:
                    continue
                old = previous.get(ident, {})
                if all(old.get(k) == v for k, v in item.items()):
                    continue
                if ident in changed:
                    continue
                changed[ident] = dict(item, checked_at=datetime.now(TZ).isoformat(timespec='seconds'), feed=name)
                count += 1
        except Exception as exc:
            error = type(exc).__name__
        results.append(dict(name=name, updated=count, error=error))
    if data.is_read_only():
        return
    with data.edit_kv_payload(STORE, {}) as state:
        if state.get('owner') != token:
            return
        stored = state.setdefault('items', {})
        stored.update(changed)
        for name in FEEDS:
            keys = sorted((k for k in stored if stored[k]['feed'] == name), key=lambda k: stored[k]['checked_at'])
            for key in keys[:-LIMIT]:
                del stored[key]
        event = dict(at=datetime.now(TZ).isoformat(timespec='seconds'), results=results)
        state['history'] = [event] + state.get('history', [])[:13]
        state.pop('owner', None)
        state.pop('expires', None)


def dispatch(*, manual=False, now=None):
    if data.is_read_only():
        return False
    now = (now or datetime.now(TZ)).astimezone(TZ)
    day = now.date().isoformat()

    def ready(state):
        return not _running(state, now) and (manual or (state.get('enabled') and now >= _due(state, now)
                                                       and state.get('day', '') < day))

    if not ready(data.load_kv_payload(STORE, {})):
        return False
    token = uuid4().hex
    with data.edit_kv_payload(STORE, {}) as state:
        if not ready(state):
            return False
        state.update(owner=token, expires=now.timestamp() + 900)
        if not manual:
            state['day'] = day
        previous = state.get('items', {})
    threading.Thread(target=_refresh, args=(token, previous), name='prompt-library-update', daemon=True).start()
    return True
