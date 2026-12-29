/* Browser-local conversations. All credentials remain on the server. */
var chatTargets = [], chatSessions = [], chatCurrent = null, chatController = null;
var chatLoaded = false;
var chatAttachments = [], chatLoadVersion = 0;
var chatReadingFiles = false;
var chatMonitorTimer = null;
function chatMonitorReport(sessions, status='open') {
  const ids = sessions.map(s => s?.id).filter(id => typeof id === 'string' && /^[A-Za-z0-9_-]{1,100}$/.test(id));
  if (!ids.length) return;
  api('/api/monitoring/sessions', {method:'POST', body:JSON.stringify({session_ids:ids, status})}).catch(()=>{});
}
function chatMonitorHeartbeat() {
  if (document.hidden) return;
  chatMonitorReport(chatSessions);
}
function chatMode() { return $('chatMode').value; }
function chatNeedsClip(mode) { return ['listen','watch','transcribe'].includes(mode); }
function chatAudioMode(mode=chatMode()) { return ['speak', 'transcribe', 'listen'].includes(mode); }
function chatModeUI() {
  const mode = chatMode(), media = mode === 'image' || mode === 'video';
  $('chatTemplateTools').hidden=!['text','multimodal'].includes(mode);
  chatSkillBadge();
  $('chatUploadLabel').hidden = media || mode === 'speak';
  const upload = $('chatUpload'); upload.dataset.defaultAccept ??= upload.accept;
  upload.multiple = !chatNeedsClip(mode);
  upload.accept = chatNeedsClip(mode) ? (mode === 'watch' ? '.mp4,video/mp4' : '.wav,audio/wav') : upload.dataset.defaultAccept;
  $('chatMediaOptions').hidden = !media;
  $('chatDurationLabel').hidden = mode !== 'video';
  $('chatModeHint').textContent = chatText(mode + 'Hint');
  const sizes = mode === 'image' ? ['', 'auto', '1024x1024', '1536x1024', '1024x1536', '1792x1024', '1024x1792'] : ['', '720x1280', '1280x720', '1024x1792', '1792x1024'];
  $('chatSize').replaceChildren(); sizes.forEach(s => chatOption($('chatSize'), s, s || chatText('defaultOption')));
}
function chatChangeMode() {
  if (chatController) return;
  chatAttachments = []; chatRenderAttachments();
  if (chatSession()) { chatSession().mode = chatMode(); chatSession().selection = {}; }
  chatTargets = []; chatPopulate(); chatModeUI(); loadChat();
}
async function chatAttach(input) {
  await chatAttachFiles(Array.from(input.files || []));
  input.value = '';
}
async function chatAttachFiles(files) {
  if (chatController || chatReadingFiles || (!['text', 'multimodal'].includes(chatMode()) && !chatNeedsClip(chatMode())) || !files.length) return;
  const mode = chatMode(), current = chatCurrent;
  chatReadingFiles = true; chatControls();
  try {
    if (files.length + chatAttachments.length > 8) throw new Error(chatText('attachmentLimits'));
    const attachments = [];
    async function readAttachment(f) {
      if (chatNeedsClip(mode)) {
        const video = mode === 'watch';
        if (files.length !== 1 || chatAttachments.length || !f.size || f.size > 4*1024*1024 || !(video ? /\.mp4$/i : /\.wav$/i).test(f.name)) throw Error(chatText(mode+'Hint'));
        return new Promise((resolve,reject) => {
          const reader = new FileReader(); reader.onerror = () => reject(Error(chatText('attachmentReadError')));
          reader.onload = () => resolve({kind:video?'video':'audio', name:f.name, size:f.size, url:reader.result});
          reader.readAsDataURL(new Blob([f], {type:video?'video/mp4':'audio/wav'}));
        });
      }
      const documentType = /\.(pdf|docx|xlsx)$/i.exec(f.name);
      if (documentType) {
        if (f.size > 4 * 1024 * 1024) throw new Error(chatText('docLimit'));
        const result = await api('/api/chat/documents/' + documentType[1].toLowerCase(), {method:'POST', headers:{'Content-Type':'application/octet-stream'}, body:f});
        if (result.error) throw new Error(f.name + ': ' + (/^doc[A-Z]/.test(result.error) ? chatText(result.error) : result.status === 413 ? chatText('docLimit') : result.error));
        return {name:f.name, size:f.size, text:result.text};
      }
      if (['image/png', 'image/jpeg', 'image/webp'].includes(f.type)) {
        if (f.size > 5 * 1024 * 1024) throw new Error(chatText('attachmentLimits'));
        return new Promise((resolve, reject) => {
          const reader = new FileReader(); reader.onload = () => resolve({name: f.name, size: f.size, url: reader.result}); reader.onerror = () => reject(new Error(chatText('attachmentReadError'))); reader.readAsDataURL(f);
        });
      }
      const allowed = /\.(txt|md|markdown|csv|tsv|json|jsonl|log|xml|yaml|yml|toml|ini|cfg|conf|py|js|jsx|ts|tsx|html|css|scss|java|c|h|cpp|hpp|cs|go|rs|php|rb|sh|sql|vue|svelte)$/i;
      if (!allowed.test(f.name)) throw new Error(chatText('unsupportedAttachment') + ' ' + f.name);
      if (f.size > 1024 * 1024) throw new Error(chatText('attachmentLimits'));
      let text;
      try { text = new TextDecoder('utf-8', {fatal: true}).decode(await f.arrayBuffer()); }
      catch (_) { throw new Error(chatText('attachmentEncoding')); }
      if (text.includes('\u0000') || text.length > 100000) throw new Error(chatText('attachmentLimits'));
      return {name: f.name, size: f.size, text};
    }
    for (const file of files) attachments.push(await readAttachment(file));
    if (mode !== chatMode() || current !== chatCurrent || chatController) return;
    const combined = [...chatAttachments, ...attachments];
    if (combined.filter(a => a.url).length > 4 || combined.filter(a => a.url).reduce((sum, a) => sum + (a.size || 0), 0) > 15 * 1024 * 1024) throw new Error(chatText('attachmentLimits'));
    chatAttachments = combined; chatRenderAttachments();
    if (mode === 'text' && combined.some(a => a.url)) {
      $('chatMode').value = 'multimodal';
      chatSession().mode = 'multimodal'; chatSession().selection = {};
      await loadChat();
      $('chatStatus').textContent = chatText('autoVision');
    } else $('chatStatus').textContent = '';
  } catch (e) { $('chatStatus').textContent = e.message || chatText('attachmentReadError'); }
  finally { chatReadingFiles = false; chatControls(); }
}
function chatPaste(event) {
  const files = Array.from(event.clipboardData?.files || []);
  if (files.length) { event.preventDefault(); chatAttachFiles(files); }
}
function chatDrop(event) {
  event.preventDefault();
  chatAttachFiles(Array.from(event.dataTransfer?.files || []));
}
function chatRenderAttachments() {
  $('chatAttachments').replaceChildren();
  chatAttachments.forEach((a, i) => {
    const item = document.createElement('div'); item.className = 'chat-attachment';
    if (a.url && !a.kind) { const img = document.createElement('img'); img.src = a.url; img.alt = a.name; item.append(img); }
    const details = document.createElement('details'), name = document.createElement('summary'); name.textContent = a.name + ' · ' + Math.ceil((a.size || 0) / 1024) + ' KB'; details.append(name);
    if (typeof a.text === 'string') { const preview = document.createElement('pre'); preview.textContent = a.text.slice(0, 3000); details.append(preview); }
    const remove = document.createElement('button'); remove.type = 'button'; remove.textContent = '×'; remove.className = 'btn'; remove.setAttribute('aria-label', chatText('removeAttachment')); remove.onclick = () => { chatAttachments.splice(i, 1); chatRenderAttachments(); chatControls(); };
    item.append(details, remove); $('chatAttachments').append(item);
  });
}
function chatText(key) { return _('chat.' + key); }
let chatLibrary=[];
async function chatLoadTemplates() {
  const result=await api('/api/prompt-center');
  if(!Array.isArray(result.items)) return;
  chatLibrary=result.items;
  const select=$('chatTemplate'); select.replaceChildren(new Option(_('prompts.choose'),''));
  for(const [label,items] of [[_('prompts.community'),chatLibrary.filter(p=>p.collection==='community')],['Skill',chatLibrary.filter(p=>p.kind==='skill' && p.chat_supported!==false)],[_('prompts.quality'),chatLibrary.filter(p=>p.collection==='quality')],['Prompt',chatLibrary.filter(p=>p.kind==='prompt' && !['quality','community'].includes(p.collection))]]) {
    const group=document.createElement('optgroup'); group.label=label; for(const p of items) group.append(new Option(promptDisplayName(p),p.id)); select.append(group);
  }
  chatSkillBadge();
}
function chatSkillBadge() {
  const id=chatSession()?.skill_id,button=$('chatSkillOff'); button.hidden=!id;
  const p=chatLibrary.find(p=>p.id===id);
  if(id) button.textContent=_('prompts.disable')+(p ? promptDisplayName(p) : id);
}
function chatDisableSkill() { const s=chatSession(); if(s) delete s.skill_id; chatSkillBadge(); chatPersist(); }
function chatChooseTemplate() {
  const select=$('chatTemplate'),p=chatLibrary.find(x=>x.id===select.value); select.value=''; if(!p || !chatSession()) return;
  if(p.kind==='skill'){ chatSession().skill_id=p.id; chatPersist(); chatSkillBadge(); }
  else {const input=$('chatInput'); input.setRangeText(p.body,input.selectionStart,input.selectionEnd,'end'); input.focus();}
}
function chatSession() { return chatSessions.find(s => s.id === chatCurrent); }
let chatRecoveredVideos=[];
async function chatRecoverVideos() {
  if(chatController) return;
  const button=$('chatRecoverVideos'), panel=$('chatVideoRecovery'), select=$('chatVideoRecoveryChoice');
  button.disabled=true; panel.hidden=false; select.replaceChildren(); chatRecoveredVideos=[];
  $('chatVideoRecoveryAdd').disabled=true; $('chatVideoRecoveryStatus').textContent=chatText('loading');
  try {
    const response=await fetch('/api/chat/media/tasks',{cache:'no-store'});
    const result=await response.json();
    if(!response.ok) throw Error(result.error || String(response.status));
    chatRecoveredVideos=Array.isArray(result.items)?result.items:[];
    for(const item of chatRecoveredVideos) {
      const when=item.created_at ? new Date(item.created_at*1000).toLocaleString() : '';
      select.append(new Option([when,item.vendor_name,item.model,item.job_id].filter(Boolean).join(' · '),item.task_ref));
    }
    $('chatVideoRecoveryAdd').disabled=!chatRecoveredVideos.length;
    $('chatVideoRecoveryStatus').textContent=chatRecoveredVideos.length ? '' : chatText('recoveryEmpty');
  } catch(e) { $('chatVideoRecoveryStatus').textContent=e.message; }
  finally { button.disabled=false; }
}
function chatAddRecoveredVideo() {
  if(chatController || !chatSession()) return;
  const item=chatRecoveredVideos.find(row=>row.task_ref===$('chatVideoRecoveryChoice').value);
  if(!item || !/^v1-[a-f0-9]{32}$/.test(item.task_ref)) return;
  if(!chatSession().messages.some(m=>m.task_ref===item.task_ref)) {
    chatSession().messages.push({role:'assistant',content:'',task_ref:item.task_ref,job_id:item.job_id,
      label:[item.vendor_name,item.model,item.job_id].filter(Boolean).join(' · ')});
    chatPersist();
  }
  $('chatVideoRecovery').hidden=true; chatRender();
}
function chatPersist() {
  if (chatStorageBlocked) return;
  try { localStorage.setItem('aiswitch_chat_v2', JSON.stringify(chatSnapshot())); $('chatStorageWarning').textContent = ''; }
  catch (_) { $('chatStorageWarning').textContent = chatText('backupNeeded'); }
}
var chatStorageBlocked = false;
function chatSnapshot() { return {format:'ai-switch-chat',version:2,sessions:chatSessions,current:chatCurrent}; }
function chatCheckHistory(saved) {
  const str = x => typeof x === 'string';
  const rows = (value, check) => value === undefined || (Array.isArray(value) && value.every(check));
  if (!Array.isArray(saved?.sessions) || saved.sessions.length > 40 || new Set(saved.sessions.map(s=>s.id)).size !== saved.sessions.length || !saved.sessions.every(s => s && str(s.id) && Array.isArray(s.messages) && s.messages.every(m => m && ['assistant','user'].includes(m.role) && str(m.content) && rows(m.files,f=>f && str(f.name) && str(f.text)) && rows(m.images,str) && rows(m.assets,a=>a && str(a.url)) && rows(m.fallback,a=>a && typeof a==='object') && rows(m.tools,t=>t && ['call','result'].includes(t.kind) && str(t.value) && str(t.index))))) throw Error(chatText('invalidHistory'));
  return saved;
}
function chatExport() {
  const url = URL.createObjectURL(new Blob([JSON.stringify(chatSnapshot())], {type:'application/json'}));
  const link = document.createElement('a'); link.href = url; link.download = 'ai-switch-chat.json'; link.click(); setTimeout(()=>URL.revokeObjectURL(url),1000);
}
async function chatImport(input) {
  const file = input.files[0]; input.value = ''; if (!file || chatController || chatReadingFiles) return;
  try {
    if (file.size > 32*1024*1024) throw Error(chatText('invalidHistory'));
    const saved = chatCheckHistory(JSON.parse(await file.text()));
    if (chatController || chatReadingFiles || saved.format !== 'ai-switch-chat' || saved.version !== 2 || !saved.sessions.length) throw Error(chatText('invalidHistory'));
    if (!confirm(chatText('replaceHistory'))) return;
    // Commit before replacing the in-memory session: quota failures leave the original intact.
    try { localStorage.setItem('aiswitch_chat_v2', JSON.stringify(saved)); } catch (_) { throw Error(chatText('backupNeeded')); }
    chatStorageBlocked = false; chatSessions = saved.sessions; chatCurrent = chatSessions.find(s=>s.id===saved.current)?.id || chatSessions[0].id;
    chatAttachments = []; chatRenderAttachments(); loadChat();
  } catch (e) { $('chatStorageWarning').textContent = e.message; }
}
function chatRestore() {
  if (chatLoaded) return;
  chatLoaded = true;
  try {
    const latest = localStorage.getItem('aiswitch_chat_v2');
    const raw = latest ?? localStorage.getItem('aiswitch_chat_v1');
    if (raw !== null) {
      const saved = chatCheckHistory(JSON.parse(raw));
      if (latest !== null && (saved.version !== 2 || saved.format !== 'ai-switch-chat')) throw Error(chatText('invalidHistory'));
      chatSessions = saved.sessions; chatCurrent = chatSessions.find(s=>s.id===saved.current)?.id || chatSessions[0]?.id;
    }
  } catch (_) { chatStorageBlocked = true; $('chatStorageWarning').textContent = chatText('historyUnreadable'); }
  if (!chatSession()) chatNew();
}
function chatNew() {
  if (chatController) return;
  if (chatSessions.length >= 40) { $('chatStorageWarning').textContent = chatText('sessionLimit'); return; }
  chatAttachments = []; chatRenderAttachments();
  const prior = chatSession();
  const s = {id: 'c' + Date.now() + Math.random().toString(36).slice(2), messages: [], mode: chatMode(), selection: prior && prior.selection};
  chatSessions.unshift(s); chatCurrent = s.id;
  chatSkillBadge(); chatRender(); chatPopulate(); chatPersist(); chatMonitorReport([s]);
}
function chatOpen(id) {
  if (chatController) return;
  chatCurrent = id; chatAttachments = []; chatRenderAttachments(); $('chatStatus').textContent = ''; chatRender(); chatPersist(); loadChat();
}
function chatDelete(id) {
  if (chatController || !confirm(chatText('deleteConfirm'))) return;
  chatMonitorReport([chatSessions.find(s=>s.id===id)], 'closed');
  chatSessions = chatSessions.filter(s => s.id !== id);
  if (chatCurrent === id) chatCurrent = chatSessions[0]?.id;
  if (!chatSession()) chatNew();
  chatRender(); chatPersist(); loadChat();
}
function chatOption(select, value, label) { const o = document.createElement('option'); o.value = value; o.textContent = label; select.append(o); }
const chatProtocolNames = {openai_chat:'Chat Completions', openai_responses:'Responses', anthropic_messages:'Anthropic Messages', gemini_generate:'Gemini Generate', openai_images:'Images', openai_videos:'Videos'};
function chatFilteredTargets() {
  const ep=$('chatProtocolFilter').value;
  if (!ep) return chatTargets;
  return chatTargets.map(t=>({...t,models:t.models.filter(m=>m.endpoints.includes(ep))})).filter(t=>t.models.length);
}
function chatChangeFilter() { chatPopulate(true); }
function chatTarget() { return chatFilteredTargets().find(t => (t.target_id || t.vendor_id + ':' + t.key_id) === $('chatKey').value); }
var chatKeyIndex = -1;
function chatOpenKeys() {
  $('chatKeySearch').value = '';
  chatFilterKeys();
}
function chatCloseKeys() {
  $('chatKeyOptions').hidden = true;
  $('chatKeySearch').setAttribute('aria-expanded', 'false');
  $('chatKeySearch').removeAttribute('aria-activedescendant');
  $('chatKeySearch').value = $('chatKey').selectedOptions[0]?.textContent || '';
  $('chatKeyMatches').textContent = '';
}
function chatKeyDown(event) {
  if (event.key === 'Escape') { chatCloseKeys(); return; }
  if (!['ArrowDown', 'ArrowUp', 'Enter'].includes(event.key)) return;
  event.preventDefault();
  if ($('chatKeyOptions').hidden) chatOpenKeys();
  const options = Array.from($('chatKeyOptions').querySelectorAll('[role="option"]'));
  if (!options.length) return;
  if (event.key === 'Enter') { if (chatKeyIndex >= 0) options[chatKeyIndex].click(); return; }
  chatKeyIndex = (chatKeyIndex + (event.key === 'ArrowDown' ? 1 : -1) + options.length) % options.length;
  options.forEach((o, i) => o.classList.toggle('is-highlighted', i === chatKeyIndex));
  $('chatKeySearch').setAttribute('aria-activedescendant', options[chatKeyIndex].id);
  options[chatKeyIndex].scrollIntoView({block: 'nearest'});
}
function chatFilterKeys() {
  const terms = $('chatKeySearch').value.trim().toLocaleLowerCase().split(/\s+/).filter(Boolean);
  const matches = chatFilteredTargets().filter(t => {
    const name = [t.vendor_name, t.key_name, t.target_id || t.vendor_id + ':' + t.key_id].join(' ').toLocaleLowerCase();
    return terms.every(term => name.includes(term));
  });
  const list = $('chatKeyOptions'); list.replaceChildren(); list.hidden = false; chatKeyIndex = -1;
  $('chatKeySearch').setAttribute('aria-expanded', 'true');
  $('chatKeySearch').removeAttribute('aria-activedescendant');
  matches.forEach((t, i) => {
    const option = document.createElement('button'); option.type = 'button'; option.role = 'option'; option.id = 'chat-key-option-' + i;
    option.textContent = t.vendor_name + ' · ' + t.key_name + (t.kind === 'gateway_group' ? ' · ' + chatText('group') : '');
    option.setAttribute('aria-selected', String($('chatKey').value === (t.target_id || t.vendor_id + ':' + t.key_id)));
    option.onmousedown = e => e.preventDefault();
    option.onclick = () => { $('chatKey').value = t.target_id || t.vendor_id + ':' + t.key_id; chatSelectKey(); chatCloseKeys(); };
    list.append(option);
  });
  if (!matches.length) { const empty = document.createElement('div'); empty.textContent = chatText('noKeyMatches'); list.append(empty); }
  $('chatKeyMatches').textContent = '';
}
var chatModelIndex = -1;
function chatModelLabel(model) {
  const label = model.name === model.id ? model.id : model.name + ' · ' + model.id;
  return label + ((['image', 'video'].includes(chatMode()) || chatAudioMode()) && model.configured_only?.length ? ' · ' + chatText('configuredOnly') : '');
}
function chatOpenModels() {
  if ($('chatModelSearch').disabled) return;
  $('chatModelSearch').value = '';
  chatFilterModels();
}
function chatCloseModels() {
  $('chatModelOptions').hidden = true;
  $('chatModelSearch').setAttribute('aria-expanded', 'false');
  $('chatModelSearch').removeAttribute('aria-activedescendant');
  $('chatModelSearch').value = $('chatModel').selectedOptions[0]?.textContent || '';
}
function chatModelDown(event) {
  if (event.isComposing) return;
  if (event.key === 'Escape') { chatCloseModels(); return; }
  if (!['ArrowDown', 'ArrowUp', 'Enter'].includes(event.key)) return;
  event.preventDefault();
  if ($('chatModelOptions').hidden) chatOpenModels();
  const options = Array.from($('chatModelOptions').querySelectorAll('[role="option"]'));
  if (!options.length) return;
  if (event.key === 'Enter') { if (chatModelIndex >= 0) options[chatModelIndex].click(); return; }
  chatModelIndex = chatModelIndex < 0 ? (event.key === 'ArrowDown' ? 0 : options.length - 1)
    : (chatModelIndex + (event.key === 'ArrowDown' ? 1 : -1) + options.length) % options.length;
  options.forEach((o, i) => o.classList.toggle('is-highlighted', i === chatModelIndex));
  $('chatModelSearch').setAttribute('aria-activedescendant', options[chatModelIndex].id);
  options[chatModelIndex].scrollIntoView({block: 'nearest'});
}
function chatFilterModels() {
  const terms = $('chatModelSearch').value.trim().toLocaleLowerCase().split(/\s+/).filter(Boolean);
  const matches = (chatTarget()?.models || []).filter(m => {
    const name = [m.name, m.id].join(' ').toLocaleLowerCase();
    return terms.every(term => name.includes(term));
  });
  const list = $('chatModelOptions'); list.replaceChildren(); list.hidden = false; chatModelIndex = -1;
  $('chatModelSearch').setAttribute('aria-expanded', 'true');
  $('chatModelSearch').removeAttribute('aria-activedescendant');
  matches.forEach((m, i) => {
    const option = document.createElement('button'); option.type = 'button'; option.setAttribute('role', 'option'); option.id = 'chat-model-option-' + i;
    option.textContent = chatModelLabel(m);
    option.setAttribute('aria-selected', String($('chatModel').value === m.id));
    option.onmousedown = e => e.preventDefault();
    option.onclick = () => { if ($('chatModelSearch').disabled) return; $('chatModel').value = m.id; chatSelectModel(); };
    list.append(option);
  });
  if (!matches.length) { const empty = document.createElement('div'); empty.textContent = chatText('noModelMatches'); list.append(empty); }
}
function chatPopulate(filterChanged=false) {
  $('chatKeySearch').value = '';
  $('chatKeyMatches').textContent = '';
  const select = $('chatKey'), saved = chatSession()?.selection || {};
  const filter=$('chatProtocolFilter'), wanted=filterChanged ? filter.value : saved.filter;
  const counts=new Map();
  for (const t of chatTargets) for (const m of t.models) for (const ep of m.endpoints) counts.set(ep,(counts.get(ep)||0)+1);
  filter.replaceChildren(); chatOption(filter,'',chatText('allProtocols'));
  for(const [ep,count] of counts) chatOption(filter,ep,(chatProtocolNames[ep] || ep)+' · '+count);
  const savedTarget=chatTargets.find(t=>(t.target_id || t.vendor_id+':'+t.key_id)===saved.key);
  if (counts.has(wanted) && (filterChanged || !savedTarget || savedTarget.models.some(m=>m.endpoints.includes(wanted)))) filter.value=wanted;
  const targets=chatFilteredTargets();
  select.replaceChildren();
  targets.forEach(t => chatOption(select, t.target_id || t.vendor_id + ':' + t.key_id, t.vendor_name + ' · ' + t.key_name + (t.kind === 'gateway_group' ? ' · ' + chatText('group') : '')));
  if (targets.some(t => (t.target_id || t.vendor_id + ':' + t.key_id) === saved.key)) select.value = saved.key;
  else if (saved.key && !filterChanged) { chatOption(select, saved.key, chatText('unavailable')); select.value = saved.key; }
  const keepModel=!filterChanged || (select.value===saved.key && chatTarget()?.models.some(m=>m.id===saved.model));
  chatSelectKey(keepModel ? saved.model : null, filter.value || saved.endpoint);
  chatCloseKeys();
}
function chatSelectKey(model, endpoint) {
  const select = $('chatModel'); select.replaceChildren();
  (chatTarget()?.models || []).forEach(m => chatOption(select, m.id, chatModelLabel(m)));
  if (model && Array.from(select.options).some(o => o.value === model)) select.value = model;
  else if (model) { chatOption(select, model, model + ' · ' + chatText('unavailable')); select.value = model; }
  chatSelectModel(endpoint);
}
function chatSelectModel(endpoint) {
  const select = $('chatEndpoint'); select.replaceChildren();
  const model = chatTarget()?.models.find(m => m.id === $('chatModel').value);
  (model?.endpoints || []).filter(ep=>!$('chatProtocolFilter').value || ep===$('chatProtocolFilter').value).forEach(ep => chatOption(select, ep, (chatProtocolNames[ep] || ep)+(model.configured_only?.includes(ep)?' · '+chatText('configuredOnly'):'')));
  if (endpoint && Array.from(select.options).some(o => o.value === endpoint)) select.value = endpoint;
  chatSaveSelection(); chatControls();
  chatCloseModels();
  if (chatMode() === 'multimodal' && model) $('chatModeHint').textContent = chatText(model.vision_source === 'gateway' ? 'visionGateway' : model.vision_source === 'metadata' ? 'visionMetadata' : 'visionFamily');
  if (['image', 'video'].includes(chatMode())) $('chatModeHint').textContent = chatText(chatMode() + 'Hint') + ' ' + chatText('mediaAvailability');
  if (chatAudioMode()) $('chatModeHint').textContent = chatText(chatMode() + 'Hint') + ' ' + chatText('audioAvailability');
}
function chatSaveSelection() {
  if (chatSession()) chatSession().selection = {key: $('chatKey').value, model: $('chatModel').value, endpoint: $('chatEndpoint').value, filter:$('chatProtocolFilter').value};
  chatPersist();
}
function chatControls() {
  const busy = !!chatController || chatReadingFiles;
  $('chatTemplate').disabled=busy; $('chatSkillOff').disabled=busy;
  ['chatMode', 'chatUpload', 'chatSize', 'chatDuration', 'chatKeySearch', 'chatKey', 'chatModelSearch', 'chatModel', 'chatProtocolFilter', 'chatEndpoint', 'chatRefresh'].forEach(id => { $(id).disabled = busy; });
  if (busy) chatCloseModels();
  $('chatSend').disabled = busy || !$('chatEndpoint').value || (chatNeedsClip(chatMode()) && chatAttachments.length !== 1);
  $('chatStop').hidden = !chatController;
}
async function loadChat() {
  chatRestore(); chatRender(); chatMonitorHeartbeat();
  if (chatController) return;
  $('chatMode').value = chatSession()?.mode || 'text'; chatModeUI();
  chatLoadTemplates();
  const version = ++chatLoadVersion;
  const saved = {...(chatSession()?.selection || {})};
  chatTargets = []; chatPopulate();
  if (chatSession()) chatSession().selection = saved;
  $('chatStatus').textContent = chatText('loading');
  try {
    const res = await api('/api/chat/targets?mode=' + encodeURIComponent(chatMode()));
    if (version !== chatLoadVersion) return;
    if (res.error) throw new Error(res.error);
    chatTargets = res.targets || []; chatPopulate();
    $('chatStatus').textContent = chatTargets.length ? '' : chatText(chatAudioMode() ? 'noAudioTargets' : ['image', 'video'].includes(chatMode()) ? 'noMediaTargets' : 'noModeTargets');
  } catch (e) { $('chatStatus').textContent = e.message; }
}
function chatRender() {
  const list = $('chatSessions'); list.replaceChildren();
  chatSessions.forEach(s => {
    const row = document.createElement('div'); row.className = 'chat-session';
    const button = document.createElement('button'); button.className = 'chat-session-title';
    button.textContent = s.messages.find(m => m.role === 'user')?.content.slice(0, 45) || chatText('new');
    button.title = button.textContent; button.setAttribute('aria-current', String(s.id === chatCurrent));
    button.onclick = () => chatOpen(s.id);
    const remove = document.createElement('button'); remove.className = 'chat-session-delete'; remove.textContent = '×';
    remove.title = chatText('delete'); remove.setAttribute('aria-label', chatText('delete')); remove.onclick = () => chatDelete(s.id);
    row.append(button, remove); list.append(row);
  });
  const box = $('chatMessages'), nearBottom = box.scrollHeight - box.scrollTop - box.clientHeight < 120;
  box.replaceChildren();
  const messages = chatSession()?.messages || [];
  if (!messages.length) {
    const empty = document.createElement('div'); empty.className = 'chat-welcome';
    const h = document.createElement('h2'); h.textContent = chatText('welcome');
    const p = document.createElement('p'); p.textContent = chatText('hint'); empty.append(h, p); box.append(empty);
  }
  messages.forEach(m => {
    const article = document.createElement('article'); article.className = 'chat-message'; article.dataset.role = m.role;
    const label = document.createElement('div'); label.className = 'chat-message-label'; label.textContent = m.role === 'user' ? chatText('you') : (m.label || 'AI');
    const content = document.createElement('div'); content.className = 'chat-message-content';
    if (m.role === 'assistant') chatFormat(content, m.content); else content.textContent = m.content;
    article.append(label, content);
    for (const t of m.tools || []) {
      const card = document.createElement('details'), title = document.createElement('summary'), pre = document.createElement('pre');
      const matched = t.call_id && m.tools.some(r => r.kind === 'result' && r.call_id === t.call_id);
      const status = t.kind === 'result' ? (t.failed ? 'toolFailed' : 'toolResult') : matched ? 'toolAnswered' : 'toolPending';
      title.textContent = [chatText(status), t.name, t.call_id].filter(Boolean).join(' · '); pre.textContent = t.value;
      card.append(title, pre); article.append(card);
    }
    (m.files || []).forEach(file => {
      const details = document.createElement('details'); details.className = 'chat-file-preview';
      const name = document.createElement('summary'); name.textContent = file.name;
      const preview = document.createElement('pre'); preview.textContent = file.text;
      details.append(name, preview); article.append(details);
    });
    const assets = [...(m.images || []).map(url => ({kind: 'image', url})), ...(m.assets || [])];
    assets.forEach(asset => {
      if (typeof asset.url !== 'string' || !/^(https?:\/\/|data:(image\/(png|jpeg|webp)|audio\/wav|video\/mp4);base64,|\/api\/chat\/media\/content\/)/.test(asset.url)) return;
      const el = document.createElement(['audio','video'].includes(asset.kind) ? asset.kind : 'img');
      el.className = 'chat-asset'; el.src = asset.url;
      const mediaError = document.createElement('div'); mediaError.className = 'chat-message-error'; mediaError.hidden = true;
      el.onerror = () => { mediaError.textContent = chatText('mediaLoadError'); mediaError.hidden = false; el.hidden = true; };
      if (asset.kind === 'video' || asset.kind === 'audio') { el.controls = true; el.preload = 'metadata'; }
      else { el.alt = chatText('image'); el.loading = 'lazy'; el.referrerPolicy = 'no-referrer'; }
      article.append(el, mediaError);
      const link = document.createElement('a'); link.textContent = chatText('openMedia'); link.href = asset.url; link.target = '_blank'; link.rel = 'noopener noreferrer'; link.className = 'btn btn-sm'; article.append(link);
    });
    if (m.error) { const e = document.createElement('div'); e.className = 'chat-message-error'; e.textContent = m.error; article.append(e); }
    if (m.role==='assistant' && /^v1-[a-f0-9]{32}$/.test(m.task_ref || '')) {
      const refresh=document.createElement('button'); refresh.className='btn btn-sm'; refresh.textContent=chatText('videoRefresh');
      refresh.disabled=!!chatController;
      const status=document.createElement('span'); status.textContent=m.video_cancel_requested ? chatText('videoCancelRequested') : m.video_status || '';
      refresh.onclick=async()=>{
        refresh.disabled=true;
        try {
          const response=await fetch('/api/chat/media/tasks/'+m.task_ref+'/status',{method:'POST'});
          const result=await response.json();
          if(!response.ok) throw Error(result.error || String(response.status));
          m.video_status=result.status;
          m.video_cancel_requested=false;
          m.video_cancel_supported=result.cancel_supported===true;
          if(result.assets?.length) { m.assets=result.assets; delete m.error; }
          else if(['failed','cancelled','canceled','error'].includes(result.status)) m.error=result.status;
          chatPersist(); chatRender();
        } catch(e) { status.textContent=e.message; } finally { refresh.disabled=false; }
      };
      article.append(refresh,status);
      if(m.video_cancel_supported && !chatController) {
        const cancel=document.createElement('button'); cancel.className='btn btn-sm'; cancel.textContent=chatText('videoCancel');
        cancel.onclick=async()=>{
          cancel.disabled=true;
          try {
            const response=await fetch('/api/chat/media/tasks/'+m.task_ref+'/cancel',{method:'POST'});
            const result=await response.json();
            if(!response.ok) throw Error(result.error || String(response.status));
            m.video_cancel_requested=true; m.video_cancel_supported=false;
            chatPersist(); chatRender();
          } catch(e) { status.textContent=e.message; cancel.disabled=false; }
        };
        article.append(cancel);
      }
    }
    if (m.requested_model) { const requested = document.createElement('div'); requested.className = 'chat-message-meta'; requested.textContent = chatText('requestedModel') + ': ' + m.requested_model; article.append(requested); }
    if (m.actual_model) { const actual = document.createElement('div'); actual.className = 'chat-message-meta'; actual.textContent = chatText('actualModel') + ': ' + [m.actual_vendor, m.actual_key, m.actual_model].filter(Boolean).join(' · '); article.append(actual); }
    if (Array.isArray(m.fallback) && m.fallback.length) { const fallback = document.createElement('div'); fallback.className = 'chat-message-meta'; fallback.textContent = chatText('fallback') + ': ' + m.fallback.map(a => [a.vendor, a.key, a.model, a.reason].filter(Boolean).join(' · ')).join(' → '); article.append(fallback); }
    if (typeof m.request_id === 'string' && /^[a-f0-9]{32}$/.test(m.request_id)) {
      const detail = document.createElement('a'); detail.className = 'chat-message-meta-link'; detail.href = '/api/gateway/requests/' + m.request_id; detail.textContent = chatText('requestDetails');
      const trace = document.createElement('pre'); trace.className = 'chat-message-meta'; trace.hidden = true;
      detail.onclick = async event => {
        event.preventDefault(); trace.hidden = !trace.hidden;
        if (trace.hidden) return;
        trace.textContent = chatText('loading');
        try { const data = await api('/api/gateway/requests/' + m.request_id); trace.textContent = data.error || JSON.stringify(data, null, 2); }
        catch (error) { trace.textContent = error.message; }
      };
      article.append(detail, trace);
    }
    if (m.content) { const copy = document.createElement('button'); copy.className = 'btn btn-sm'; copy.textContent = chatText('copy'); copy.onclick = () => copyText(m.content); article.append(copy); }
    if (m.role==='assistant' && m.content && !chatController) {
      const html=document.createElement('button'); html.className='btn btn-sm'; html.textContent='↓ HTML';
      html.onclick=()=>chatDownloadFile(chatReplyHTML(m.content),'reply.html'); article.append(html);
      for (const kind of ['docx','pdf']) {
        const button=document.createElement('button'); button.className='btn btn-sm'; button.textContent='↓ '+kind.toUpperCase();
        button.onclick=async () => {
          button.disabled=true;
          try {
            const res=await fetch('/api/chat/export/'+kind,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({text:content.innerText || m.content})});
            if(!res.ok) throw Error((await res.json()).error || String(res.status));
            const url=URL.createObjectURL(await res.blob()); const link=document.createElement('a'); link.href=url; link.download='reply.'+kind; link.click(); setTimeout(()=>URL.revokeObjectURL(url),30000);
          } catch(e) { showToast(e.message,'error'); } finally { button.disabled=false; }
        }; article.append(button);
      }
    }
    box.append(article);
  });
  if (nearBottom) box.scrollTop = box.scrollHeight;
}
function chatStop() { if (chatController) chatController.abort(); }
async function chatSend(event) {
  if (event) event.preventDefault();
  if (chatController || chatReadingFiles) return;
  const input = $('chatInput'), text = input.value.trim() || (chatAttachments.length ? chatText('attachmentPrompt') : ''), target = chatTarget();
  if (!text || !target || !$('chatEndpoint').value) return;
  const session = chatSession();
  // Failed/aborted turns stay visible but are not sent as fabricated context.
  const mode = chatMode(), media = mode === 'image' || mode === 'video';
  if (media && !confirm(chatText('mediaConfirm'))) return;
  if (chatAudioMode(mode) && !confirm(chatText('audioConfirm'))) return;
  const av = chatNeedsClip(mode) || mode === 'speak', draft = chatAttachments, draftText = input.value;
  if (chatNeedsClip(mode) && draft.length !== 1) return;
  const history = media || av ? [] : session.messages.filter(m => !m.error && !m.tools?.length && m.content && (!m.mode || m.mode === mode)).map(m => ({role: m.role, content: m.content, ...(m.files ? {files: m.files} : {}), ...(mode === 'multimodal' && m.images ? {images: m.images} : {})}));
  const message = {role: 'user', content: text, ...(!media ? {files: chatAttachments.filter(a => typeof a.text === 'string').map(a => ({name: a.name, text: a.text}))} : {}), ...(mode === 'multimodal' ? {images: chatAttachments.filter(a => a.url).map(a => a.url)} : {})};
  history.push(message);
  if (history.length > 100) { $('chatStatus').textContent = chatText('tooLong'); return; }
  const body = {model: $('chatModel').value, endpoint: $('chatEndpoint').value, messages: history, mode, size: $('chatSize').value, seconds: $('chatDuration').value, session_id: session.id};
  if (session.skill_id && ['text','multimodal'].includes(mode)) body.skill_id=session.skill_id;
  if (target.kind === 'gateway_group') { body.target_type = 'gateway_group'; body.group_id = target.group_id; }
  else { body.target_type = 'key'; body.vendor_id = target.vendor_id; body.key_id = target.key_id; }
  if (chatNeedsClip(mode)) body.clip = draft[0].url.split(',')[1];
  session.messages.push({...message, mode, ...(chatNeedsClip(mode) ? {assets:draft} : {})});
  chatAttachments = []; chatRenderAttachments();
  const answer = {role: 'assistant', content: '', mode, requested_model: body.model, label: target.vendor_name + ' · ' + target.key_name + ' · ' + body.model};
  session.messages.push(answer); input.value = '';
  chatController = new AbortController(); const controller = chatController;
  let reader, terminal = false, timer;
  const resetTimeout = () => { clearTimeout(timer); timer = setTimeout(() => controller.abort('timeout'), media ? 210000 : 75000); };
  chatControls(); chatRender(); chatPersist(); $('chatStatus').textContent = chatText('waiting');
  try {
    resetTimeout();
    const response = await fetch('/api/chat/stream', {method: 'POST', credentials: 'same-origin', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body), signal: controller.signal});
    if (!response.ok) { const err = await response.json().catch(() => ({})); if(response.status===401) showAuthGate(); throw new Error(err.read_only ? chatText('local403') : err.error || 'HTTP ' + response.status); }
    reader = response.body.getReader(); const decoder = new TextDecoder(); let buffer = '';
    while (true) {
      const chunk = await reader.read(); resetTimeout();
      buffer += decoder.decode(chunk.value || new Uint8Array(), {stream: !chunk.done}).replace(/\r/g, '');
      let end;
      while ((end = buffer.indexOf('\n\n')) >= 0) {
        const frame = buffer.slice(0, end); buffer = buffer.slice(end + 2);
        const type = frame.split('\n').find(l => l.startsWith('event:'))?.slice(6).trim();
        const raw = frame.split('\n').filter(l => l.startsWith('data:')).map(l => l.slice(5).trimStart()).join('\n');
        if (!raw) continue;
        const data = JSON.parse(raw);
        if (['ready', 'done', 'error'].includes(type)) {
          for (const field of ['requested_model', 'actual_vendor', 'actual_key', 'actual_vendor_id', 'actual_key_id', 'actual_model', 'request_id', 'detail_url', 'fallback']) {
            if (data[field] != null) answer[field] = data[field];
          }
        }
        if (type === 'error') throw new Error(['upstream403','agent403','quota403'].includes(data.code) ? chatText(data.code) : data.message);
        if (type === 'ready' && av) $('chatStatus').textContent = chatText('processingAV');
        if (type === 'tool') { chatToolEvent(answer, data); chatRender(); }
        if (type === 'delta') { answer.content += data.text; $('chatStatus').textContent = chatText('generating'); chatRender(); }
        if (type === 'progress') { answer.job_id = data.job_id; if(data.task_ref) answer.task_ref=data.task_ref; answer.video_status=data.status; chatPersist(); $('chatStatus').textContent = chatText('generating') + ' ' + data.status + (data.progress == null ? '' : ' ' + data.progress + '%'); }
        if (type === 'media') { answer.assets = data.assets; chatRender(); }
        if (type === 'done') { terminal = true; $('chatStatus').textContent = (data.duration_ms / 1000).toFixed(1) + 's'; }
      }
      if (chunk.done || terminal) break;
    }
    if (!terminal) throw new Error(chatText('interrupted'));
    if (!answer.content && !answer.assets?.length && !answer.tools?.length) answer.error = chatText('empty');
  } catch (e) {
    if (av) { chatAttachments = draft; chatRenderAttachments(); if (!input.value) input.value = draftText; }
    answer.error = controller.signal.aborted ? chatText(controller.signal.reason === 'timeout' ? 'timeout' : 'stopped') : e.message;
    $('chatStatus').textContent = answer.error;
  } finally {
    clearTimeout(timer); if (reader) await reader.cancel().catch(() => {});
    chatController = null;
    chatControls(); chatRender(); chatPersist();
  }
}

if (!chatMonitorTimer) {
  chatMonitorTimer = setInterval(chatMonitorHeartbeat, 30000);
  document.addEventListener('visibilitychange', chatMonitorHeartbeat);
}
