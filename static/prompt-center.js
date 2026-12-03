let promptItems = [];
let promptId = '';
function promptDisplayName(p) { return p.title_zh ? p.title_zh+' · '+p.title : p.title; }
async function loadPrompts(id) {
  const data = await api('/api/prompt-center');
  if (data.error) { $('promptStatus').textContent = data.error; return; }
  promptItems = data.items;
  if (id) $('promptSearch').value='';
  if(id) promptSelect(id); else promptShowLibrary();
}
function promptShowLibrary() {
  promptId=''; $('promptLibraryPanel').hidden=false; $('promptEditorPanel').hidden=true; $('promptStatus').textContent=''; promptLibrary();
}
function promptLibrary() {
  const list=$('promptList'), query=$('promptSearch').value.trim().toLocaleLowerCase();
  const filter=$('promptFilter').value;
  const hits=promptItems.filter(p=>(!filter || filter===p.kind || filter===p.collection || (filter==='custom' && !p.builtin)) && [promptDisplayName(p),p.description_zh || '',p.kind,p.body,p.repository || ''].some(s=>s.toLocaleLowerCase().includes(query)));
  list.replaceChildren();
  for(const p of hits) {
    const button=document.createElement('button'), title=document.createElement('strong'), preview=document.createElement('small'), badge=document.createElement('span');
    button.type='button'; button.setAttribute('aria-pressed',String(p.id===promptId));
    title.textContent=promptDisplayName(p); preview.textContent=p.description_zh || p.body.replace(/^---[\s\S]*?---\s*/,'').slice(0,240); badge.textContent=p.original ? p.repository+' · ★ '+Number(p.stars).toLocaleString() : p.collection==='community' ? _('prompts.community')+' · '+p.review_mode : [p.collection==='quality'?_('prompts.quality'):'',p.kind==='skill'?'Skill':'Prompt'].filter(Boolean).join(' · ');
    button.append(title,badge,preview); button.onclick=()=>promptSelect(p.id); list.append(button);
  }
  if (!hits.length) list.textContent=_('prompts.empty');
}
function promptSelect(id) {
  promptId=id || ''; const p=promptItems.find(item=>item.id===promptId);
  $('promptLibraryPanel').hidden=true; $('promptEditorPanel').hidden=false;
  const source=$('promptSource'); source.replaceChildren();
  if(p?.rubric) { const info=document.createElement('p'); info.textContent=p.review_mode+' · '+p.rubric+'（来源核对：'+p.checked_at+'）'; source.append(info); }
  if(p?.description_zh) { const intro=document.createElement('p'); intro.textContent=p.title_zh+'：'+p.description_zh; source.append(intro); }
  if(p?.source){ const link=document.createElement('a'); link.href=p.source; link.target='_blank'; link.rel='noopener noreferrer'; link.textContent=[p.repository || 'GitHub',p.license,p.stars ? '★ '+Number(p.stars).toLocaleString()+' ('+p.stars_checked_at+')' : '',p.adaptation].filter(Boolean).join(' · '); source.append(link); }
  if(p?.original) {
    const info=document.createElement('p'); info.textContent=_('prompts.originalInfo')+' · '+Object.keys(p.files).length+' files'; source.append(info);
    const download=document.createElement('a'); download.href='/static/prompt-library/packages/'+encodeURIComponent(p.package); download.download=p.package; download.textContent=_('prompts.downloadSkill'); source.append(download);
    const files=document.createElement('details'), summary=document.createElement('summary'), text=document.createElement('pre'); summary.textContent=_('prompts.files'); text.textContent=Object.keys(p.files).join('\n'); files.append(summary,text); source.append(files);
  }
  $('promptName').value=p?.title || ''; $('promptBody').value=p?.body || ''; $('promptKind').value=p?.kind || 'prompt';
  $('promptRemove').disabled=!p || p.builtin; $('promptApply').disabled=!p;
  $('promptSave').textContent=_(p?.builtin?'prompts.saveCopy':'modal.save');
  $('promptSave').disabled=!!p?.original; $('promptName').readOnly=!!p?.original; $('promptBody').readOnly=!!p?.original; $('promptKind').disabled=!!p?.original;
  $('promptStatus').textContent='';
  promptLibrary();
}
function promptNew() { promptSelect(''); $('promptName').focus(); }
async function promptSaveItem() {
  const p=promptItems.find(item=>item.id===promptId);
  const editing=p && !p.builtin;
  const response=await api('/api/prompt-center'+(editing?'/'+p.id:''),{method:editing?'PUT':'POST',body:JSON.stringify({title:$('promptName').value,body:$('promptBody').value,kind:$('promptKind').value})});
  if (response.error) $('promptStatus').textContent=response.error; else await loadPrompts(response.id);
}
async function promptDelete() {
  if (!confirm(_('chat.delete')+' · '+$('promptName').value+'?')) return;
  const res=await api('/api/prompt-center/'+promptId,{method:'DELETE'});
  if (res.error) $('promptStatus').textContent=res.error; else await loadPrompts();
}
async function promptInstall() {
  const p=promptItems.find(item=>item.id===promptId);
  if(!p || p.body!==$('promptBody').value || p.title!==$('promptName').value || p.kind!==$('promptKind').value) { $('promptStatus').textContent=_('prompts.saveFirst'); return; }
  const res=await api('/api/prompt-center/'+p.id+'/apply',{method:'POST',body:JSON.stringify({engine:$('promptEngine').value})});
  $('promptStatus').textContent=res.error || res.path;
}
