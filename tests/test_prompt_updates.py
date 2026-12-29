from datetime import datetime, timedelta
import base64
import hashlib
import json
from types import SimpleNamespace

import pytest
from app import app
from core import data, model_quality, prompt_center, prompt_updates as updates, quality_regression
from core.quality_benchmarks import select_cases
from test_quality_benchmarks import _mock_evaluation


def test_custom_quality_is_scored_and_scoped(monkeypatch):
    ids = ['qa-literal', 'community-decimal']
    expected = select_cases('center', ids)
    sent = []

    def response(_endpoint, _url, _key, _model, prompt):
        sent.append(prompt)
        case = next(row for row in expected if row['prompt'] == prompt)
        return dict(text=str(case['expected']), response_model='model-x', latency_ms=1,
                    truncated=False, finish_reason='stop', attempts=1)

    _mock_evaluation(monkeypatch, response)
    opts = dict(profile='center', repeats=2, case_ids=ids)
    record = model_quality.evaluate_model_quality('vendor', 'key', 'model-x', **opts)
    assert record['total'] == record['correct'] == 4
    assert sent == [c['prompt'] for c in expected] * 2
    assert record['case_ids'] == sorted(ids)
    assert quality_regression._answers(record)[0] == 100
    assert not quality_regression._answers(dict(record, case_ids=['qa-literal']))
    assert not quality_regression._answers(dict(record, repeats=1))


def test_selection_routes_and_invalid_ids(monkeypatch):
    client = app.test_client()
    import app as module
    captured = []

    def evaluate(*args, **kw):
        captured.append(kw)
        return {'status': 'completed'}

    monkeypatch.setattr(module, 'evaluate_model_quality', evaluate)
    monkeypatch.setattr(module, 'evaluate_key_quality', evaluate)
    for suffix in ('', '/models/m'):
        url = '/api/vendors/v/keys/k' + suffix + '/quality'
        assert client.post(url, json={}).status_code == 200
        assert captured[-1]['profile'] == 'standard'
        assert client.post(url, json={'profile': 'quick'}).status_code == 400
        for ids in ([], ['qa-literal'] * 2, ['community-pelican_svg'], ['unknown'], [False], 'qa-literal'):
            assert client.post(url+'?async=1', json={'profile': 'center', 'case_ids': ids}).status_code == 400
        opts = dict(profile='center', case_ids=['community-decimal'], repeats=2)
        assert client.post(url, json=opts).status_code == 200
        assert captured[-1] == opts
    assert len(captured) == 4


def test_daily_claim_and_recovery(monkeypatch):
    client = app.test_client()
    url = '/api/prompt-updates'
    assert client.put(url, json=dict(enabled=True, time='25:00')).status_code == 400
    assert client.put(url, json=dict(enabled=True, time='09:00')).json['enabled']
    scheduled = []
    monkeypatch.setattr(updates, 'threading', SimpleNamespace(Thread=lambda **kw: SimpleNamespace(start=lambda: scheduled.append(kw))))
    now = datetime(2026, 12, 28, 9, tzinfo=updates.TZ)
    assert not updates.dispatch(now=now-timedelta(minutes=1))
    assert updates.dispatch(now=now)
    assert not updates.dispatch(now=now+timedelta(seconds=1))
    monkeypatch.setattr(updates, 'FEEDS', {'quiz': updates.trivia})
    quiz = dict(response_code=0, results=[dict(question='What is 2 + 2?', correct_answer='4', incorrect_answers=['9','3','1'])])
    monkeypatch.setattr(updates, '_get', lambda url: json.dumps(quiz))
    job = scheduled.pop()
    job['target'](*job['args'])
    assert not updates.dispatch(now=now+timedelta(hours=1))
    assert updates.status()['count'] == 1
    case, = updates.graded()
    assert case['expected'] == 'C'
    assert select_cases('center', [case['id']]) == [case]
    item = next(i for i in prompt_center.listing() if i['id'] == case['id'])
    assert 'expected' not in item and item['body'] == case['prompt']
    assert updates.dispatch(now=now+timedelta(days=1))
    job = scheduled.pop()
    job['target'](*job['args'])
    assert updates.status()['history'][0]['results'][0]['updated'] == 0
    assert updates.dispatch(now=now+timedelta(days=2))
    monkeypatch.setattr(updates, '_get', lambda url: b'not json')
    job = scheduled.pop()
    job['target'](*job['args'])
    assert updates.status()['history'][0]['results'][0]['error'] and updates.status()['count'] == 1
    monkeypatch.setattr(data, 'is_read_only', lambda: True)
    assert not updates.dispatch(now=now+timedelta(days=3))


def test_markdown_digest_and_forum_text(monkeypatch):
    raw = b'---\nname: sample\n---\nDescription'
    entry = dict(name='/skills/sample/SKILL.md', size=len(raw), hash=base64.b64encode(hashlib.sha256(raw).digest()).decode())
    monkeypatch.setattr(updates, '_get', lambda url, *a: json.dumps({'files':[entry]}) if url.endswith('/flat') else (b'{}' if 'git/trees' in url else raw))
    ident, skill = next(updates.skills({}))
    assert skill['body'] == raw.decode() and not skill['chat_supported']
    assert list(updates.skills({ident: skill})) == []
    entry['hash'] = 'wrong'
    with pytest.raises(ValueError):
        list(updates.skills({}))
    post = dict(accepted_answer_id=2, question_id=1, title='Puzzle', owner={'display_name':'writer'},
                content_license='CC BY-SA 4.0', body='<p>Find the missing value and explain your reasoning.</p>')
    monkeypatch.setattr(updates, '_get', lambda url: json.dumps({'items':[post]}))
    _, puzzle = next(updates.puzzles({}))
    assert '<p>' not in puzzle['body'] and 'expected' not in puzzle


def test_github_tree_pins_blob_and_skips_unchanged_content(monkeypatch):
    revision = 'a' * 40
    raw = b'---\nname: example\n---\nexample'
    digest = hashlib.sha1(b'blob %d\0' % len(raw) + raw).hexdigest()
    tree = dict(sha=revision, truncated=False, tree=[dict(type='blob', path='skills/example/SKILL.md',
                                                       size=len(raw), sha=digest)])
    reads = []

    def fetch(url, limit):
        if '/git/trees/' in url:
            return json.dumps(tree)
        reads.append(url)
        return raw

    monkeypatch.setattr(updates, '_get', fetch)
    (ident, skill), = updates.skills({})
    assert len(reads) == 1 and revision in reads[0] and revision in skill['source']
    assert list(updates.skills({ident: skill})) == [] and len(reads) == 1
