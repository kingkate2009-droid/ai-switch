"""Normalize provider frames for display. Tool data never becomes assistant prose."""
import json


def decode_frame(protocol, obj):
    events = []
    def text(value):
        if isinstance(value, str) and value:
            events.append(('delta', {'text': value}))

    def tool(index, name='', value='', *, replace=False, result=False, call_id='', failed=False):
        events.append(('tool', dict(index=str(index), name=name or '', call_id=call_id or '',
                      value=value if isinstance(value, str) else json.dumps(value, ensure_ascii=False),
                      replace=replace, kind='result' if result else 'call', failed=failed)))

    kind = obj.get('type')
    if obj.get('error') or kind in ('error', 'response.failed', 'response.incomplete'):
        return [], False, True
    if protocol == 'openai_chat':
        choice = (obj.get('choices') or [{}])[0]
        delta = choice.get('delta') or {}
        if delta.get('role') == 'tool':
            tool(0, delta.get('name'), delta.get('content', ''), result=True, call_id=delta.get('tool_call_id'))
        else:
            text(delta.get('content'))
        calls = delta.get('tool_calls') or []
        if delta.get('function_call'):
            calls = [dict(function=delta['function_call'])]
        for i, call in enumerate(calls):
            fn = call.get('function') or {}
            tool(call.get('index', i), fn.get('name'), fn.get('arguments', ''), call_id=call.get('id'))
        done = bool(choice.get('finish_reason'))
    elif protocol == 'openai_responses':
        index = obj.get('output_index', 0)
        if kind == 'response.output_text.delta':
            text(obj.get('delta'))
        if kind in ('response.function_call_arguments.delta', 'response.function_call_arguments.done'):
            tool(index, value=obj.get('arguments', obj.get('delta', '')), replace=kind.endswith('.done'))
        items = [(index, obj.get('item') or {})] if kind in ('response.output_item.added', 'response.output_item.done') else []
        if kind == 'response.completed':
            items = enumerate((obj.get('response') or {}).get('output') or [])
        for i, item in items:
            if item.get('type') in ('function_call', 'function_call_output'):
                result = item['type'] == 'function_call_output'
                tool(i, item.get('name'), item.get('output' if result else 'arguments', ''), replace=True,
                     call_id=item.get('call_id'), result=result)
        done = kind == 'response.completed'
    elif protocol == 'anthropic_messages':
        index = obj.get('index', 0)
        block = obj.get('content_block') or {}
        delta = obj.get('delta') or {}
        if kind == 'content_block_start' and block.get('type') == 'tool_use':
            tool(index, block.get('name'), block.get('input') or '', call_id=block.get('id'))
        elif kind == 'content_block_start' and block.get('type') == 'tool_result':
            tool(index, value=block.get('content', ''), result=True, call_id=block.get('tool_use_id'), failed=block.get('is_error') is True)
        if kind == 'content_block_delta':
            if 'partial_json' in delta:
                tool(index, value=delta['partial_json'])
            else:
                text(delta.get('text'))
        done = kind == 'message_stop'
    else:
        candidate = (obj.get('candidates') or [{}])[0]
        for i, part in enumerate((candidate.get('content') or {}).get('parts', [])):
            if not part.get('thought'):
                text(part.get('text'))
            for key in ('functionCall', 'functionResponse'):
                if key in part:
                    item = part[key]; result = key == 'functionResponse'
                    value = item.get('response' if result else 'args', {})
                    tool(item.get('id') or i, item.get('name'), value, replace=True, result=result,
                         call_id=item.get('id'), failed=result and isinstance(value, dict) and 'error' in value)
        reason = candidate.get('finishReason')
        if reason not in (None, 'STOP', 'MAX_TOKENS'):
            return [], False, True
        done = bool(reason)
    return events, done, False
