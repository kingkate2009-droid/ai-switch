import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from backends.antigravity import AntigravityAdapter
from core import antigravity_launch as launcher, data, gateway_sync as sync
from test_gateway import inventory


@pytest.fixture
def agy(tmp_path, monkeypatch, inventory):
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setattr(data, 'DATA_DIR', tmp_path / '.ai-switch')
    adapter = AntigravityAdapter()
    monkeypatch.setattr(adapter, 'is_installed', lambda: True)
    path = data.DATA_DIR / 'antigravity-home/.gemini/antigravity-cli/settings.json'
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({'modelProvider':'gemini','customModelsConfig':{'customModels':{}}, 'permissions':{'deny':['example']}}))
    raw = dict(mode='gateway', base_url='https://gateway.invalid:8443', model_target=dict(
        downstream_id='d', model='beta', protocol='gemini_generate'))
    data.save_backend_config('antigravity', {'gateway_sync':raw})
    inventory[0]['api_key'] = 'fixture-one'
    return adapter, path, raw


def test_process_contract_rotation_revocation_and_restore(agy, inventory, monkeypatch):
    adapter, path, raw = agy
    if os.name != 'posix':
        # The launcher requires a separate POSIX profile. Validate rejection
        # on Windows instead of attempting to exec a shebang script.
        original = path.read_bytes()
        with pytest.raises(ValueError, match='POSIX profile'):
            adapter.reconcile()
        with pytest.raises(ValueError):
            launcher.launch()
        assert path.read_bytes() == original
        return
    original = json.loads(path.read_text())
    direct = adapter._settings_path
    direct.parent.mkdir(parents=True)
    direct.write_text('{"model":"personal"}')
    monkeypatch.setenv('GEMINI_API_KEY','personal-token')
    monkeypatch.setenv('AGY_ADC_AUTH','true')
    binary = Path.home() / '.local/bin/agy'
    binary.parent.mkdir(parents=True)
    binary.write_text(f'#!{sys.executable}\n' + '''import os, sys, json, hashlib
from pathlib import Path
p = Path.home() / '.gemini/antigravity-cli/settings.json'
model = json.loads(p.read_text())['customModelsConfig']['customModels'][sys.argv[2]]
print(json.dumps([sys.argv[1:],model['modelName'],os.environ['GOOGLE_GEMINI_BASE_URL'],hashlib.sha256(os.environ['GEMINI_API_KEY'].encode()).hexdigest(),'AGY_ADC_AUTH' in os.environ]))
''')
    binary.chmod(0o700)
    calls = []
    def probe(exe, argv, env):
        calls.append(json.loads(subprocess.check_output(argv, executable=exe, env=env)))
    monkeypatch.setattr(launcher.os,'execve',probe)
    adapter.reconcile()
    adapter.reconcile()
    backup, = path.parent.glob('*.bak')
    assert backup.stat().st_mode & 0o777 == 0o600 and json.loads(backup.read_text()) == original
    for secret in ('fixture-one','fixture-two'):
        inventory[0]['api_key'] = secret
        launcher.launch()
        assert calls[-1] == [['--model','aiswitch-gateway'], 'gemini-api://gateway.invalid:8443/models/beta',
                             'gateway.invalid:8443', hashlib.sha256(secret.encode()).hexdigest(), False]
        assert secret not in path.read_text() + backup.read_text() + json.dumps(sync.preview('antigravity'))
    assert os.environ['GEMINI_API_KEY'] == 'personal-token'
    inventory[0]['routes'] = []
    with pytest.raises(ValueError): launcher.launch()
    edited = json.loads(path.read_text())
    edited['theme'] = 'user'
    path.write_text(json.dumps(edited))
    data.save_backend_config('antigravity', {'gateway_sync':{'mode':'direct'}})
    adapter.reconcile()
    with pytest.raises(ValueError): launcher.launch()
    assert len(calls) == 2 and json.loads(path.read_text()) == dict(original,theme='user')
    assert direct.read_text() == '{"model":"personal"}'


@pytest.mark.parametrize('conflict',['http','protocol','redirect','occupied','mode','edited','missing'])
def test_no_partial_write_or_launch(agy, conflict, monkeypatch):
    adapter, path, raw = agy
    if conflict == 'http': raw['base_url'] = 'http://gateway.invalid'
    if conflict == 'protocol': raw['model_target']['protocol'] = 'openai_chat'
    if conflict == 'redirect':
        source = path.rename(path.with_suffix('.old'))
        path.symlink_to(source)
    if conflict == 'missing': path.unlink()
    if conflict in ('mode','occupied','edited'):
        if conflict == 'edited' and os.name == 'posix': adapter.reconcile()
        doc = json.loads(path.read_text())
        if conflict == 'mode': doc['modelProvider'] = ''
        else: doc['customModelsConfig']['customModels'][launcher.MODEL_KEY] = {'modelName':'user'}
        path.write_text(json.dumps(doc))
    data.save_backend_config('antigravity', {'gateway_sync':raw})
    before = {p:p.read_bytes() for p in path.parent.iterdir()}
    with pytest.raises(ValueError): adapter.reconcile()
    monkeypatch.setattr(os,'execve',lambda *args: pytest.fail('unexpected launch'))
    with pytest.raises(ValueError): launcher.launch()
    assert {p:p.read_bytes() for p in path.parent.iterdir()} == before
