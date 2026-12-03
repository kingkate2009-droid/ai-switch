"""Independent worst-case enumeration and report integration for community tests."""
from itertools import product
import json

from core.community_quality import COMMUNITY_CASES, AUTO_CASES, candy_guaranteed
from core.quality_benchmarks import grade, select_cases, suite_id
from core import model_quality as quality, prompt_center
from test_quality_benchmarks import _mock_evaluation


def worst_failures(round_stock, star_stock):
    bad = set()
    for ra, rp, rw, sa, sp, sw in product(*(range(n+1) for n in (*round_stock, *star_stock))):
        if not ((ra and sp) or (rp and sa)):
            bad.add((ra+rp+rw, sa+sp+sw))
    return bad


def test_candy_answers_exhaustively_and_all_optimal_allocations():
    bad = worst_failures((7,9,8), (7,6,4))
    good = [(r,s) for r in range(25) for s in range(18) if (r,s) not in bad]
    assert min(r+s for r,s in good) == 21
    assert max(r+s for r,s in bad)+1 == 29
    case = AUTO_CASES[0]
    for r in range(25):
        for s in range(18):
            assert candy_guaranteed(r,s) == ((r,s) not in bad)
            assert grade(case, json.dumps({'total':r+s,'round':r,'star':s}))[0] == ((r,s) in good and r+s==21)
    for answer in ['21', '不是21，答案29', '{"total":21,"round":8,"star":13}',
                   '{"total":21,"round":true,"star":20}',
                   '{"total":21,"round":9,"round":8,"star":12}']:
        assert not grade(case, answer)[0]
    other_bad = worst_failures((9,7,6), (5,8,4))
    assert min(r+s for r in range(23) for s in range(18) if (r,s) not in other_bad)==20


def test_community_catalog_and_report(monkeypatch):
    assert len(COMMUNITY_CASES)==20 and len(AUTO_CASES)==8
    assert len({c['id'] for c in COMMUNITY_CASES})==20
    assert all(c['source'].startswith('https://') and c['rubric'] for c in COMMUNITY_CASES)
    assert select_cases('community')==list(AUTO_CASES)
    assert suite_id('community',1)!=suite_id('standard',1)
    templates=[p for p in prompt_center.listing() if p.get('collection')=='community']
    assert len(templates)==20 and all('expected' not in p for p in templates)
    assert '21' not in next(p['body'] for p in templates if p['id']=='community-candy_strategy')
    replies={'candy_strategy':'{"total":21,"round":9,"star":12}', 'candy_blind':'29',
             'candy_twenty':'20', 'decimal':str(max(9.11,9.9)), 'negative_decimal':str(max(-9.11,-9.9)),
             'strawberry':str('strawberry'.count('r')), 'strawberrrry':str('strawberrrry'.count('r')), 'car_wash':'开车'}
    sent=[]
    def response(_ep,_url,_key,_model,prompt):
        case=next(c for c in AUTO_CASES if c['prompt']==prompt); sent.append(case['id'])
        return {'text':replies[case['id']], 'response_model':'model-x','latency_ms':1,
                'truncated':False,'finish_reason':'stop','attempts':1}
    _mock_evaluation(monkeypatch,response)
    report=quality.evaluate_model_quality('vendor','key','model-x',profile='community')
    assert len(sent)==report['total']==report['completed']==report['correct']==8
    assert report['score']==100 and report['profile']=='community'
    assert report['dimensions']['code']['score'] is None
