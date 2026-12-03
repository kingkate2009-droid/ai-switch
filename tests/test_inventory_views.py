import gzip

from app import app
from core import data


def test_summary_and_detail_scopes(monkeypatch):
    k = dict(id='1', api_key='fixture-secret', access_token='private-token', models=['mid'],
             model_health={'mid': {'healthy': True}}, disabled_models=['mid'], skip_health_monitoring=True)
    v = dict(id='5', name='Vendor', provider='custom', access_token='vendor-token',
             headers={'X-Account':'private-header'}, keys=[k,dict(k,id='2',archived=True)])
    data._save_data(dict(vendors=[v,dict(v,id='6',archived=True)],settings={}))
    monkeypatch.setattr('app.get_all_health_status', lambda: {'5:1': dict(healthy=False,raw_results=['detail-only'])})
    client=app.test_client()
    summary=client.get('/api/vendors/summary'); vendor,=summary.json['vendors']; key,=vendor['keys']
    assert key['usable'] and vendor['id']=='5' and not any(s in summary.text for s in
        ('fixture-secret','private-token','vendor-token','private-header','detail-only','model_health'))
    detail=client.get('/api/vendors/5/detail').json
    assert detail['vendor']==client.get('/api/vendors').json['vendors'][0]
    assert detail['health']['5:1']['raw_results']==['detail-only']
    assert client.get('/api/vendors/6/detail').status_code==404


def test_single_locale_and_negotiated_encoding():
    client=app.test_client()
    args={'json': {'lang':'zh-TW'}}
    legacy=client.post('/api/lang',**args).json
    one=client.post('/api/lang?view=single',**args)
    assert one.json=={'lang':'zh-TW','strings':legacy['strings']} and len(legacy['locales'])==3
    compressed=client.post('/api/lang?view=single',headers={'Accept-Encoding':'gzip'},**args)
    assert 'Accept-Encoding' in compressed.vary and compressed.content_encoding=='gzip'
    assert gzip.decompress(compressed.data)==one.data
    identity=client.post('/api/lang?view=single',headers={'Accept-Encoding':'gzip;q=0'},**args)
    assert not identity.content_encoding and identity.data==one.data
