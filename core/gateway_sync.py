"""Explicit, per-tool gateway configuration. Previews never resolve secrets.

Writes use the existing adapters' parsers/serializers, with file backups and a
field-level journal so returning to direct sync preserves unrelated user edits.
"""
import copy
import json
import os
from pathlib import Path
import tempfile
from urllib.parse import urlsplit

from core.data import load_kv_payload, save_kv_payload

TOOL_PROTOCOLS = {
    'openclaw': ('openai_chat', 'openai_responses', 'anthropic_messages', 'gemini_generate'),
    'opencode': ('openai_chat', 'openai_responses', 'anthropic_messages', 'gemini_generate'),
    'codex-cli': ('openai_responses',),
    'claude-code': ('anthropic_messages',),
    'aider': ('openai_chat',),
    'cline': ('openai_chat',),  # initialized shared provider store v1 only
    'goose': ('openai_chat',),  # explicit, persistent file-secret mode only
    'zcode': ('openai_chat', 'openai_responses', 'anthropic_messages'),
    'antigravity': ('gemini_generate',),
    'qwencode': ('openai_chat', 'openai_responses', 'anthropic_messages', 'gemini_generate'),
    'kimi-code': ('openai_chat', 'openai_responses', 'anthropic_messages', 'gemini_generate'),
    'continue': ('openai_chat', 'anthropic_messages'),
    'hermes': ('openai_chat', 'openai_responses', 'anthropic_messages'),
    'grok-cli': ('openai_chat', 'openai_responses', 'anthropic_messages'),
    'copilot-cli': ('openai_chat', 'openai_responses', 'anthropic_messages'),
    # WorkBuddy Code CLI documents only the OpenAI interface for models.json.
    # The desktop application's separate model UI is intentionally out of scope.
    'workbuddy': ('openai_chat', 'openai_responses'),
}
SINGLE_GROUP_TOOLS = {'codex-cli', 'claude-code', 'aider', 'cline', 'goose', 'zcode', 'antigravity', 'qwencode', 'continue', 'hermes', 'copilot-cli', 'workbuddy'}
PREFIX = 'aiswitch-gateway'
WORKBUDDY_MANAGED_VENDOR = 'AI Switch Gateway'
GOOSE_PROVIDER = 'custom_aiswitch_gateway'
GOOSE_SECRET = 'CUSTOM_AISWITCH_GATEWAY_API_KEY'
ZCODE_RULES = ('config', 'providerConfigRules', 'providerRules')
ZCODE_RULE = ZCODE_RULES + (PREFIX,)
ZCODE_DEFAULT = ('config', 'defaultModelSelection')


def gateway_origin(origin):
    if not isinstance(origin, str) or len(origin) > 500:
        raise ValueError('Invalid gateway origin')
    try:
        parsed = urlsplit(origin)
        valid = (parsed.scheme in ('http', 'https') and parsed.hostname and parsed.port != 0
                 and not parsed.username and not parsed.password and not parsed.query
                 and not parsed.fragment and parsed.path in ('', '/'))
    except ValueError:
        valid = False
    if not valid or any(c.isspace() or ord(c) < 32 for c in origin):
        raise ValueError('Gateway URL must be an HTTP(S) origin without path or credentials')
    return origin.rstrip('/')


def normalize_config(name, raw):
    if not isinstance(raw, dict):
        raise ValueError('gateway_sync must be an object')
    mode = raw.get('mode', 'direct')
    if mode not in ('direct', 'gateway'):
        raise ValueError('Invalid sync mode')
    if mode == 'direct':
        return {'mode': 'direct'}
    if name not in TOOL_PROTOCOLS:
        raise ValueError('Gateway sync is not supported by this tool')
    origin = gateway_origin(raw.get('base_url', 'http://127.0.0.1:8787'))
    if 'model_target' in raw:
        from core.gateway import valid_client_model
        target = raw['model_target']
        if (not isinstance(target, dict) or 'group_ids' in raw or 'default_group_id' in raw
                or not valid_client_model(target.get('model')) or target.get('protocol') not in TOOL_PROTOCOLS[name]
                or not isinstance(target.get('downstream_id'), str) or not 1 <= len(target['downstream_id']) <= 100):
            raise ValueError('Select one downstream key, exact model ID and supported protocol')
        return dict(mode=mode, base_url=origin.rstrip('/'), model_target={k: target[k] for k in ('downstream_id','protocol','model')})
    ids = raw.get('group_ids')
    if (not isinstance(ids, list) or not ids or len(ids) > 100
            or any(not isinstance(i, str) or not i or len(i) > 100 for i in ids)):
        raise ValueError('Select 1–100 gateway groups')
    ids = list(dict.fromkeys(ids))
    default = raw.get('default_group_id', ids[0])
    if default not in ids:
        raise ValueError('Default group must be selected')
    if name in SINGLE_GROUP_TOOLS and len(ids) != 1:
        raise ValueError('This tool requires exactly one gateway group')
    return {'mode': mode, 'base_url': origin.rstrip('/'), 'group_ids': ids, 'default_group_id': default}


def choices(name, *, group_snapshot=None, eligibility=None):
    from core import gateway, downstream
    rows = []
    # Catalogs can render many tools at once. Share only within one preview;
    # actual writes always revalidate live permissions and health via plan().
    if eligibility is None:
        eligibility = {}
    for row in gateway.groups() if group_snapshot is None else group_snapshot:
        if row['protocol'] not in TOOL_PROTOCOLS.get(name, ()) or not row.get('enabled'):
            continue
        model = gateway.exposed_model(row)
        if row['id'] not in eligibility:
            owner = downstream.get_downstream_key(row['downstream_id'])
            eligible = owner and gateway.candidates(owner, model, row['protocol'])[1]
            eligibility[row['id']] = (owner.get('name') or row['downstream_id']) if eligible else None
        owner_name = eligibility[row['id']]
        if owner_name is None:
            continue
        details = {}
        if name == 'kimi-code':
            from core.endpoints import model_capability_record
            # A temporarily unhealthy member can recover without another sync.
            # Include every configured member when declaring a client limit.
            windows = [model_capability_record(gateway.get_vendor(m['vendor_id']),
                       gateway.get_key(m['vendor_id'], m['key_id']), m['model'])['limits']['context_window']['value']
                       for m in row['members']]
            if any(not isinstance(w, (int, float)) or w <= 0 for w in windows):
                continue
            details['context_window'] = int(min(windows))
        rows.append({'id': row['id'], 'name': row['name'], 'client_model': model, 'protocol': row['protocol'],
                     'downstream_id': row['downstream_id'], 'downstream_name': owner_name, **details})
    return rows


def plan(name, raw):
    config = normalize_config(name, raw)
    if config['mode'] == 'direct':
        return dict(config, groups=[])
    if 'model_target' in config:
        row = _single_model(name, config['model_target'])
        selected = [row]
        config['default_group_id'] = row['id']  # tool writers share a common target format
    else:
        available = {r['id']: r for r in choices(name)}
        if any(i not in available for i in config['group_ids']):
            raise ValueError('Selected gateway group is unavailable or incompatible with this tool')
        selected = [available[i] for i in config['group_ids']]
    groups = []
    for item in selected:
        row = dict(item)
        path = '/v1beta' if row['protocol'] == 'gemini_generate' else '/v1'
        # Claude's SDK appends /v1/messages to the origin.
        if name == 'claude-code':
            path = ''
        if name == 'antigravity':
            from core.antigravity_launch import model_entry
            model_entry(config['base_url'], row['client_model'])
            path = ''
        if name == 'copilot-cli' and row['protocol'] == 'anthropic_messages':
            path = ''
        if name in ('qwencode', 'kimi-code') and row['protocol'] == 'gemini_generate':
            path = ''  # Google SDK appends its API version itself.
        if name in ('qwencode', 'kimi-code') and row['protocol'] == 'anthropic_messages':
            path = ''
        row.update(base_url=config['base_url'] + path,
                   credential_ref='downstream:' + row['downstream_id'])
        groups.append(row)
    return dict(config, groups=groups)


def _single_model(name, target):
    from core import downstream, gateway
    owner = downstream.get_downstream_key(target['downstream_id'])
    model, protocol = target['model'], target['protocol']
    group, members = gateway.candidates(owner, model, protocol) if owner else (None, [])
    if group or not any(protocol in m['upstream_protocols'] for m in members):
        raise ValueError('Exact downstream model is unavailable or incompatible with this protocol')
    row = dict(id='single-model', name=model, client_model=model, protocol=protocol,
               downstream_id=target['downstream_id'], downstream_name=owner.get('name') or target['downstream_id'])
    if name == 'kimi-code':
        from core.endpoints import model_capability_record
        windows = [model_capability_record(gateway.get_vendor(str(r['vendor_id'])),
                   gateway.get_key(str(r['vendor_id']),str(r['key_id'])), model)['limits']['context_window']['value']
                   for r in owner.get('routes', []) if model in r.get('models', [])]
        if not windows or any(not isinstance(w, (int,float)) or w <= 0 for w in windows):
            raise ValueError('Kimi Code requires a declared context window for all routes')
        row['context_window'] = int(min(windows))
    return row


def model_suggestions(name, owner_id, query):
    """Bound the selector; a suggestion is not an authorization to save or send."""
    from core import downstream, gateway
    owner = downstream.get_downstream_key(owner_id) if name in TOOL_PROTOCOLS else None
    if not owner or owner.get('enabled') is False:
        return []
    hidden = {gateway.exposed_model(g) for g in gateway.groups() if g['downstream_id'] == owner_id}
    return sorted({m for r in owner.get('routes', []) for m in r.get('models', [])
                   if gateway.valid_client_model(m) and m not in hidden and query.casefold() in m.casefold()})[:100]


def preview(name, config=None):
    from core.data import get_backend_config
    raw = (config if config is not None else get_backend_config(name)).get('gateway_sync') or {'mode': 'direct'}
    try:
        return dict(plan(name, raw), supported=name in TOOL_PROTOCOLS, valid=True)
    except ValueError as exc:
        return {'mode': 'gateway', 'supported': name in TOOL_PROTOCOLS, 'valid': False,
                'error': str(exc), 'groups': []}


def _get(doc, path):
    value = doc
    for part in path:
        if not isinstance(value, dict) or part not in value:
            return {'exists': False}
        value = value[part]
    return {'exists': True, 'value': copy.deepcopy(value)}


def _put(doc, path, state):
    node = doc
    for part in path[:-1]:
        node = node.setdefault(part, {})
        if not isinstance(node, dict):
            raise ValueError('Tool configuration contains an incompatible field')
    if state['exists']:
        node[path[-1]] = copy.deepcopy(state['value'])
    else:
        node.pop(path[-1], None)


def _backup(path):
    path = Path(path)
    if not path.exists():
        return
    fd, target = tempfile.mkstemp(prefix=path.name + '.aiswitch-', suffix='.bak', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as out:
            out.write(path.read_bytes())
    except BaseException:
        os.unlink(target)
        raise


def _documents(adapter):
    """Only the supported tool's declared files; no running-tool API calls."""
    if adapter.name == 'antigravity':
        from core.antigravity_launch import settings_path
        path = settings_path()
        return [(path, lambda: _load_document(path), lambda doc: _write_json(path, doc))]
    if adapter.name == 'opencode':
        path = adapter._config_path
        plain = adapter._config_dir / 'opencode.json'
        if not path.exists() and plain.exists():
            path = plain
        return [(path, adapter._load_config, lambda doc: _write_json(path, doc))]
    if adapter.name == 'codex-cli':
        return [(adapter._config_path, adapter._load_config, adapter._save_config),
                (adapter._auth_path, adapter._load_auth, adapter._save_auth)]
    if adapter.name == 'claude-code':
        return [(adapter._settings_path, adapter._load_settings, adapter._save_settings)]
    if adapter.name == 'qwencode':
        return [(adapter._settings_path, adapter._load_settings,
                 lambda doc: _write_json(adapter._settings_path, doc))]
    if adapter.name == 'aider':
        import yaml
        return [(adapter._config_path, adapter._load_config,
                 lambda doc: _write_text(adapter._config_path, yaml.safe_dump(doc, allow_unicode=True)))]
    if adapter.name == 'kimi-code':
        # Avoid the legacy serializer's additional unprotected .bak copy.
        return [(adapter._config_path, adapter._load,
                 lambda doc: _write_kimi(adapter._config_path, doc))]
    if adapter.name == 'continue':
        import yaml
        path = adapter._config_yaml_path
        return [(path, lambda: _load_document(path),
                  lambda doc: _write_text(path, yaml.safe_dump(doc, allow_unicode=True, sort_keys=False)))]
    if adapter.name == 'hermes':
        import yaml
        config_path = adapter._config_path
        env_path = adapter._env_path
        return [(config_path, lambda: _load_document(config_path),
                 lambda doc: _write_text(config_path, yaml.safe_dump(doc, allow_unicode=True, sort_keys=False))),
                (env_path, lambda: _load_env_document(env_path),
                 lambda doc: _write_env_document(env_path, doc))]
    if adapter.name == 'grok-cli':
        path = adapter._grok_config_path
        return [(path, lambda: _load_document(path), lambda doc: _write_grok(path, doc))]
    if adapter.name == 'copilot-cli':
        settings_path = adapter._settings_path
        providers_path = adapter._providers_path
        return [(settings_path, lambda: _load_document(settings_path),
                 lambda doc: _write_json(settings_path, doc)),
                (providers_path, lambda: _load_document(providers_path),
                 lambda doc: _write_json(providers_path, doc))]
    if adapter.name == 'workbuddy':
        path = adapter._models_path
        return [(path, lambda: _load_document(path),
                  lambda doc: _write_json(path, doc))]
    if adapter.name == 'cline':
        path = adapter._providers_path
        return [(path, lambda: _load_document(path), lambda doc: _write_json(path, doc))]
    if adapter.name == 'zcode':
        path = adapter.personal_provider_path
        if path.name == 'config.json' or path.is_symlink() or path.parent.is_symlink():
            raise ValueError('Expected a regular ZCode personal provider file')
        return [(path, lambda: _load_zcode(path), lambda doc: _write_zcode(path, doc))]
    if adapter.name == 'goose':
        import yaml
        provider = adapter._custom_providers_dir / (GOOSE_PROVIDER + '.json')
        def yaml_file(path):
            return (path, lambda: _load_document(path),
                    lambda doc: _write_text(path, yaml.safe_dump(doc, allow_unicode=True, sort_keys=False)))
        return [(provider, lambda: _load_document(provider), lambda doc: _write_json(provider, doc)),
                yaml_file(adapter._secrets_path), yaml_file(adapter._config_path)]
    if adapter.name == 'openclaw':
        from backends.openclaw import OPENCLAW_CONFIG_PATH, AGENT_AUTH_PATH, AGENT_MODELS_PATH
        return [(OPENCLAW_CONFIG_PATH, adapter._load_openclaw_config, adapter._save_openclaw_config),
                (AGENT_AUTH_PATH, adapter._load_agent_auth, adapter._save_agent_auth),
                (AGENT_MODELS_PATH, adapter._load_agent_models, adapter._save_agent_models)]
    return []


def _write_json(path, doc):
    _write_text(path, json.dumps(doc, ensure_ascii=False, indent=2) + '\n')


def _load_zcode(path):
    """Index rules by stable ID for field-level journaling; preserve list order on disk."""
    try:
        doc = json.loads(path.read_text(encoding='utf-8'))
        if type(doc['schemaVersion']) is not int or doc['schemaVersion'] != 1:
            raise ValueError
        config = doc['config']
        rules = config['providerConfigRules']['providerRules']
        if not isinstance(rules, list):
            raise ValueError
        indexed = {}
        for rule in rules:
            key = rule['providerId']
            if not isinstance(key, str) or not key or key in indexed:
                raise ValueError
            indexed[key] = rule
        for field in ('providerModelRules', 'manualProviderModelRules'):
            models = config['modelConfigRules'][field]
            if not isinstance(models, list) or any(not isinstance(m, dict) or m.get('providerId') == PREFIX for m in models):
                raise ValueError
        config['providerConfigRules']['providerRules'] = indexed
        return doc
    except (ValueError, OSError, KeyError, TypeError) as exc:
        raise ValueError('Expected an initialized ZCode personal provider v1 file without conflicting rules') from exc


def _write_zcode(path, doc):
    tree = copy.deepcopy(doc)
    config = tree['config']['providerConfigRules']
    config['providerRules'] = list(config['providerRules'].values())
    _write_json(path, tree)


def _write_kimi(path, doc):
    from backends.kimi_code import _dump_value, _escape_key
    try:
        import tomllib
    except ImportError:
        import tomli as tomllib
    # Inline tables also preserve empty tables and arbitrary nested user data.
    text = '\n'.join(_escape_key(str(k)) + ' = ' + _dump_value(v) for k, v in doc.items()) + '\n'
    if tomllib.loads(text) != doc:
        raise ValueError('Cannot preserve all Kimi configuration fields')
    _write_text(path, text)


def _write_grok(path, doc):
    """Write official Grok Build TOML and verify the full document roundtrip."""
    from backends.kimi_code import _dump_value, _escape_key
    try:
        import tomllib
    except ImportError:
        import tomli as tomllib

    lines = ['# Managed in part by ai-switch (Grok Build gateway sync).', '']
    nested = {}
    for key, value in doc.items():
        if isinstance(value, dict):
            nested[key] = value
        else:
            lines.append(f'{_escape_key(str(key))} = {_dump_value(value)}')
    if nested and lines[-1] != '':
        lines.append('')
    for name, table in nested.items():
        if not isinstance(table, dict):
            continue
        scalar = {key: value for key, value in table.items() if not isinstance(value, dict)}
        maps = {key: value for key, value in table.items() if isinstance(value, dict)}
        if scalar or not maps:
            lines.append(f'[{_escape_key(str(name))}]')
            for key, value in scalar.items():
                lines.append(f'{_escape_key(str(key))} = {_dump_value(value)}')
            lines.append('')
        for sub_name, sub_table in maps.items():
            if not isinstance(sub_table, dict):
                continue
            header = f'{_escape_key(str(name))}.{_escape_key(str(sub_name))}'
            lines.append(f'[{header}]')
            for key, value in sub_table.items():
                lines.append(f'{_escape_key(str(key))} = {_dump_value(value)}')
            lines.append('')
    text = '\n'.join(lines).rstrip() + '\n'
    if tomllib.loads(text) != doc:
        raise ValueError('Cannot preserve all Grok Build configuration fields')
    _write_text(path, text)


def _write_text(path, text):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=path.name + '.', dir=path.parent)
    try:
        with os.fdopen(fd, 'w') as out:
            out.write(text)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _load_env_document(path):
    import shlex
    path = Path(path)
    if not path.exists():
        return {}
    values = {}
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        key, value = line.split('=', 1)
        try:
            parsed = shlex.split(value, comments=False, posix=True)
            values[key.strip()] = parsed[0] if len(parsed) == 1 else value.strip()
        except ValueError:
            values[key.strip()] = value.strip().strip('"\'')
    return values


def _write_env_document(path, values):
    import json
    _write_text(path, ''.join(f'{key}={json.dumps(str(value), ensure_ascii=False)}\n' for key, value in values.items()))


def _load_document(path, fallback=None):
    path = Path(path)
    if not path.exists():
        return {}
    if path.name == '.env':
        return _load_env_document(path)
    # Do not replace a malformed file with an adapter's empty-default result.
    try:
        if path.suffix in ('.yaml', '.yml'):
            import yaml
            return yaml.safe_load(path.read_text()) or {}
        if path.suffix == '.toml':
            try:
                import tomllib
            except ImportError:
                import tomli as tomllib
            return tomllib.loads(path.read_text())
        import json5
        return json5.loads(path.read_text())
    except Exception as exc:
        raise ValueError('Cannot parse tool configuration: ' + path.name) from exc


def _patches(name, target):
    from core.downstream import get_downstream_key
    by_file = [{} for _ in range(3 if name in ('openclaw', 'goose') else 2 if name in ('codex-cli', 'hermes', 'copilot-cli') else 1)]
    chosen = next(r for r in target['groups'] if r['id'] == target['default_group_id'])
    for row in target['groups']:
        if name == 'antigravity':
            from core.antigravity_launch import model_entry, MODEL_FIELD
            by_file[0][MODEL_FIELD] = model_entry(target['base_url'], row['client_model'])
            continue  # Credential belongs only in the explicitly launched process.
        owner = get_downstream_key(row['downstream_id'], include_secret=True)
        if not owner or not owner.get('api_key') or owner.get('enabled') is False:
            raise ValueError('Gateway downstream credential is unavailable')
        secret = owner['api_key']
        pid = PREFIX + '-' + row['id']
        model = row['client_model']
        protocol = row['protocol']
        if name == 'opencode':
            package = {'openai_chat': 'openai-compatible', 'openai_responses': 'openai-compatible/responses',
                       'anthropic_messages': 'anthropic-compatible', 'gemini_generate': 'google'}[protocol]
            by_file[0][('providers', pid)] = {'name': 'AI Switch · ' + model,
                'package': '@opencode/ai/providers/' + package,
                'settings': {'baseURL': row['base_url'], 'apiKey': secret},
                'models': {model: {'name': model, 'modelID': model}}}
        elif name == 'codex-cli':
            by_file[0][('model_providers', pid)] = {'name': 'AI Switch Gateway', 'base_url': row['base_url'],
                'wire_api': 'responses', 'experimental_bearer_token': secret}
            by_file[0][('model_provider',)] = pid
            by_file[0][('model',)] = model
            by_file[1][('OPENAI_API_KEY',)] = secret
        elif name == 'claude-code':
            by_file[0][('model',)] = model
            for key, value in {'ANTHROPIC_API_KEY': secret, 'ANTHROPIC_AUTH_TOKEN': secret,
                               'ANTHROPIC_BASE_URL': row['base_url'], 'ANTHROPIC_MODEL': model,
                               'ANTHROPIC_DEFAULT_OPUS_MODEL': model, 'ANTHROPIC_DEFAULT_SONNET_MODEL': model,
                               'ANTHROPIC_DEFAULT_HAIKU_MODEL': model}.items():
                by_file[0][('env', key)] = value
        elif name == 'aider':
            by_file[0][('openai-api-key',)] = secret
            by_file[0][('openai-api-base',)] = row['base_url']
            for field in ('model', 'weak-model', 'editor-model'):
                by_file[0][(field,)] = 'openai/' + model
        elif name == 'cline':
            from datetime import datetime, timezone
            by_file[0][('providers', PREFIX)] = {
                'settings': {'provider': PREFIX, 'model': model, 'protocol': 'openai-chat',
                             'client': 'openai-compatible', 'baseUrl': row['base_url'], 'apiKey': secret},
                'tokenSource': 'manual',
                'updatedAt': datetime.now(timezone.utc).isoformat(timespec='milliseconds').replace('+00:00', 'Z'),
            }
            by_file[0][('lastUsedProvider',)] = PREFIX
        elif name == 'goose':
            provider = dict(name=GOOSE_PROVIDER, display_name='AI Switch Gateway', engine='openai',
                            base_url=target['base_url'], base_path='v1/chat/completions', api_key_env=GOOSE_SECRET,
                            models=[{'name': model}], dynamic_models=False, requires_auth=True, supports_streaming=True)
            by_file[0].update({(key,): value for key, value in provider.items()})
            by_file[1][(GOOSE_SECRET,)] = secret
            by_file[2][('providers', GOOSE_PROVIDER)] = dict(enabled=True, model=model, configured=True)
            by_file[2][('active_provider',)] = GOOSE_PROVIDER
        elif name == 'zcode':
            wire = {'openai_chat': 'openai-chat-completions', 'openai_responses': 'openai-responses',
                    'anthropic_messages': 'anthropic-messages'}[protocol]
            by_file[0][ZCODE_RULE] = {'providerId': PREFIX, 'providerName': 'AI Switch Gateway', 'config': {
                'group': 'standard-personal', 'access': {'type': 'api-key', 'apiKey': secret},
                'api': {'type': wire, 'baseUrl': row['base_url']}, 'personalModelIds': [model]}}
            by_file[0][ZCODE_DEFAULT] = {'providerId': PREFIX, 'modelId': model}
        elif name == 'qwencode':
            ptype = {'openai_chat': 'openai', 'openai_responses': 'openai',
                     'anthropic_messages': 'anthropic', 'gemini_generate': 'gemini'}[protocol]
            env_key = 'AI_SWITCH_GATEWAY_KEY'
            entry = {'id': model, 'name': 'AI Switch · ' + model,
                     'envKey': env_key, 'baseUrl': row['base_url']}
            if ptype == 'openai':
                entry['wireApi'] = 'responses' if protocol == 'openai_responses' else 'chat-completions'
            by_file[0][('modelProviders', PREFIX)] = [entry]
            by_file[0][('providerProtocol', PREFIX)] = ptype
            by_file[0][('env', env_key)] = secret
            by_file[0][('security', 'auth', 'selectedType')] = PREFIX
            by_file[0][('model', 'name')] = model
        elif name == 'kimi-code':
            ptype = {'openai_chat': 'openai_legacy', 'openai_responses': 'openai_responses',
                     'anthropic_messages': 'anthropic', 'gemini_generate': 'gemini'}[protocol]
            by_file[0][('providers', pid)] = {'type': ptype, 'api_key': secret, 'base_url': row['base_url']}
            by_file[0][('models', pid)] = {'provider': pid, 'model': model,
                'display_name': 'AI Switch · ' + model, 'max_context_size': row['context_window']}
        elif name == 'continue':
            provider = 'anthropic' if protocol == 'anthropic_messages' else 'openai'
            auth_header = {'x-api-key': secret, 'anthropic-version': '2023-06-01'} if provider == 'anthropic' else {'Authorization': 'Bearer ' + secret}
            by_file[0][('models',)] = [{
                'name': 'AI Switch Gateway · ' + model,
                'provider': provider,
                'model': model,
                'apiBase': row['base_url'],
                'requestOptions': {'headers': auth_header},
                'roles': ['chat', 'edit', 'apply'],
            }]
        elif name == 'hermes':
            api_mode = {'openai_chat': 'chat_completions', 'openai_responses': 'codex_responses',
                        'anthropic_messages': 'anthropic_messages'}[protocol]
            env_key = 'AI_SWITCH_GATEWAY_KEY'
            by_file[0][('model', 'default')] = model
            by_file[0][('model', 'provider')] = 'custom'
            by_file[0][('model', 'base_url')] = row['base_url']
            by_file[0][('model', 'api_mode')] = api_mode
            by_file[0][('model', 'key_env')] = env_key
            by_file[1][(env_key,)] = secret
        elif name == 'grok-cli':
            model_key = pid
            api_backend = {'openai_chat': 'chat_completions',
                           'openai_responses': 'responses',
                           'anthropic_messages': 'messages'}[protocol]
            by_file[0][('model', model_key)] = {
                'model': row['name'],
                'base_url': row['base_url'],
                'name': 'AI Switch Gateway · ' + row['name'],
                'api_key': secret,
                'api_backend': api_backend,
            }
        elif name == 'copilot-cli':
            provider_type = 'anthropic' if protocol == 'anthropic_messages' else 'openai'
            provider = {'name': pid, 'type': provider_type, 'baseUrl': row['base_url'], 'apiKey': secret}
            if protocol == 'openai_responses':
                provider['wireApi'] = 'responses'
            by_file[1][('providers',)] = [provider]
            by_file[1][('models',)] = [{'id': model, 'provider': pid}]
        elif name == 'workbuddy':
            # WorkBuddy Code's official CLI schema requires a complete
            # Chat Completions URL, while Responses uses the base URL.
            url = row['base_url'] + ('/chat/completions' if protocol == 'openai_chat' else '')
            entry = {'id': model, 'name': 'AI Switch Gateway · ' + model,
                     'vendor': WORKBUDDY_MANAGED_VENDOR, 'apiKey': secret, 'url': url,
                     'supportsToolCall': True}
            if protocol == 'openai_responses':
                entry['api'] = 'openai-responses'
            by_file[0][('models',)] = [entry]
            by_file[0][('availableModels',)] = [model]
        else:
            api = {'openai_chat': 'openai-completions', 'openai_responses': 'openai-responses', 'anthropic_messages': 'anthropic-messages',
                   'gemini_generate': 'google-generative-ai'}[protocol]
            entry = {'api': api, 'baseUrl': row['base_url'], 'apiKey': secret,
                     'models': [{'id': model, 'name': model}]}
            by_file[0][('models', 'providers', pid)] = entry
            by_file[0][('auth', 'profiles', pid)] = {'provider': pid, 'mode': 'api_key'}
            by_file[0][('agents', 'defaults', 'models', pid + '/' + model)] = {}
            by_file[1][('version',)] = 1
            by_file[1][('profiles', pid)] = {'type': 'api_key', 'provider': pid, 'key': secret}
            by_file[2][('providers', pid)] = entry
    if name == 'opencode':
        by_file[0][('$schema',)] = 'https://opencode.ai/config.json'
        by_file[0][('model',)] = PREFIX + '-' + chosen['id'] + '/' + chosen['name']
    elif name == 'openclaw':
        by_file[0][('agents', 'defaults', 'model', 'primary')] = PREFIX + '-' + chosen['id'] + '/' + chosen['name']
        by_file[0][('agents', 'defaults', 'model', 'fallbacks')] = []
    elif name == 'kimi-code':
        by_file[0][('default_model',)] = PREFIX + '-' + chosen['id']
    elif name == 'grok-cli':
        by_file[0][('models', 'default')] = PREFIX + '-' + chosen['id']
    elif name == 'copilot-cli':
        by_file[0][('model',)] = PREFIX + '-' + chosen['id'] + '/' + chosen['name']
    return by_file


def apply(adapter, target):
    """Apply gateway fields, or restore only still-owned fields in direct mode.

    The journal is persisted before writes so a partially failed multi-file
    update can be retried or restored. Backups are local and mode 0600.
    """
    name = adapter.name
    journal = load_kv_payload('gateway_tool_sync_' + name, {})
    documents = _documents(adapter)
    if not documents:
        return
    if name == 'goose':
        paths = [d[0] for d in documents]
        if set(journal) - {str(p) for p in paths}:
            raise ValueError('Restore the previous Goose config directory before changing directories')
        if any(p.is_symlink() or p.parent.is_symlink() for p in paths):
            raise ValueError('Goose gateway sync requires regular configuration files')
        if target['mode'] == 'gateway':
            config = _load_document(adapter._config_path)
            if not (isinstance(config, dict) and config.get('GOOSE_DISABLE_KEYRING') is True
                    and isinstance(config.get('providers'), dict) and adapter._secrets_path.is_file()):
                raise ValueError('Goose requires initialized config.yaml with GOOSE_DISABLE_KEYRING: true, providers, and secrets.yaml')
            if any(k in os.environ for k in ('GOOSE_PROVIDER', 'GOOSE_MODEL', GOOSE_SECRET)):
                raise ValueError('Goose environment overrides conflict with gateway configuration')
    desired = _patches(name, target) if target['mode'] == 'gateway' else [{} for _ in documents]
    staged = []
    next_journal = {}
    for (path, load, save), patches in zip(documents, desired):
        if name == 'zcode' and set(journal) - {str(path)}:
            raise ValueError('Restore the previous ZCode personal provider file before changing paths')
        doc = load() if name == 'zcode' else _load_document(path, load)
        if not isinstance(doc, dict):
            raise ValueError('Invalid tool configuration')
        original = copy.deepcopy(doc)
        entries = []
        old = {tuple(e['path']): e for e in journal.get(str(path), [])}
        if name == 'antigravity':
            from core.antigravity_launch import MODEL_FIELD, check_profile
            if set(journal) - {str(path)}:
                raise ValueError('Restore the previous Antigravity profile before switching paths')
            if patches:
                check_profile(doc)
            current = _get(doc, MODEL_FIELD)
            entry = old.get(MODEL_FIELD, {})
            if current['exists'] and current not in [entry.get('last'), *entry.get('pending_previous', [])]:
                raise ValueError('Antigravity gateway model is occupied or manually changed')
        if name == 'zcode':
            current = _get(doc, ZCODE_RULE)
            entry = old.get(ZCODE_RULE, {})
            if current['exists'] and current not in [entry.get('last'), *entry.get('pending_previous', [])]:
                raise ValueError('ZCode gateway provider name is occupied or manually changed')
            selected = _get(doc, ZCODE_DEFAULT).get('value')
            if isinstance(selected, dict) and selected.get('providerId') == PREFIX:
                entry = old.get(ZCODE_DEFAULT, {})
                if _get(doc, ZCODE_DEFAULT) not in [entry.get('last'), *entry.get('pending_previous', [])]:
                    raise ValueError('ZCode gateway selection is occupied or manually changed')
        if name == 'goose':
            is_provider = path == documents[0][0]
            if is_provider and path.exists() and (not old or set(doc) - {f[0] for f in old}):
                raise ValueError('Goose gateway provider file is occupied or manually changed')
            for field in old.keys() | patches.keys():
                # The selector can be changed by the user. All other managed slots
                # are dedicated to AI Switch; do not overwrite or adopt foreign data.
                if field == ('active_provider',):
                    continue
                current = _get(doc, field)
                entry = old.get(field, {})
                known = [entry.get('last'), entry.get('before'), *entry.get('pending_previous', [])]
                if current['exists'] and current not in known:
                    raise ValueError('Goose gateway field is occupied or manually changed')
        if name == 'cline':
            if type(doc.get('version')) is not int or doc['version'] != 1 or not isinstance(doc.get('providers'), dict):
                raise ValueError('Initialize the Cline v1 provider store before syncing')
            field = ('providers', PREFIX)
            current = _get(doc, field)
            owned = old.get(field, {})
            known = [owned.get('last'), *owned.get('pending_previous', [])]
            if current['exists'] and current not in known:
                raise ValueError('Cline gateway provider name is occupied or manually changed')
            if field in patches and current['exists'] and current['value']['settings'] == patches[field]['settings']:
                patches[field]['updatedAt'] = current['value']['updatedAt']
        for field, entry in old.items():
            owned = [entry['last']] + entry.get('pending_previous', [])
            copilot_array = name == 'copilot-cli' and field in (('providers',), ('models',))
            workbuddy_array = name == 'workbuddy' and field in (('models',), ('availableModels',))
            if field not in patches and (_get(doc, field) in owned or copilot_array or workbuddy_array):
                before = entry['before']
                if copilot_array or workbuddy_array:
                    current = doc.get(field[0], [])
                    original = before.get('value', []) if before.get('exists') else []
                    if workbuddy_array:
                        managed = lambda item: isinstance(item, dict) and item.get('vendor') == WORKBUDDY_MANAGED_VENDOR
                    else:
                        managed_key = 'name' if field == ('providers',) else 'provider'
                        managed = lambda item: isinstance(item, dict) and str(item.get(managed_key, '')).startswith(PREFIX + '-')
                    retained = [item for item in current if not (isinstance(item, dict) and
                                managed(item))]
                    if workbuddy_array and field == ('availableModels',):
                        model_entry = old.get(('models',))
                        managed_counts = {}
                        if model_entry:
                            for item in (model_entry.get('last') or {}).get('value', []):
                                if isinstance(item, dict) and item.get('vendor') == WORKBUDDY_MANAGED_VENDOR:
                                    model_id = item.get('id')
                                    managed_counts[model_id] = managed_counts.get(model_id, 0) + 1
                        original_counts = {}
                        if before.get('exists'):
                            for item in before.get('value', []):
                                original_counts[item] = original_counts.get(item, 0) + 1
                        current_counts = {}
                        for item in current:
                            current_counts[item] = current_counts.get(item, 0) + 1
                        remove_counts = {
                            model_id: min(count, max(current_counts.get(model_id, 0) -
                                                     original_counts.get(model_id, 0), 0))
                            for model_id, count in managed_counts.items()
                        }
                        merged = []
                        for item in current:
                            if remove_counts.get(item, 0):
                                remove_counts[item] -= 1
                                continue
                            merged.append(item)
                    elif workbuddy_array:
                        identities = {item.get('id') for item in retained if isinstance(item, dict)}
                        restored_managed = [item for item in original if managed(item)]
                        merged = retained + [item for item in restored_managed
                                              if item.get('id') not in identities]
                    else:
                        identities = {item.get(managed_key) for item in retained if isinstance(item, dict)}
                        restored_managed = [item for item in original if managed(item)]
                        merged = retained + [item for item in restored_managed
                                              if item.get(managed_key) not in identities]
                    _put(doc, field, {'exists': True, 'value': merged} if before.get('exists') or merged
                         else {'exists': False})
                else:
                    _put(doc, field, before)
        for field, value in patches.items():
            if name == 'continue' and field == ('models',):
                current = doc.get('models', [])
                if not isinstance(current, list):
                    raise ValueError('Continue models must be a list')
                retained = [m for m in current if not (isinstance(m, dict) and
                            str(m.get('name', '')).startswith('AI Switch Gateway · '))]
                value = copy.deepcopy(value) + retained
            if name == 'workbuddy' and field == ('models',):
                current = doc.get('models', [])
                if not isinstance(current, list):
                    raise ValueError('WorkBuddy models must be a list')
                retained = [m for m in current if not (isinstance(m, dict) and
                            m.get('vendor') == WORKBUDDY_MANAGED_VENDOR)]
                value = copy.deepcopy(value) + retained
            if name == 'workbuddy' and field == ('availableModels',):
                current = doc.get('availableModels', [])
                if not isinstance(current, list):
                    raise ValueError('WorkBuddy availableModels must be a list')
                managed_ids = {m.get('id') for m in doc.get('models', [])
                               if isinstance(m, dict) and m.get('vendor') == WORKBUDDY_MANAGED_VENDOR}
                value = copy.deepcopy(value) + [mid for mid in current if mid not in managed_ids]
            if name == 'copilot-cli' and field in (('providers',), ('models',)):
                current = doc.get(field[0], [])
                if not isinstance(current, list):
                    raise ValueError('Copilot CLI ' + field[0] + ' must be a list')
                if field == ('providers',):
                    retained = [p for p in current if not (isinstance(p, dict) and
                                str(p.get('name', '')).startswith(PREFIX + '-'))]
                else:
                    retained = [m for m in current if not (isinstance(m, dict) and
                                str(m.get('provider', '')).startswith(PREFIX + '-'))]
                value = copy.deepcopy(value) + retained
            before = old.get(field, {}).get('before', _get(doc, field))
            last = {'exists': True, 'value': value}
            _put(doc, field, last)
            entries.append({'path': list(field), 'before': before, 'last': last})
        if entries:
            next_journal[str(path)] = entries
        staged.append((path, save, doc, doc != original))
    # Keep pending restorations until all files have actually been written.
    pending = copy.deepcopy(journal)
    for path, entries in next_journal.items():
        combined = {tuple(e['path']): e for e in pending.get(path, [])}
        for entry in entries:
            field = tuple(entry['path'])
            previous = combined.get(field)
            replacement = copy.deepcopy(entry)
            if previous:
                replacement['pending_previous'] = [previous['last']] + previous.get('pending_previous', [])
            combined[field] = replacement
        pending[path] = list(combined.values())
    save_kv_payload('gateway_tool_sync_' + name, pending)
    restoring_goose = name == 'goose' and target['mode'] == 'direct'
    for path, save, doc, changed in (reversed(staged) if restoring_goose else staged):
        if changed:
            _backup(path)
            if restoring_goose and path == documents[0][0] and not doc:
                path.unlink()
                continue
            save(doc)
            os.chmod(path, 0o600)
    save_kv_payload('gateway_tool_sync_' + name, next_journal)
    return {'runtime_applied': False, 'runtime_message': 'Gateway config saved; reload the tool or start a new session'}


def reconcile(adapter):
    """Return True when the gateway owns this reconcile, including invalid plans."""
    from core.data import get_backend_config
    config = get_backend_config(adapter.name)
    raw = config.get('gateway_sync') or {'mode': 'direct'}
    journal = load_kv_payload('gateway_tool_sync_' + adapter.name, {})
    if raw.get('mode') == 'direct' and not journal:
        return False
    if config.get('disabled') or not adapter.is_installed():
        return True
    target = plan(adapter.name, raw)
    if target['mode'] == 'gateway':
        result = apply(adapter, target)
        if hasattr(adapter, '_last_runtime_apply'):
            adapter._last_runtime_apply = result
        return True
    if journal:
        apply(adapter, target)
        if adapter.name in ('goose', 'zcode', 'antigravity'):
            return True  # this operation restores the user's original direct slots exactly
    return False
