"""User templates and explicit installation of Markdown agent skills."""
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import tempfile
from uuid import uuid4
from zipfile import ZipFile

from core import data
from core.paths import resource_root
from core.quality_benchmarks import CASES
from core.community_quality import COMMUNITY_CASES

STORE = 'prompt_center_v1'
ENGINES = ('claude-code', 'codex-cli')
BUILTINS = {
    'summary': {'kind':'prompt', 'title':'文档摘要', 'body':'请总结以下文档的关键结论、支持证据和待确认的问题。'},
    'review': {'kind':'skill', 'title':'代码审查', 'body':'审查给定改动。按严重程度列出问题、影响和验证建议，引用具体文件和行号。'},
}
BUILTINS.update(json.loads((resource_root()/'static/prompt-library/catalog.json').read_text(encoding='utf-8')))
_CHINESE = json.loads((resource_root()/'static/prompt-library/zh-CN.json').read_text(encoding='utf-8'))
for _item in BUILTINS.values():
    if _item.get('original') and _item['title'] in _CHINESE:
        _item['title_zh'], _item['description_zh'] = _CHINESE[_item['title']]
BUILTINS.update({'qa-'+c['id']: dict(kind='prompt', title=c['title'],
                body=c['prompt'], collection='quality', source=c['source'],
                adaptation=c['adaptation'], license=c.get('license', ''),
                source_index=c.get('source_index')) for c in CASES})
BUILTINS.update({'community-'+c['id']: dict(kind='prompt', title=c['title'], body=c['prompt'],
                collection='community', source=c['source'], adaptation=c['adaptation'],
                rubric=c['rubric'], review_mode='人工观察' if c['scorer']=='manual' else '自动评分',
                checked_at=c['checked_at']) for c in COMMUNITY_CASES})


def skill_text(ident):
    if not isinstance(ident,str):
        raise ValueError('Invalid skill')
    item = BUILTINS.get(ident) or data.load_kv_payload(STORE, {}).get('items', {}).get(ident)
    if not item or item['kind'] != 'skill':
        raise ValueError('Skill no longer available; select another skill')
    if item.get('original'):
        if not item.get('chat_supported'):
            raise ValueError('Install this skill in an engine: its reference material exceeds chat limits')
        files = package_files(item)
        text = files['SKILL.md'].decode('utf-8')
        for name, content in sorted(files.items()):
            if name.endswith('.md') and name != 'SKILL.md':
                text += '\n\n--- Reference file: '+name+' ---\n'+content.decode('utf-8')
        return text
    return item['body']


def package_files(item):
    name = item['package']
    if Path(name).name != name:
        raise ValueError('Invalid skill package')
    path = resource_root()/'static/prompt-library/packages'/name
    if hashlib.sha256(path.read_bytes()).hexdigest() != item['package_sha256']:
        raise ValueError('Skill package checksum mismatch')
    with ZipFile(path) as archive:
        files = {}
        for info in archive.infolist():
            p = PurePosixPath(info.filename)
            if p.is_absolute() or '..' in p.parts or '\\' in info.filename or info.filename in files:
                raise ValueError('Invalid skill package path')
            raw=archive.read(info)
            if hashlib.sha256(raw).hexdigest() != item['files'].get(info.filename):
                raise ValueError('Skill file checksum mismatch')
            files[info.filename]=raw
    if set(files)!=set(item['files']):
        raise ValueError('Incomplete skill package')
    return files


def listing():
    custom = data.load_kv_payload(STORE, {}).get('items', {})
    rows = [dict(id=k, builtin=k in BUILTINS, **v) for k, v in {**BUILTINS, **custom}.items()]
    from core.prompt_updates import items
    for ident, item in items().items():
        rows.append(dict(id=ident, builtin=True, external=True,
                         **{k: v for k, v in item.items() if k not in ('expected', 'digest')}))
    return sorted(rows, key=lambda row: (not row.get('original',False), -row.get('stars',0)))


def change(body, ident=None, delete=False):
    if ident and not re.fullmatch('[a-f0-9]{32}', ident):
        raise ValueError('Built-in templates cannot be changed')
    with data.edit_kv_payload(STORE, {}) as store:
        items = store.setdefault('items', {})
        if ident and ident not in items:
            raise KeyError
        if delete:
            del items[ident]
            return ident
        if not isinstance(body, dict) or body.get('kind') not in ('prompt','skill'):
            raise ValueError('Choose prompt or skill')
        item = {'kind':body['kind']}
        for key, limit in [('title',100), ('body',32000)]:
            value = body.get(key)
            if not isinstance(value,str) or not value.strip() or len(value)>limit or '\0' in value:
                raise ValueError('Invalid ' + key)
            item[key] = value.strip()
        if not ident and len(items) >= 300:
            raise ValueError('Template limit reached')
        ident = ident or uuid4().hex
        items[ident] = item
        return ident


def install(ident, engine):
    if engine not in ENGINES:
        raise ValueError('Unsupported skill engine')
    from backends import get as get_backend
    adapter = get_backend(engine)
    if data.get_backend_config(engine).get('disabled') or not adapter or not adapter.is_installed():
        raise ValueError('Engine not installed or sync disabled')
    root = Path(os.environ.get('CLAUDE_CONFIG_DIR') or Path.home()/'.claude') if engine=='claude-code' else Path.home()/'.agents'
    if not root.is_absolute():
        raise ValueError('Expected an absolute engine configuration path')
    with data.edit_kv_payload(STORE, {}) as store:
        item = BUILTINS.get(ident) or store.get('items',{}).get(ident)
        if not item:
            raise KeyError
        slug = item.get('install_name') if item.get('original') else 'aiswitch-' + ident
        if not isinstance(slug,str) or not re.fullmatch('[a-z0-9-]+',slug):
            raise ValueError('Invalid skill directory name')
        dest = root/'skills'/slug/'SKILL.md'
        # macOS system temporary HOME can itself live below /var -> /private/var.
        home = Path.home()
        chain = (dest,*dest.parents)
        if home in dest.parents:
            chain = [p for p in chain if p == home or home in p.parents]
        if any(p.is_symlink() for p in chain):
            raise ValueError('Linked skill locations are not supported')
        if item.get('original'):
            files=package_files(item)
            if dest.parent.exists():
                existing=list(dest.parent.rglob('*'))
                if any(p.is_symlink() for p in existing):
                    raise ValueError('Linked skill locations are not supported')
                paths={p.relative_to(dest.parent).as_posix():p for p in existing if p.is_file()}
                if set(paths)!=set(files) or any(paths[n].read_bytes()!=raw for n,raw in files.items()):
                    raise ValueError('Skill directory exists with different content; user files preserved')
                return str(dest)
            dest.parent.parent.mkdir(parents=True,exist_ok=True)
            staging=Path(tempfile.mkdtemp(prefix='.aiswitch-',dir=dest.parent.parent))
            try:
                for name,raw in files.items():
                    target=staging/name; target.parent.mkdir(parents=True,exist_ok=True); target.write_bytes(raw)
                os.rename(staging,dest.parent)
            finally:
                if staging.exists(): shutil.rmtree(staging)
            store.setdefault('installed_packages',{})[str(dest.parent)]=item['package_sha256']
            return str(dest)
        content = ('---\nname: '+slug+'\ndescription: '+json.dumps(item['title'],ensure_ascii=True)+'\n---\n\n'+item['body']+'\n').encode()
        installed = store.setdefault('installed',{})
        digest = hashlib.sha256(content).hexdigest()
        if dest.exists():
            if (not dest.is_file() or dest.stat().st_size > 200000 or
                    hashlib.sha256(dest.read_bytes()).hexdigest() != installed.get(str(dest))):
                raise ValueError('Skill exists or was edited outside AI Switch')
        elif dest.parent.exists() and any(dest.parent.iterdir()):
            raise ValueError('Skill directory already in use')
        dest.parent.mkdir(mode=0o700, parents=True,exist_ok=True)
        fd,tmp = tempfile.mkstemp(dir=dest.parent)
        try:
            with os.fdopen(fd,'wb') as f:
                f.write(content)
            os.replace(tmp,dest)
        finally:
            Path(tmp).unlink(missing_ok=True)
        installed[str(dest)] = digest
    return str(dest)
