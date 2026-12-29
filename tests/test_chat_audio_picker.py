"""Speech inventory candidates are not paid health-check results."""
import copy

import pytest

from app import app
from core import chat
from core.endpoints import model_capability_record, model_modality, request_capability_match
from test_chat_media import body, vendor  # noqa: F401 -- shared isolated fixture


@pytest.mark.parametrize('model,mode,src,dst', [
    ('mimo-v2.5-tts', 'speak', 'text', 'audio'),
    ('gpt-4o-mini-tts', 'speak', 'text', 'audio'),
    ('tts-1-hd', 'speak', 'text', 'audio'),
    ('myshell-ai/MeloTTS', 'speak', 'text', 'audio'),
    ('CosyVoice3', 'speak', 'text', 'audio'),
    ('VoxCPM2', 'speak', 'text', 'audio'),
    ('canopylabs/orpheus-v1-english', 'speak', 'text', 'audio'),
    ('whisper-1', 'transcribe', 'audio', 'text'),
    ('openai/whisper-large-v3-turbo', 'transcribe', 'audio', 'text'),
    ('mimo-v2.5-asr', 'transcribe', 'audio', 'text'),
    ('grok-stt', 'transcribe', 'audio', 'text'),
    ('x-ai/grok-voice-stt-1.0', 'transcribe', 'audio', 'text'),
    ('gpt-4o-mini-transcribe', 'transcribe', 'audio', 'text'),
    ('SenseVoiceSmall', 'transcribe', 'audio', 'text'),
    ('gpt-4o-audio-preview', 'listen', 'audio', 'text'),
    ('openai/gpt-audio-mini', 'listen', 'audio', 'text'),
    ('stepaudio-2.5-chat', 'listen', 'audio', 'text'),
])
def test_unprobed_speech_inventory_is_directional_and_read_only(vendor, model, mode, src, dst):
    key = vendor['keys'][0]
    key.update(models=[model], model_health={}, endpoint_capabilities={}, fetch_models=False,
               model_aliases={model: 'Speech alias'})
    original = copy.deepcopy(vendor)
    endpoints = ['openai_chat'] if mode == 'listen' else ['openai_audio']
    rows = app.test_client().get('/api/chat/targets?mode=' + mode).json['targets']
    selected = next(t for t in rows if t['key_id'] == '1')['models']
    assert [(m['id'], m['name'], m['endpoints'], m['configured_only']) for m in selected] == [
        (model, 'Speech alias', endpoints, endpoints)]
    cap = selected[0]['capabilities']
    assert cap['inputs'][src] == {'supported': True, 'source': 'inference'}
    assert cap['outputs'][dst] == {'supported': True, 'source': 'inference'}
    assert cap['evidence']['status'] == 'inferred'
    assert request_capability_match(cap, inputs=[src], outputs=[dst])['matches'] is False
    if mode != 'listen':
        opposite = 'transcribe' if mode == 'speak' else 'speak'
        assert chat.chat_endpoints(key, model, opposite, vendor) == []
        assert chat.chat_endpoints(key, model, 'listen', vendor) == []
        assert model_modality(model) == 'audio'
    assert chat.chat_endpoints(key, model, 'text', vendor) == []
    assert vendor == original


@pytest.mark.parametrize('model', [
    'gpt-realtime', 'gpt-4o-realtime-preview', 'stepaudio-2.5-realtime',
    'voxtral-mini-transcribe-realtime-2602', 'senseaudio-asr-stream-1.5',
    'senseaudio-music-2.0', 'senseaudio-voice-isolation-1.5', 'grok-voice-latest',
    'generic-audio', 'text-only', 'gpt-4o',
])
def test_generic_audio_realtime_and_effects_are_not_guessed_as_speech(vendor, model):
    key = vendor['keys'][0]
    key.update(models=[model], model_health={}, endpoint_capabilities={})
    for mode in ('speak', 'transcribe', 'listen'):
        assert chat.chat_endpoints(key, model, mode, vendor) == []


@pytest.mark.parametrize('mode,model', [
    ('speak', 'mimo-v2.5-tts'), ('transcribe', 'mimo-v2.5-asr'),
    ('listen', 'gpt-4o-audio-preview'),
])
@pytest.mark.parametrize('exclusion', [
    'key_disabled', 'key_archived', 'vendor_archived', 'no_credential',
    'model_disabled', 'model_failed', 'endpoint_failed', 'manual_excluded',
])
def test_audio_inventory_respects_exclusions_at_listing_and_send(vendor, mode, model, exclusion):
    key = vendor['keys'][0]
    key.update(models=[model], model_health={}, endpoint_capabilities={})
    endpoint = 'openai_chat' if mode == 'listen' else 'openai_audio'
    if exclusion == 'key_disabled': key['enabled'] = False
    if exclusion == 'key_archived': key['archived'] = True
    if exclusion == 'vendor_archived': vendor['archived'] = True
    if exclusion == 'no_credential': key['api_key'] = ''
    if exclusion == 'model_disabled': key['disabled_models'] = [model]
    if exclusion == 'model_failed': key['model_health'] = {model: {'healthy': False}}
    if exclusion == 'endpoint_failed': key['endpoint_capabilities'] = {model: {'checks': {endpoint: {'healthy': False}}}}
    if exclusion == 'manual_excluded': key['endpoint_capabilities'] = {model: {'mode': 'manual', 'selected': []}}
    assert chat.chat_endpoints(key, model, mode, vendor) == []
    rows = app.test_client().get('/api/chat/targets?mode=' + mode).json['targets']
    assert all(t['key_id'] != '1' for t in rows)
    response = app.test_client().post('/api/chat/stream', json=body(mode, model, endpoint))
    assert response.status_code == 400


@pytest.mark.parametrize('mode,model,src,dst', [
    ('speak', 'mimo-v2.5-tts', 'text', 'audio'),
    ('transcribe', 'mimo-v2.5-asr', 'audio', 'text'),
    ('listen', 'gpt-4o-audio-preview', 'audio', 'text'),
])
def test_explicit_metadata_vetoes_name_even_when_endpoint_is_manually_selected(vendor, mode, model, src, dst):
    key = vendor['keys'][0]
    endpoint = 'openai_chat' if mode == 'listen' else 'openai_audio'
    key.update(models=[model], model_health={}, endpoint_capabilities={
        model: {'mode': 'manual', 'selected': [endpoint]}})
    key['model_metadata'] = {model: {'input_modalities': [src], 'output_modalities': ['image']}}
    assert chat.chat_endpoints(key, model, mode, vendor) == []
    key['model_metadata'][model]['output_modalities'] = [dst]
    assert chat.chat_endpoints(key, model, mode, vendor) == [endpoint]


def test_metadata_only_speech_does_not_require_generation_probe(vendor):
    key = vendor['keys'][0]
    key.update(models=[{'id': 'custom-model', 'input_modalities': ['audio'], 'output_modalities': ['text']}],
               model_health={}, endpoint_capabilities={})
    assert chat.chat_endpoints(key, 'custom-model', 'transcribe', vendor) == ['openai_audio']
    key['models'][0]['input_modalities'] = ['text']
    key['models'][0]['output_modalities'] = ['audio']
    assert chat.chat_endpoints(key, 'custom-model', 'speak', vendor) == ['openai_audio']
    assert chat.chat_endpoints(key, 'custom-model', 'transcribe', vendor) == []


def test_watch_and_text_keep_existing_verification_gate(vendor):
    key = vendor['keys'][0]
    key['model_health'] = {}
    key['endpoint_capabilities'] = {}
    key['model_metadata'] = {'text-only': {'input_modalities': ['text', 'video'], 'output_modalities': ['text']}}
    assert chat.chat_endpoints(key, 'text-only', 'watch', vendor) == []
    assert chat.chat_endpoints(key, 'text-only', 'text', vendor) == []


def test_realtime_metadata_is_not_mistaken_for_file_http_support(vendor):
    key = vendor['keys'][0]
    model = 'gpt-realtime'
    key.update(models=[model], model_health={}, endpoint_capabilities={})
    key['model_metadata'] = {model: {'input_modalities': ['text', 'audio'], 'output_modalities': ['text', 'audio']}}
    for mode in ('speak', 'transcribe', 'listen'):
        assert chat.chat_endpoints(key, model, mode, vendor) == []


def test_whisper_translation_keeps_its_separate_operation():
    assert model_modality('whisper-translation') == 'translation'


@pytest.mark.parametrize('model,modality', [
    ('image-01-live', 'image'), ('video-live', 'video'), ('gpt-chat-live', 'chat'),
])
def test_live_suffix_does_not_reclassify_non_audio_inventory(model, modality):
    assert model_modality(model) == modality


def test_inferred_audio_listen_does_not_expand_a_successful_endpoint(vendor):
    key = vendor['keys'][0]
    model = 'gpt-4o-audio-preview'
    key.update(models=[model], model_health={}, endpoint_capabilities={model: {
        'detected': ['gemini_generate'], 'checks': {'gemini_generate': {'healthy': True}}}})
    assert chat.chat_endpoints(key, model, 'listen', vendor) == ['gemini_generate']
