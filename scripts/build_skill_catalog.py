"""Vendor pinned upstream Skills verbatim with their full skill directories.

Run explicitly to rebuild the offline catalog. No downloaded code is executed.
"""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import hashlib
from io import BytesIO
import json
from pathlib import Path, PurePosixPath
from urllib.request import urlopen
from zipfile import ZipFile, ZIP_DEFLATED

ROOT = Path(__file__).resolve().parents[1] / 'static/prompt-library'
REPOS = [
    ('obra/superpowers', '22f0b463e7a5e579904dd6211a520321035526f7', 323628, None),
    ('coreyhaines31/marketingskills', '5b2b400eec1e7e1cec76245a715d0b0d4fd2a9c1', 61862, None),
    ('anthropics/skills', 'e4bb5d960d87126ff3b3a8af1a104b7db67560ba', 198431,
     {'algorithmic-art','brand-guidelines','canvas-design','frontend-design','internal-comms',
      'mcp-builder','slack-gif-creator','theme-factory','web-artifacts-builder','webapp-testing'}),
]


def build(repo):
    name, revision, stars, selected = repo
    with urlopen(f'https://codeload.github.com/{name}/zip/{revision}', timeout=60) as r:
        raw = r.read(150 * 1024 * 1024 + 1)
    if len(raw)>150 * 1024 * 1024:
        raise ValueError('Repository archive exceeds size limit')
    archive=ZipFile(BytesIO(raw)); prefix=archive.namelist()[0].split('/')[0]+'/'
    files={p.filename[len(prefix):]:p for p in archive.infolist() if not p.is_dir()}
    out={}
    for path in sorted(files):
        parts=PurePosixPath(path).parts
        if len(parts)!=3 or parts[0]!='skills' or parts[2]!='SKILL.md':
            continue
        slug=parts[1]
        if selected is not None and slug not in selected:
            continue
        skill_dir=f'skills/{slug}/'
        entries={p[len(skill_dir):]:archive.read(info) for p,info in files.items() if p.startswith(skill_dir)}
        license_path=next((p for p in ('LICENSE','LICENSE.txt') if p in files),None)
        license=entries.get('LICENSE.txt') or entries.get('LICENSE')
        if license is None and license_path:
            license=archive.read(files[license_path]); entries['UPSTREAM-LICENSE.txt']=license
        if not license or not (b'MIT License' in license or b'Apache License' in license):
            raise ValueError('Missing reviewed license: '+path)
        ident='upstream-'+name.split('/')[0].lower()+'-'+slug
        dest=ROOT/'packages'/(ident+'.zip'); dest.parent.mkdir(parents=True,exist_ok=True)
        body=entries['SKILL.md'].decode('utf-8')
        # Markdown support files are made available to text-only chat; scripts
        # and other assets remain in the installable package.
        support=[p for p in sorted(entries) if p.endswith('.md') and p!='SKILL.md']
        text_size=len(body)+sum(len(entries[p].decode('utf-8'))+len(p)+50 for p in support)
        source=f'https://github.com/{name}/tree/{revision}/{skill_dir.rstrip("/")}'
        with ZipFile(dest,'w',ZIP_DEFLATED) as z:
            for p,content in sorted(entries.items()):
                if PurePosixPath(p).is_absolute() or '..' in PurePosixPath(p).parts:
                    raise ValueError('Unexpected archive path')
                z.writestr(p,content)
        out[ident]={'kind':'skill','title':slug,'body':body,'collection':'github','source':source,
            'repository':name,'revision':revision,'stars':stars,'stars_checked_at':'2026-11-22',
            'license':'MIT' if b'MIT License' in license else 'Apache-2.0',
            'author':name.split('/')[0],'original':True,'package':dest.name,
            'package_sha256':hashlib.sha256(dest.read_bytes()).hexdigest(),
            'files':{p:hashlib.sha256(c).hexdigest() for p,c in sorted(entries.items())},
            'chat_supported':text_size<=150000,'install_name':slug}
    print(name, len(out), 'original skills', flush=True)
    return out


def main():
    catalog={}
    with ThreadPoolExecutor(max_workers=3) as pool:
        for items in pool.map(build, REPOS): catalog.update(items)
    assert len(catalog)>50
    (ROOT/'catalog.json').write_text(json.dumps(catalog,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
    print('Total:',len(catalog),flush=True)


if __name__=='__main__': main()
