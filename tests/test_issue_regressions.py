"""Offline regressions for backend synchronization and persistence."""
from concurrent.futures import ThreadPoolExecutor
import os
import threading
from unittest.mock import Mock

import pytest

import backends
from backends import _config_io, base, openclaw
from backends.codex_cli import CodexCliAdapter
from backends.hermes import HermesAdapter
from backends.trae_work import TraeWorkAdapter
from core import crypto_secrets, data, providers, scheduler


def test_reconcile_followups_survive_failed_batch(monkeypatch):
    first, release, done = (threading.Event() for _ in range(3))
    calls = []
    def run(**kw):
        calls.append(kw)
        if len(calls) == 1:
            first.set()
            release.wait(5)
            raise RuntimeError('fixture')
        done.set()
    monkeypatch.setattr(backends, 'reconcile_all', run)
    backends.reconcile_all_async(model_ids=['first'])
    assert first.wait(3)
    worker = backends._reconcile_worker
    backends.reconcile_all_async(model_ids=['second'])
    backends.reconcile_all_async(model_ids=['third'])
    release.set()
    assert done.wait(3)
    worker.join(3)
    assert [x['model_ids'] for x in calls] == [['first'], ['second', 'third']]
    assert backends._reconcile_worker is None


def test_archive_and_delete_queue_after_persistence(monkeypatch):
    import app
    vendor = data.add_vendor('test', 'test', 'https://example.invalid')
    vid = vendor['id']
    key = data.add_key(vid, 'fixture', 'fixture-value')
    queue = Mock()
    monkeypatch.setattr(app, 'reconcile_all_async', queue)
    monkeypatch.setattr(app, 'reconcile_all', Mock(side_effect=AssertionError))
    client = app.app.test_client()
    path = '/api/vendors/' + vid
    for route in (path + '/keys/' + key['id'] + '/archive', path + '/archive'):
        for archived in (True, False):
            assert client.post(route, json={'archived': archived}).status_code == 200
    assert client.delete(path).status_code == 200
    assert data.get_vendor(vid) is None and queue.call_count == 5


def test_parallel_key_writes_survive():
    vid = data.add_vendor('parallel', 'parallel', 'https://parallel.invalid')['id']
    def create(i):
        return data.add_key(vid, str(i), 'local-fixture-' + str(i))['id']
    with ThreadPoolExecutor(6) as workers:
        created = list(workers.map(create, range(12)))
    assert set(created) == {k['id'] for k in data.get_vendor(vid)['keys']}


def test_config_damage_and_interrupted_write(tmp_path, monkeypatch):
    path = tmp_path / 'config.json'
    path.write_text('{broken')
    monkeypatch.setattr(openclaw, 'OPENCLAW_CONFIG_PATH', path)
    adapter = openclaw.OpenClawAdapter()
    assert adapter._load_openclaw_config() == {}
    with pytest.raises(ValueError):
        adapter._save_openclaw_config({'new': True})
    assert path.read_text() == '{broken'
    with pytest.raises(OSError):
        with _config_io.atomic_writer(path) as f:
            f.write('partial')
            raise OSError('interrupted')
    assert path.read_text() == '{broken' and list(tmp_path.iterdir()) == [path]
    path.write_text('{"ok":true}')
    adapter._save_openclaw_config({'updated': True})
    assert adapter._load_openclaw_config() == {'updated': True}


def test_hermes_respects_user_and_edited_slots(tmp_path, monkeypatch):
    path = tmp_path / '.env'
    monkeypatch.setattr(HermesAdapter, '_env_path', property(lambda _: path))
    path.write_text('# keep this\nOPENAI_API_KEY=manual\n')
    adapter = HermesAdapter()
    for provider in ('openai', 'anthropic', 'deepseek'):
        adapter.on_key_added({'provider': provider}, {'api_key': 'fixture'})
    path.write_text(path.read_text().replace('ANTHROPIC_API_KEY="fixture"', 'ANTHROPIC_API_KEY=changed'))
    adapter._apply_slots({}, remove_stale=True)
    assert adapter._load_env() == {'OPENAI_API_KEY': 'manual', 'ANTHROPIC_API_KEY': 'changed'}
    assert path.read_text().startswith('# keep this')


def test_codex_auth_does_not_mutate_environment(monkeypatch):
    monkeypatch.setenv('OPENAI_API_KEY', 'prior')
    codex = CodexCliAdapter()
    monkeypatch.setattr(codex, '_load_auth', lambda: {})
    save = Mock()
    monkeypatch.setattr(codex, '_save_auth', save)
    codex._set_active_auth('fixture')
    save.assert_called_once_with({'OPENAI_API_KEY': 'fixture'})
    assert os.environ['OPENAI_API_KEY'] == 'prior'
    codex.on_vendor_removed({})
    codex.on_key_added({}, {'api_key': 'fixture'})
    oc = openclaw.OpenClawAdapter()
    oc.on_key_removed({}, {})
    monkeypatch.setattr(oc, '_load_openclaw_config', lambda: {})
    oc.on_key_added({}, {'api_key': 'fixture'})


def test_trae_only_replaces_changed_files(tmp_path, monkeypatch):
    adapter = TraeWorkAdapter()
    paths = [tmp_path / name for name in ('one', 'two')]
    monkeypatch.setattr(adapter, '_models_paths', lambda: paths)
    adapter._save_models([])
    paths[1].write_text('stale')
    replace = Mock(wraps=os.replace)
    monkeypatch.setattr(os, 'replace', replace)
    adapter._save_models([])
    assert paths[0].read_bytes() == paths[1].read_bytes() and replace.call_count == 1


def test_settings_reject_wrong_types_before_mutation():
    from app import app
    before = data.get_settings().copy()
    for item in ({'health_check_enabled': 'false'}, {'arbitrary': 1}, {'health_fail_streak': True}):
        with pytest.raises(ValueError):
            data.update_settings(**item)
        assert app.test_client().post('/api/settings', json=item).status_code == 400
    assert data.get_settings() == before


def test_locale_aliases():
    from app import app
    from core.i18n import resolve_lang, get_translations
    for code in ('zh_CN', 'zh_TW'):
        canonical = code.replace('_', '-')
        assert app.test_client().post('/api/lang?view=single', json={'lang': code}).json['lang'] == canonical
        assert resolve_lang(code, None) == resolve_lang(None, code) == canonical
        assert get_translations(code) == get_translations(canonical)


def test_legacy_and_compact_envelope_interoperate():
    key = os.urandom(32)
    compact = crypto_secrets.encrypt_secret('local', key)
    assert compact.startswith('ENC1..')
    legacy = compact.replace('ENC1..', 'ENC1.' + crypto_secrets._b64e(bytes(8)) + '.')
    for value in (legacy, compact):
        assert crypto_secrets.decrypt_secret(value, key) == 'local'
        with pytest.raises(ValueError):
            crypto_secrets.decrypt_secret(value, os.urandom(32))


def test_default_tls_and_empty_probe_fallback(monkeypatch):
    monkeypatch.setattr(providers, '_session_local', threading.local())
    session = providers._new_session()
    assert session.verify is True
    response = Mock(status_code=200, text='{}')
    response.json.return_value = {'choices': [{'message': {'content': ''}}]}
    monkeypatch.setattr(session, 'post', Mock(return_value=response))
    ok, msg = providers._probe_chat_completions('https://example.invalid', {}, ['fixture'])
    assert ok and '"choices"' in msg, msg


def test_windows_without_localappdata(monkeypatch):
    monkeypatch.delenv('LOCALAPPDATA', raising=False)
    monkeypatch.setattr(base, 'is_windows', lambda: True)
    assert isinstance(base.enriched_env(), dict)


def test_interval_change_signals_live_scheduler(monkeypatch):
    signal = threading.Event()
    monkeypatch.setattr(scheduler, '_wake', signal)
    monkeypatch.setattr(scheduler, '_pause', threading.Event())
    monkeypatch.setattr(scheduler, '_state', scheduler._state.copy())
    monkeypatch.setattr(scheduler, 'is_thread_alive', lambda: True)
    scheduler.enable_monitoring(interval=120)
    assert signal.is_set() and data.get_settings()['check_interval_seconds'] == 120
