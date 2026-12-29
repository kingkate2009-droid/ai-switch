"""One bounded, metadata-only routing suggestion. Never dispatch a returned target ID."""
import json
import time

from core import gateway_budget as budget
from core.gateway_policy import reserve
from core.gateway_transport import GatewayCancelled


def suggest(group, members, requirements, body, deadline, send, limits, usage_callback):
    from core.model_guard import Inspector, Blocked
    from core.gateway import identity, cooldowns, _context_limit, response_chunks, _observe_attempt_usage, _attempt_cost

    locked = cooldowns()
    options = [m for m in members if identity(m) not in locked]
    advisors = [m for m in options if m.get('advisor') is True and m['upstream_protocol'] == 'openai_chat']
    info = dict(reason='advisor_skip', sent=False)
    if group['protocol'] != 'openai_chat' or len(advisors) != 1 or len(options) < 2 or group.get('max_attempts',3) < 2:
        return members, info
    advisor = advisors[0]
    # These descriptors contain no user text, attachments, headers, URLs or session values.
    description = dict(inputs=requirements['inputs'], features=requirements['features'],
                       turns=len(body['messages']) if isinstance(body.get('messages'), list) else 0,
                       candidates=[dict(index=i, model=m['model'], context=_context_limit(m)) for i,m in enumerate(options)])
    payload = dict(model=advisor['model'], stream=False, max_tokens=64, messages=[
        dict(role='system', content='Select a suitable listed model for this workload. Reply only with a JSON object with index (integer) and confidence (0 to 1).'),
        dict(role='user', content=json.dumps(description,ensure_ascii=False))])
    started = time.monotonic()
    end = min(started + 2, started + max(0, deadline-started)/4)
    release = reserve((group['id'], identity(advisor)),advisor.get('max_concurrent',0),end)
    if release is None:
        return members, info
    response = None
    counts = {}
    info.update({k: advisor[k] for k in ('vendor_id','key_id','model','upstream_protocol')})
    info['vendor_name'] = advisor['vendor'].get('name', '')
    try:
        price = budget.quote(dict(advisor,payload=payload), _context_limit(advisor)) if any('usd' in p for p in limits.values()) else None
        inspector = Inspector.member(advisor, 'advisor')
        inspector.check()
        settle = budget.admit(limits, True, price)
        info.update(sent=True, reason='advisor_invalid')
        response = send(advisor,payload,'openai_chat',end)
        info['http_status'] = response.status_code
        raw = bytearray()
        for chunk in response_chunks(response):
            if time.monotonic() >= end:
                raise TimeoutError()
            if len(raw) + len(chunk) > 16384:
                return members, info
            raw.extend(chunk)
        if time.monotonic() >= end:
            raise TimeoutError()
        obj = json.loads(raw)
        _observe_attempt_usage(counts,obj,'openai_chat')
        if response.status_code != 200:
            return members, info
        if settle:
            settle(counts)
        inspector.inspect(obj)
        inspector.finish()
        choice = obj['choices'][0]
        if choice.get('finish_reason') not in (None, 'stop') or choice['message'].get('tool_calls'):
            return members, info
        result = json.loads(choice['message']['content'])
        index, confidence = result['index'], result['confidence']
        if type(index) is not int or not 0 <= index < len(options) or type(confidence) not in (int,float) or not 0 <= confidence <= 1:
            return members, info
        info['confidence'] = confidence
        if confidence < .75:
            info['reason'] = 'advisor_low'
            return members, info
        chosen = options[index]
        info.update(reason='advisor_chosen', first={k:chosen[k] for k in ('vendor_id','key_id','model')})
        return [chosen]+[m for m in members if m is not chosen], info
    except Blocked as exc:
        info['reason'] = exc.code
        return members, info
    except GatewayCancelled:
        info['reason'] = 'cancelled'
        return members, info
    except budget.Denied:
        info['reason'] = 'advisor_budget'
        return members, info
    except Exception as exc:
        info['reason'] = 'advisor_timeout' if isinstance(exc,TimeoutError) or 'Timeout' in type(exc).__name__ else 'advisor_invalid'
        return members, info
    finally:
        try:
            if response is not None:
                response.close()
        finally:
            release()
        info['elapsed_ms'] = round((time.monotonic()-started)*1000)
        if info['sent']:
            info['usage'] = counts
            info['cost'] = _attempt_cost(advisor['model'],counts)
            info['status'] = 'success' if info['reason'] in ('advisor_low','advisor_chosen') else 'failed'
            try:
                usage_callback(advisor, counts, info['elapsed_ms'], info['status']=='success')
            except Exception:
                pass
