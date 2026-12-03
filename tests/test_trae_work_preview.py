import json
from urllib.parse import urlsplit

import pytest

import app as module
from core import gateway, gateway_sync, trae_work_preview as preview
from test_gateway import inventory, Upstream


@pytest.mark.parametrize('protocol,grouped', [('openai_chat', False), ('anthropic_messages', True)])
def test_preview_fields_route_without_exposing_keys(protocol, grouped, inventory, monkeypatch, capsys):
    model = 'beta'
    if grouped:
        model = 'client/assistant'
        gateway.save_group(dict(name='internal-name', client_model=model, downstream_id='d', protocol=protocol,
                               members=[dict(vendor_id='v', key_id='1', model='alpha')]))
    owner = inventory[0]
    owner['api_key'] = 'downstream-secret'
    sent = []
    def send(member, body, *args, **kwargs):
        sent.append(body['model'])
        reply = ({'type':'message','role':'assistant','content':[{'type':'text','text':'ok'}]} if grouped else
                 {'choices':[{'message':{'role':'assistant','content':'ok'}}]})
        return Upstream(chunks=[json.dumps(reply).encode()])
    monkeypatch.setattr(module, '_gateway_send', send)
    monkeypatch.setattr(module, '_gateway_usage', lambda *a: None)
    preview.main(['--origin', 'http://localhost:2345/', '--downstream-id', 'd', '--protocol', protocol, '--model', model])
    text = capsys.readouterr().out
    assert sent == [] and not any(x in text for x in ('downstream-secret','private-','internal-name'))
    fields = json.loads(text)
    assert fields['full_url'] and fields['credential_ref'] == 'downstream:d' and fields['model_id'] == model
    url = urlsplit(fields['request_url'])
    assert url.netloc == 'localhost:2345' and url.path == ('/v1/messages' if grouped else '/v1/chat/completions')
    headers = {'x-api-key':'downstream-secret'} if grouped else {'Authorization':'Bearer downstream-secret'}
    response = module.app.test_client().post(url.path, headers=headers, json={'model':fields['model_id'],
        'max_tokens':10,'messages':[{'role':'user','content':'hello'}]})
    assert response.status_code == 200 and sent == [('alpha' if grouped else 'beta')]
    owner['routes'] = []
    with pytest.raises(ValueError): preview.worksheet('http://localhost','d',model,protocol)


def test_manual_form_never_enables_automatic_sync(inventory):
    with pytest.raises(ValueError): gateway_sync.normalize_config('trae-work', {'mode':'gateway','group_ids':['g']})
    for owner, model, protocol in [('unknown','alpha','openai_chat'),('d','alpha','openai_responses'),('d','unknown','openai_chat')]:
        with pytest.raises(ValueError): preview.worksheet('http://localhost',owner,model,protocol)
    with pytest.raises(ValueError): preview.worksheet('https://example.invalid/v1','d','alpha','openai_chat')
