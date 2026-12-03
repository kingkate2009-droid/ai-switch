import pytest

from core.chat_events import decode_frame


@pytest.mark.parametrize('protocol,frame,kind,value', [
    ('openai_chat', {'choices':[{'delta':{'tool_calls':[{'index':2,'function':{'arguments':'part'}}]}}]}, 'call','part'),
    ('openai_responses', {'type':'response.function_call_arguments.delta','delta':'part'}, 'call','part'),
    ('openai_responses', {'type':'response.output_item.done','item':{'type':'function_call_output','call_id':'t','output':'ok'}}, 'result','ok'),
    ('anthropic_messages', {'type':'content_block_delta','delta':{'partial_json':'part'}}, 'call','part'),
    ('anthropic_messages', {'type':'content_block_start','content_block':{'type':'tool_result','content':'error','is_error':True}}, 'result','error'),
    ('gemini_generate', {'candidates':[{'content':{'parts':[{'functionResponse':{'id':'t','name':'lookup','response':{'v':1}}}]}}]}, 'result','{"v": 1}'),
])
def test_tool_frames_do_not_become_chat_text(protocol,frame,kind,value):
    events, _, failed = decode_frame(protocol,frame)
    (event,payload), = events
    assert not failed and event == 'tool' and payload['kind'] == kind and payload['value'] == value
    if value == 'error':
        assert payload['failed'] is True
