"""Read-only worksheet for the TraeWork desktop Settings > Models form."""
import argparse
import json

from core import downstream, gateway
from core.gateway_sync import gateway_origin


FORMATS = {
    'openai_chat': ('OpenAI Chat Completions', '/v1/chat/completions'),
    'anthropic_messages': ('Anthropic Messages', '/v1/messages'),
}


def worksheet(origin, downstream_id, model, protocol):
    origin = gateway_origin(origin)
    if protocol not in FORMATS or not gateway.valid_client_model(model):
        raise ValueError('Select a desktop-supported protocol and an exact client model ID')
    owner = downstream.get_downstream_key(downstream_id)
    group, members = gateway.candidates(owner, model, protocol) if owner else (None, [])
    if not members or (not group and not any(protocol in m['upstream_protocols'] for m in members)):
        raise ValueError('No authorized model for this downstream key and protocol')
    api_format, path = FORMATS[protocol]
    return {'api_format': api_format, 'full_url': True, 'request_url': origin + path,
            'model_id': model, 'display_name': 'AI Switch · ' + model,
            'credential_ref': 'downstream:' + str(owner['id'])}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, epilog='Submitting the form in TraeWork makes a verification request.')
    parser.add_argument('--origin', default='http://127.0.0.1:8787')
    parser.add_argument('--downstream-id', required=True, help='Downstream key ID, not its secret')
    parser.add_argument('--model', required=True, help='Exact client alias or authorized model ID')
    parser.add_argument('--protocol', choices=FORMATS, required=True)
    args = parser.parse_args(argv)
    try:
        result = worksheet(args.origin, args.downstream_id, args.model, args.protocol)
    except ValueError as exc:
        parser.exit(2, f'{exc}\n')
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
