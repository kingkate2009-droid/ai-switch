import hashlib
import json
from pathlib import Path

import pytest
from core import prompt_center as pc, chat
from test_chat import vendor, body


def test_catalog_contains_original_skills_and_complete_packages():
    rows=[p for p in pc.listing() if p.get('collection')=='github']
    assert len(rows)==78 and all(p['kind']=='skill' and p['original'] for p in rows)
    assert {p['repository'] for p in rows}=={'obra/superpowers','coreyhaines31/marketingskills','anthropics/skills'}
    for p in rows:
        files=pc.package_files(p)
        assert files['SKILL.md'].decode()==p['body']
        assert len(p['revision'])==40 and p['revision'] in p['source'] and p['stars']>50000
        assert any('LICENSE' in name for name in files)
        if p['chat_supported']:
            text=pc.skill_text(p['id'])
            assert text.startswith(p['body']) and len(text)<=150000
            for name,raw in files.items():
                if name.endswith('.md'): assert raw.decode() in text
    assert len([p for p in pc.listing() if p.get('collection')=='quality'])==44


@pytest.mark.parametrize('engine',['claude-code','codex-cli'])
def test_original_install_roundtrip_and_user_edit_conflict(monkeypatch,tmp_path,engine):
    import backends
    monkeypatch.setattr(backends.get(engine),'is_installed',lambda:True)
    monkeypatch.setattr(Path,'home',lambda:tmp_path)
    monkeypatch.setenv('CLAUDE_CONFIG_DIR',str(tmp_path/'.claude'))
    ident='upstream-obra-systematic-debugging'; item=pc.BUILTINS[ident]
    expected=pc.package_files(item)
    assert len(expected)>2
    path=Path(pc.install(ident,engine))
    assert path.name=='SKILL.md' and path.parent.name=='systematic-debugging'
    assert {p.relative_to(path.parent).as_posix():p.read_bytes() for p in path.parent.rglob('*') if p.is_file()}==expected
    assert pc.install(ident,engine)==str(path)
    reference=next(p for p in expected if p!='SKILL.md'); (path.parent/reference).write_text('user edit')
    with pytest.raises(ValueError,match='different content'): pc.install(ident,engine)
    assert (path.parent/reference).read_text()=='user edit' and path.read_bytes()==expected['SKILL.md']


@pytest.mark.parametrize('endpoint',chat.PROTOCOLS)
def test_original_skill_reference_in_actual_payload(vendor,endpoint):
    request=body(endpoint); request['skill_id']='upstream-obra-systematic-debugging'
    _,_,payload,_=chat.prepare(request)
    if endpoint=='openai_chat': content=payload['messages'][0]['content']
    elif endpoint=='openai_responses': content=payload['instructions']
    elif endpoint=='anthropic_messages': content=payload['system']
    else: content=payload['systemInstruction']['parts'][0]['text']
    item=pc.BUILTINS[request['skill_id']]
    assert content.startswith(item['body']) and '--- Reference file:' in content
