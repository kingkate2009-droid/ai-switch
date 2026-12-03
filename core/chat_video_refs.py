"""Bounded, durable references for chat video tasks and content."""
import hashlib
import json
import re
import time
from urllib.parse import urlsplit
from uuid import uuid4

from core import data

STORE = 'chat_video_content_v1'
RETENTION_SECONDS = 30 * 86400
MAX_REFS = 1000


def binding(vendor, key):
    # Persist only a digest of credentials; a changed destination or credential
    # must never send the new credential to an old saved destination.
    value = [vendor.get('proxy_target') or vendor.get('api_url'), key.get('api_key'),
             data.vendor_headers(vendor)]
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def save(identity, url, vendor, key, *, task_id=None, model=None, adapter='openai', task_url=None):
    target = urlsplit(url)
    base = urlsplit(vendor.get('proxy_target') or vendor.get('api_url') or '')
    if (target.scheme not in ('http', 'https') or target.username or target.password
            or target.netloc != base.netloc or target.scheme != base.scheme
            or len(url) > 4096):
        raise ValueError('Invalid video content destination')
    now = time.time()
    ident = uuid4().hex
    with data.edit_kv_payload(STORE, {}) as refs:
        for old in list(refs):
            if refs[old]['expires_at'] <= now:
                del refs[old]
        if len(refs) >= MAX_REFS:
            raise ValueError('Video content reference storage full')
        refs[ident] = dict(vendor_id=identity['vendor_id'], key_id=identity['key_id'],
                           url=url, binding=binding(vendor, key), created_at=now,
                           expires_at=now+RETENTION_SECONDS)
        if task_id is not None:
            if task_url is not None and task_url != url:
                raise ValueError('Invalid video task destination')
            refs[ident].update(task_id=task_id, task_url=task_url or url.removesuffix('/content'), adapter=adapter)
        if isinstance(model, str):
            refs[ident]['model'] = model[:256]
    return 'v1-' + ident


def lookup(token):
    if not re.fullmatch(r'v1-[a-f0-9]{32}', token):
        return None
    ref = data.load_kv_payload(STORE, {}).get(token[3:])
    return ref if ref and ref['expires_at'] > time.time() else None


def recoverable():
    """Local inventory only; expose no credentials, upstream URLs or digests."""
    vendors = {str(v['id']): v for v in data.get_vendors()}
    items = []
    now = time.time()
    for ident, ref in data.load_kv_payload(STORE, {}).items():
        if not ref.get('task_id') or ref['expires_at'] <= now:
            continue
        vendor = vendors.get(ref['vendor_id'])
        key = next((k for k in (vendor or {}).get('keys', []) if str(k['id']) == ref['key_id']), None)
        if not key or vendor.get('archived') or key.get('enabled') is False or key.get('archived'):
            continue
        if ref['binding'] != binding(vendor, key):
            continue
        items.append(dict(task_ref='v1-'+ident, job_id=ref['task_id'],
                          vendor_name=str(vendor.get('name') or vendor['id'])[:256],
                          model=ref.get('model', ''), created_at=ref.get('created_at'),
                          expires_at=ref['expires_at']))
    return sorted(items, key=lambda item: (item['created_at'] or 0, item['task_ref']), reverse=True)
