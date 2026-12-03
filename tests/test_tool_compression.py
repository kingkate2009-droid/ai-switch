import json
import pytest

from core import gateway as gw
from core.tool_compression import compact_request, compact_text
from scripts.tool_compression_trial import trial
from test_gateway import inventory, group, run, Upstream


LOG = 'INFO synthetic tool output\n' * 10 + 'ERROR exact message\n'


def test_paired_tasks_and_roundtrip():
    report = trial()
    assert all(r['raw_correct'] and r['compressed_correct'] and r['exact_roundtrip'] for r in report.values())
    assert all(report[k]['after_chars'] < report[k]['before_chars'] for k in ('directory', 'build_log'))


@pytest.mark.parametrize('text', ['[AI Switch marker]\n' + LOG, '{\n' + LOG, LOG.replace('\n', '\r\n'), 'x' * 256001])
def test_preserve_unsupported_formats(text):
    assert compact_text(text) == text


def test_native_protocols_keep_structured_and_error_results():
    output = {'type':'function_call_output', 'call_id':'a', 'output':LOG}
    body = {'input':[output, {'type':'function_call_output','output':{'value': LOG}}, {'role':'user','content':LOG}]}
    res, stats = compact_request(body, 'openai_responses')
    assert stats['changed'] == 1 and res['input'][0]['call_id'] == 'a' and res['input'][1:] == body['input'][1:]
    part = {'type':'tool_result','content':LOG, 'tool_use_id':'a'}
    body = {'messages':[{'role':'user','content':[part, dict(part,is_error=True), {'type':'text','text':LOG}]}]}
    res, stats = compact_request(body, 'anthropic_messages')
    assert stats['changed'] == 1 and res['messages'][0]['content'][1:] == body['messages'][0]['content'][1:]
    assert part['content'] == LOG


def test_dispatch_opt_in_retry_and_private_trace(inventory):
    d = inventory[0]; row = group(); calls = []
    body = dict(model=row['name'], messages=[dict(role='tool',tool_call_id='abc',content=LOG),dict(role='user',content=LOG)])
    def send(m, payload, *args):
        calls.append(payload['messages'])
        return Upstream(429 if len(calls) == 2 else 200)
    assert run(d,send,body=body).status_code == 200 and calls == [body['messages']]
    assert 'tool_compression' not in gw.traces()[0]
    gw.save_group(dict(row,compress_tool_results=True),row['id'])
    assert run(d,send,body=body).status_code == 200
    assert len(calls) == 3 and calls[1] == calls[2] and calls[1][0] == dict(body['messages'][0],content=compact_text(LOG))
    assert calls[1][1]['content'] == body['messages'][0]['content'] == LOG
    t = gw.traces()[0]; stats = t['tool_compression']
    assert stats == dict(fields=1,changed=1,skipped=0,before_chars=len(LOG),after_chars=len(calls[-1][0]['content']))
    assert t['attempts'][-1]['usage']['input_tokens'] == 10 and 'synthetic tool output' not in json.dumps(t)
