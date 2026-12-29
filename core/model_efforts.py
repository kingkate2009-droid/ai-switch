"""Reasoning controls for direct model sync. Never infer from a display alias."""
import re


# Offline fallback: models.dev/experimental/v2.0/api.json (2026-12-22),
# capabilities.reasoning.effort from the lab's own provider where available,
# otherwise matching catalog entries (e.g. OpenCode, Azure, AMD).
_GROUPS = {
    'low medium high xhigh max': '''
        gpt-6-astra gpt-6-astra-fast gpt-6-cyber gpt-6.1-sol gpt-6.2-sol gpt-6.2-astra gpt-6.3-astra
        gpt-6-astra-healthcare gpt-6.1-sol-healthcare gpt-6.2-sol-healthcare
        gpt-6.2-astra-healthcare gpt-6.3-astra-healthcare
        claude-opus-4-7 claude-opus-4-8 claude-opus-5 claude-opus-5-5 claude-opus-5-6
        claude-sonnet-5 claude-sonnet-5-5 claude-sonnet-5-6 claude-haiku-5-5
        claude-fable-5 claude-fable-5-1 claude-fable-5-2
        minimax-m3.1-flash minimax-m4 minimax-m4-highspeed step-5
    ''',
    'none low medium high xhigh max': '''
        gpt-5.6 gpt-5.6-luna gpt-5.6-sol gpt-5.6-terra gpt-5.6-cyber gpt-6-luna gpt-6-sol
        gpt-6.1-terra gpt-6.1-terra-healthcare gpt-6-luna-healthcare
        gpt-daybreak-red-latest gpt-daybreak-blue-latest
    ''',
    'none low medium high xhigh': '''
        gpt-5.2 gpt-5.3-codex gpt-5.4 gpt-5.4-mini gpt-5.4-nano gpt-5.5 grok-4.3
    ''',
    'low medium high xhigh': '''
        gpt-5.1-codex-max gpt-5.2-codex gpt-5.3-codex-spark gemini-4-neon gemini-4-hydrogen
        grok-4.20-multi-agent-0309 grok-4.5 grok-4.6 grok-4.7
    ''',
    'medium high xhigh': 'gpt-5.2-pro gpt-5.4-pro gpt-5.5-pro',
    'minimal low medium high xhigh': 'gemini-helium',
    'minimal low medium high': '''
        gpt-5 gpt-5-mini gpt-5-nano gemini-3-flash gemini-3-flash-preview gemini-3.1-flash-lite
        gemini-3.5-flash gemini-3.5-flash-lite gemini-3.6-flash gemini-flash-lite-latest
    ''',
    'none low medium high': 'gpt-5.1',
    'low medium high': '''
        o1 o3 o3-mini o4-mini gpt-oss-20b gpt-oss-120b gpt-5-codex gpt-5.1-codex gpt-5.1-codex-mini
        claude-opus-4-5 gemini-3.1-pro gemini-3.1-pro-preview gemini-3.1-pro-preview-customtools
        gemini-3.7-flash gemini-3.8-flash gemini-4-argon gemini-4-carbon gemini-flash-latest
        gemini-pro-latest step-3.7-flash step-5-preview
    ''',
    'low medium high max': 'claude-opus-4-6 claude-sonnet-4-6',
    'low high max': '''
        kimi-k3 kimi-k3.1-pro kimi-k3.1-pro-highspeed k3.1-pro k3.1-pro-highspeed k3.2-flash
        deepseek-flash deepseek-v4-pro deepseek-v4-pro-0813 deepseek-v4-flash deepseek-v4-flash-0731
        deepseek-v4-flash-vision-exp deepseek-v4.1-flash deepseek-v4.1-flash-1017 deepseek-v4.1-flash-1214
        glm-5.3 glm-5.3-flash glm-5.3-fast glm-5.3-flashx glm-5.3-flashx-legal glm-5.4 sensenova-6.9-flash
    ''',
    'none low high max': 'k3 k3-256k kimi-for-coding',
    'high max': 'glm-5.2',
    'low high': 'gemini-3-pro gemini-3-pro-preview step-3.5-flash',
    'high': 'gpt-5-pro',
    'low medium xhigh': 'qwen3.8-max qwen3.8-max-0902 qwen3.8-27b qwen3.8-flash qwen3.8-flash-next',
    'none low medium xhigh': 'qwen3.8-omni-flash',
    'none low high xhigh': 'qwen4-35b-a3b qwen4-max',
}
_EFFORTS = {mid: levels.split() for levels, ids in _GROUPS.items() for mid in ids.split()}
_LEVELS = ('none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max')
_NO_REASONING = set('''gpt-3.5-turbo gpt-4 gpt-4-turbo gpt-4o gpt-4o-mini gpt-4.1 gpt-4.1-mini
    gpt-4.1-nano claude-3-5-haiku claude-3-5-sonnet grok-4.20-0309-non-reasoning'''.split())
_NO_EFFORT = set('''deepseek-r1 deepseek-v3.2 minimax-m2.5 minimax-m2.7 minimax-m2.7-highspeed
    minimax-m3 kimi-k2.6 kimi-k2.7-code kimi-for-coding-highspeed grok-4.20-0309-reasoning
    glm-4.5-flash glm-4.6 glm-4.7 glm-4.7-flash glm-5 glm-5.1'''.split())
_BUDGET_ONLY = {'claude-sonnet-4', 'claude-sonnet-4-5', 'claude-haiku-4-5', 'claude-opus-4',
                'claude-opus-4-1', 'claude-3-7-sonnet'}


def declared_reasoning(entry: dict) -> dict | None:
    """Extract only known controls, never arbitrary upstream settings or headers."""
    caps = entry.get('capabilities')
    caps = caps if isinstance(caps, dict) else {}
    raw = caps.get('reasoning', entry.get('reasoning'))
    spec = raw if isinstance(raw, dict) else {}
    if (raw is False or spec.get('supported') is False or entry.get('supports_reasoning') is False
            or entry.get('thinking_disabled') is True):
        return {'supported': False}
    levels = spec.get('effort')
    # Anthropic's /v1/models reports one support flag per level, separately
    # from thinking (a model may accept a token budget but no named effort).
    effort = caps.get('effort')
    if levels is None and isinstance(effort, dict):
        if effort.get('supported') is False:
            thinking = caps.get('thinking')
            return {'supported': isinstance(thinking, dict) and thinking.get('supported') is True}
        levels = [k for k, v in effort.items() if isinstance(v, dict) and v.get('supported') is True]
    if levels is None:
        levels = next((obj[k] for obj in (entry, caps) for k in (
            'supported_reasoning_efforts', 'reasoning_efforts', 'support_efforts', 'reasoning_effort_levels',
            'supported_efforts', 'supported_reasoning_levels',
        ) if k in obj), None)
    if levels is None and not isinstance(raw, dict):
        # A boolean "can reason" alone doesn't narrow a known model's list.
        return None
    result = {'supported': True}
    if isinstance(levels, list):
        values = (v.get('effort') if isinstance(v, dict) else v for v in levels)
        allowed = {v.strip().lower() for v in values if isinstance(v, str)}
        if valid := [v for v in _LEVELS if v in allowed]:
            result['effort'] = valid
    if spec.get('toggle') is True:
        result['toggle'] = True
    if isinstance(spec.get('budget'), dict) and 'effort' not in result:
        bounds = {k: v for k, v in spec['budget'].items() if k in ('min', 'max')
                  and type(v) is int and 0 <= v <= 2**31 - 1}
        if bounds and bounds.get('min', 0) <= bounds.get('max', 2**31 - 1):
            result['budget'] = bounds
    return result


def model_reasoning(vendor: dict, key: dict, mid: str, inline=None) -> dict | None:
    if vendor.get('thinking_disabled'):
        return {'supported': False}
    metadata = key.get('model_metadata')
    meta = metadata.get(mid) if isinstance(metadata, dict) else None
    discovered = meta.get('_inventory') if isinstance(meta, dict) else None
    for entry in (meta, inline, discovered):
        if isinstance(entry, dict) and (controls := declared_reasoning(entry)):
            return controls

    model = mid.lower().strip().rsplit('/', 1)[-1]
    model = re.sub(r'-(?:20\d\d-\d\d-\d\d|20\d{6})$', '', model)
    model = re.sub(r'^(claude-\w+-\d+)\.(\d+)$', r'\1-\2', model)
    if model in _EFFORTS:
        return {'supported': True, 'effort': list(_EFFORTS[model])}
    if model in _NO_REASONING:
        return {'supported': False}
    if model in _NO_EFFORT:
        return {'supported': True}
    if model in _BUDGET_ONLY:
        return {'supported': True, 'budget': {'min': 1024}}
    if model in ('gemini-2.5-pro', 'gemini-2.5-flash', 'gemini-2.5-flash-lite'):
        minimum, maximum = {'gemini-2.5-pro': (128, 32768), 'gemini-2.5-flash': (0, 24576),
                            'gemini-2.5-flash-lite': (512, 24576)}[model]
        return {'supported': True, 'budget': {'min': minimum, 'max': maximum}}
    return None
