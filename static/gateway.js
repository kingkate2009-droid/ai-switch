/* Model groups and gateway request history. All server labels use textContent. */
var gatewayState = {groups: [], catalog: [], cooldowns: []}, gatewayDraft = null, gatewayPage = 1;
function gwText(key) { return _('smartGateway.' + key); }
function gwStatus(code) {
  const key = 'smartGateway.' + (code === 'timeout' ? 'timedOut' : code);
  const value = _(key);
  return value === key ? gwText('unknown') : value;
}
function gwClient(row) {
  return gwStatus(row.client_source) + (row.client_tool ? ' · ' + row.client_tool : '');
}
function gwNode(tag, text, cls) {
  const node = document.createElement(tag);
  if (text != null) node.textContent = text;
  if (cls) node.className = cls;
  return node;
}
function gwButton(text, action) {
  const b = gwNode('button', text, 'btn btn-sm'); b.type = 'button'; b.onclick = action; return b;
}
function gwAliasPanel(groups) {
  const panel = gwNode('details');
  panel.append(gwNode('summary',gwText('plugins')));
  panel.ontoggle = async () => {
    if (!panel.open) return;
    const data = await api('/api/gateway/alias');
    panel.replaceChildren(panel.firstChild);
    if (data.error) { panel.append(gwNode('p',data.error)); return; }
    const [current, previous] = data.history;
    const describe = r => `v${r.revision} · ${r.alias} → ${r.target} · ${r.downstream_id} / ${r.protocol} · ${gwText(r.enabled?'aliasOn':'disabled')}`;
    if (current) panel.append(gwNode('strong',describe(current)));
    const fields = gwNode('div',null,'gw-fields'); panel.append(fields);
    const name = gwField(fields,gwText('aliasName'),gwNode('input'));
    name.value = current?.alias || '';
    const target = gwField(fields,gwText('budgetGroup'),gwNode('select'));
    for (const g of groups.filter(g=>g.enabled && ['openai_chat','openai_responses','anthropic_messages','gemini_generate'].includes(g.protocol))) {
      target.add(new Option(`${g.downstream_id} / ${g.client_model || g.name} · ${g.protocol}`,g.id));
    }
    if (current) target.value = current.group_id;
    const result = gwNode('p',null,'form-hint'); result.role='status';
    fields.oninput=()=>{ result.textContent=''; };
    async function act(action) {
      const body = {action, revision:current?.revision || 0};
      if (['preview','save'].includes(action)) body.rule={alias:name.value.trim(),group_id:target.value,enabled:false};
      const res = await api('/api/gateway/alias',{method:'POST',body:JSON.stringify(body)});
      if (res.error) result.textContent = res.error;
      else if (action==='preview') result.textContent=`${res.alias} → ${res.target} · ${res.downstream_id} / ${res.protocol}`;
      else panel.ontoggle();
    }
    panel.append(gwButton(gwText('aliasPreview'),()=>act('preview')),gwButton(gwText('aliasSave'),()=>act('save')));
    if (current) panel.append(gwButton(gwText(current.enabled?'aliasDisable':'aliasEnable'),()=>act(current.enabled?'disable':'enable')));
    if (previous) panel.append(gwButton(`${gwText('aliasRollback')} ${describe(previous)}`,()=>act('rollback')));
    panel.append(result);
  };
  return panel;
}
async function loadPluginCenter() {
  const manager = $('pluginManager'), usage = $('pluginUsage');
  const [data, history] = await Promise.all([api('/api/gateway'), api('/api/gateway/plugins/usage')]);
  if (data.error) manager.textContent = data.error;
  else {
    const panel = gwPackagePanel(data.groups, true);
    manager.replaceChildren(panel);
    panel.open = true;
  }
  usage.replaceChildren(gwNode('h3',gwText('usageTitle')));
  if (history.error || !history.items?.length) usage.append(gwNode('p',history.error || gwText('noUsage')));
  for (const row of history.items || []) {
    const line = gwNode('div',null,'scheduled-run');
    line.append(gwNode('strong',`${row.id} · ${row.model}`),
      gwNode('p',`${new Date(row.at).toLocaleString()} · ${gwStatus(row.status)} · ${row.fields.join(', ') || gwText('noDefaults')}`));
    usage.append(line);
  }
}
function gwPackagePanel(groups, center = false) {
  const panel = gwNode('details'); panel.id = center ? 'centerPackages' : 'gwPackages';
  panel.append(gwNode('summary',gwText('packageTitle')));
  panel.ontoggle = async () => {
    if (!panel.open) return;
    const url = '/api/gateway/plugins';
    const state = await api(url);
    panel.replaceChildren(panel.firstChild);
    const status = gwNode('p',state.error,'form-hint'); status.role = 'status'; panel.append(status);
    if (state.error) return;
    async function post(action, params) {
      const result = await api(url,{method:'POST',body:JSON.stringify({action,revision:state.revision,...params})});
      if (result.error) { status.textContent = result.error; return; }
      if (!['inspect','preview'].includes(action)) await panel.ontoggle();
      return result;
    }
    const input = gwNode('textarea'); input.rows = 4; input.maxLength = 4096;
    input.placeholder = '{"name":"example","version":"1.0.0","permissions":["chat.default.temperature"],"defaults":{"temperature":0.4}}';
    gwField(panel,gwText('packageManifest'),input);
    function readManifest() {
      let manifest;
      try { manifest = JSON.parse(input.value); } catch { status.textContent = gwText('packageInvalid'); return; }
      if (!manifest) { status.textContent = gwText('packageInvalid'); return; }
      return manifest;
    }
    panel.append(gwButton(gwText('packageImport'), async () => {
      const manifest = readManifest();
      if (!manifest) return;
      const row = await post('inspect',{manifest});
      if (row && confirm(`${gwText('packageImport')}\n${JSON.stringify(row.manifest,null,2)}\nSHA-256: ${row.sha256}`)) {
        await post('import',{manifest,sha256:row.sha256});
      }
    }));
    const sample = gwNode('input'); sample.placeholder = '{"temperature":0}';
    gwField(panel,gwText('packageSample'),sample);
    const preview = gwNode('p',null,'form-hint'); preview.id=center ? 'centerPreview' : 'gwPluginPreview'; preview.role='status';
    let version = 0;
    input.oninput = sample.oninput = () => { version++; preview.textContent=''; status.textContent=''; };
    panel.append(gwButton(gwText('packagePreview'), async () => {
      const current = ++version;
      preview.textContent = ''; status.textContent = '';
      const manifest = readManifest();
      if (!manifest) return;
      let parameters;
      try { parameters = JSON.parse(sample.value.trim() || '{}'); } catch { status.textContent=gwText('packageInvalid'); return; }
      const row = await post('preview',{manifest,parameters});
      if (row && current === version) preview.textContent = `${row.id} · ${JSON.stringify(row.before)} → ${JSON.stringify(row.after)}`;
    }),preview);
    const packages = Object.values(state.packages);
    if (center) panel.append(gwNode('h3',`${gwText('installed')} (${packages.length})`));
    for (const row of packages) {
      const info = gwNode('p',`${row.id} · ${JSON.stringify(row.manifest.defaults)} · SHA-256: ${row.sha256}`);
      info.style.overflowWrap = 'anywhere'; panel.append(info);
    }
    if (!packages.length) return;
    if (center) panel.append(gwNode('h3',gwText('grants')));
    const shown = new Set();
    for (const g of groups.filter(g=>g.protocol==='openai_chat')) {
      shown.add(g.id);
      const [active, previous] = state.bindings[g.id] || [];
      const model = g.client_model || g.name;
      const title = `${g.downstream_id} / ${model}`;
      const line = gwNode('p', `${title} · ${active?.id || gwText('disabled')} `);
      const select = gwSelect(packages.map(p=>[p.id,p.id]),active?.id || packages[0].id);
      async function bind(action, id) {
        const row = state.packages[id];
        if (!confirm(`${title}\n${JSON.stringify(row.manifest,null,2)}\nSHA-256: ${row.sha256}`)) return;
        await post(action, {group_id:g.id,downstream_id:g.downstream_id,model,id,sha256:row.sha256,permissions:row.manifest.permissions});
      }
      if (g.enabled && !g.allow_fusion) line.append(select,gwButton(gwText('aliasEnable'),()=>bind('enable',select.value)));
      else line.append(gwText('disabled'));
      if (active) line.append(gwButton(gwText('aliasDisable'),()=>post('disable',{group_id:g.id})));
      if (previous && g.enabled && !g.allow_fusion) line.append(gwButton(`${gwText('aliasRollback')} ${previous.id}`,()=>bind('rollback',previous.id)));
      panel.append(line);
    }
    if (center) for (const [id,[grant]] of Object.entries(state.bindings)) {
      if (!grant || shown.has(id)) continue;
      const line = gwNode('p',`${grant.downstream_id} / ${grant.model} · ${grant.id} · ${gwText('disabled')} `);
      line.append(gwButton(gwText('aliasDisable'),()=>post('disable',{group_id:id})));
      panel.append(line);
    }
  };
  return panel;
}
async function loadSmartGateway() {
  const data = await api('/api/gateway');
  const root = $('smartGateway');
  if (data.error) { root.textContent = data.error; return; }
  gatewayState = data;
  root.replaceChildren(gwNode('h3', gwText('title')), gwNode('p', gwText('hint'), 'form-hint'));
  root.append(gwButton(gwText('create'), () => gwEdit()), gwButton(gwText('refresh'), loadSmartGateway));
  const budgets = gwNode('details'); budgets.append(gwNode('summary', gwText('budgetTitle')));
  budgets.append(gwNode('p', `${gwText('budgetReset')}: ${new Date(data.budgets.reset_at*1000).toLocaleString()}`, 'form-hint'));
  for (const [kind,rows] of [['downstream',data.catalog], ['group',data.groups]]) for (const row of rows) {
    const form = gwNode('form', null, 'gw-fields'), draft = {...row.daily_budget};
    const usage = data.budgets.usage[kind+':'+row.id] || {requests:0, micro_usd:0};
    form.append(gwNode('strong', `${gwText(kind === 'group' ? 'budgetGroup' : 'owner')}: ${row.name} · ${usage.requests} / USD ${usage.micro_usd/1e6}`));
    for (const [key,label,step,max] of [['requests','requestLimit',1,1e9], ['usd','usdLimit',0.000001,1e6]]) {
      const input = gwField(form,gwText(label),gwNode('input')); input.type='number'; input.min=0; input.max=max; input.step=step; input.value=draft[key] ?? '';
      input.oninput=()=>{ if (input.value === '') delete draft[key]; else draft[key] = Number(input.value); };
    }
    const save = gwNode('button',gwText('save'),'btn btn-sm'); form.append(save);
    form.onsubmit = async e => { e.preventDefault(); save.disabled=true;
      const url = kind === 'group' ? '/api/gateway/groups/' : '/api/downstream/';
      const res = await api(url+encodeURIComponent(row.id),{method:'PUT',body:JSON.stringify(kind==='group' ? {...row,daily_budget:draft} : {daily_budget:draft,rebuild:false})});
      save.disabled=false; if (res.error) showToast(res.error,'error'); else loadSmartGateway(); };
    budgets.append(form);
  }
  root.append(gwAliasPanel(data.groups), gwPackagePanel(data.groups), budgets);
  const groups = gwNode('div', null, 'profiles-list'); root.append(groups);
  for (const group of data.groups) {
    const row = gwNode('div', null, 'profile-row');
    const owner = data.catalog.find(d => String(d.id) === group.downstream_id);
    const info = gwNode('div', null, 'profile-meta');
    const exposed = group.client_model || group.name;
    info.append(gwNode('strong', group.name + (exposed !== group.name ? ' → ' + exposed : '')), gwNode('div', `${owner?.name || group.downstream_id} · ${group.protocol} · ${gwText(group.strategy)} · ${group.members.length}`, 'form-hint'));
    if (!group.enabled) info.append(gwNode('span', gwText('disabled'), 'badge'));
    if (group.status && !group.status.valid) {
      const invalid = gwNode('div', `${gwText('unavailable')}: ${gwText(group.status.reason) || group.status.reason} (${group.status.missing.length})`, 'form-hint');
      invalid.title = group.status.missing.map(m => `${m.vendor_id}/${m.key_id}/${m.model}: ${m.reason}`).join('\n');
      info.append(invalid);
    }
    const actions = gwNode('div', null, 'profile-actions');
    actions.append(gwButton(gwText('edit'), () => gwEdit(group)), gwButton(gwText('copy'), () => copyText(group.name)), gwButton(gwText('delete'), async () => {
      if (!confirm(gwText('deleteConfirm'))) return;
      const res = await api('/api/gateway/groups/' + encodeURIComponent(group.id), {method: 'DELETE'});
      if (res.error) { showToast(res.error, 'error'); return; }
      loadSmartGateway();
    }));
    row.append(info, actions); groups.append(row);
  }
  if (!data.groups.length) groups.append(gwNode('p', gwText('empty'), 'form-hint'));
  const editor = gwNode('div'); editor.id = 'gwEditor'; root.append(editor);
  const cooldown = gwNode('details'); cooldown.append(gwNode('summary', gwText('cooldowns') + ' (' + data.cooldowns.length + ')'));
  for (const c of data.cooldowns) cooldown.append(gwNode('p', `${c.vendor_id} / ${c.key_id} · ${c.model} · ${gwStatus(c.reason)} · ${new Date(c.until * 1000).toLocaleString()}`, 'form-hint'));
  const live = gwNode('div');
  const refreshLive = gwButton(gwText('refresh'), () => gwLiveRequests(live, refreshLive));
  const metrics = gwNode('details'), metricRows = gwNode('div');
  metrics.append(gwNode('summary', gwText('metrics')), metricRows);
  metrics.ontoggle = () => { if (metrics.open) gwMetrics(metricRows); };
  root.append(cooldown, metrics, gwNode('h3', gwText('activeRequests')), refreshLive, live, gwNode('h3', gwText('requests')));
  gwLiveRequests(live, refreshLive);
  const filter = gwNode('div', null, 'gw-fields');
  const search = gwNode('input'); search.id = 'gwRequestSearch'; search.placeholder = gwText('searchRequests'); search.setAttribute('aria-label', gwText('searchRequests'));
  const status = gwNode('select'); status.id = 'gwRequestStatus'; status.setAttribute('aria-label', gwText('status'));
  for (const value of ['', 'success', 'failed', 'timeout', 'truncated', 'interrupted', 'cancelled']) { const o = gwNode('option', value ? gwText(value === 'timeout' ? 'timedOut' : value) : gwText('all')); o.value = value; status.append(o); }
  filter.append(search, status, gwButton(gwText('search'), () => { gatewayPage = 1; gwRequests(); }));
  search.onkeydown = e => { if (e.key === 'Enter') { gatewayPage = 1; gwRequests(); } };
  root.append(filter);
  const requests = gwNode('div'); requests.id = 'gwRequests'; root.append(requests);
  await gwRequests();
}
function gwField(parent, text, control) {
  const label = gwNode('label', text); label.append(control); parent.append(label); return control;
}
function gwSelect(values, selected) {
  const s = gwNode('select');
  for (const [value, text] of values) { const o = gwNode('option', text); o.value = value; s.append(o); }
  s.value = selected; return s;
}
function gwEdit(group) {
  gatewayDraft = group ? JSON.parse(JSON.stringify(group)) : {name: '', client_model: '', downstream_id: String(gatewayState.catalog[0]?.id || ''), protocol: 'openai_chat', strategy: 'priority', members: [], max_attempts: 3, timeout_seconds: 60, enabled: true};
  const box = $('gwEditor'); box.replaceChildren(); box.className = 'gw-editor';
  const form = gwNode('form'); box.append(form);
  const fields = gwNode('div', null, 'gw-fields'); form.append(fields);
  const name = gwField(fields, gwText('name'), gwNode('input')); name.value = gatewayDraft.name; name.required = true; name.pattern = '[a-zA-Z0-9][a-zA-Z0-9_.-]{0,79}'; name.oninput = () => { const previous = gatewayDraft.name; gatewayDraft.name = name.value; if (!gatewayDraft.client_model || gatewayDraft.client_model === previous) { gatewayDraft.client_model = name.value; clientModel.value = name.value; clientModel.placeholder = name.value; } };
  const clientModel = gwField(fields, gwText('clientModel'), gwNode('input')); clientModel.value = gatewayDraft.client_model || gatewayDraft.name || ''; clientModel.placeholder = gatewayDraft.name || ''; clientModel.required = true; clientModel.pattern = '[A-Za-z0-9][A-Za-z0-9._:/-]{0,199}'; clientModel.oninput = () => gatewayDraft.client_model = clientModel.value;
  const owner = gwField(fields, gwText('owner'), gwSelect(gatewayState.catalog.map(d => [String(d.id), d.name]), gatewayDraft.downstream_id));
  owner.onchange = () => { gatewayDraft.downstream_id = owner.value; gatewayDraft.members = []; gwRenderMembers(); };
  const protocol = gwField(fields, gwText('protocol'), gwSelect(['openai_chat','openai_responses','anthropic_messages','gemini_generate','openai_images','openai_videos','openai_audio'].map(p => [p,p]), gatewayDraft.protocol));
  protocol.onchange = () => { gatewayDraft.protocol = protocol.value; gatewayDraft.members = []; gwRenderMembers(); };
  const strategy = gwField(fields, gwText('strategy'), gwSelect(['priority','round_robin','sticky','low_latency','low_cost','quality','weighted','ai_advisor','intent'].map(s => [s,gwText(s)]), gatewayDraft.strategy));
  const cap = gwField(fields, gwText('intentCap'), gwNode('input'));
  cap.type = 'number'; cap.min = 0; cap.max = 1000000; cap.step = '0.000001'; cap.required = true;
  cap.value = gatewayDraft.intent_usd ?? '';
  cap.oninput = () => gatewayDraft.intent_usd = cap.valueAsNumber;
  const showCap = () => {
    cap.disabled = strategy.value !== 'intent';
    cap.parentElement.style.display = cap.disabled ? 'none' : '';
  };
  showCap();
  strategy.onchange = () => { gatewayDraft.strategy = strategy.value; showCap(); gwRenderMembers(); };
  for (const [key, label, min, max] of [['max_attempts','attempts',1,8],['timeout_seconds','timeout',5,180]]) {
    const input = gwField(fields, gwText(label), gwNode('input')); input.type = 'number'; input.min = min; input.max = max; input.required = true; input.value = gatewayDraft[key]; input.oninput = () => gatewayDraft[key] = Number(input.value);
  }
  const enabled = gwField(fields, gwText('enabled'), gwNode('input')); enabled.type = 'checkbox'; enabled.checked = gatewayDraft.enabled; enabled.onchange = () => gatewayDraft.enabled = enabled.checked;
  const compact = gwField(fields, gwText('compressToolResults'), gwNode('input')); compact.type = 'checkbox'; compact.checked = gatewayDraft.compress_tool_results === true; compact.onchange = () => gatewayDraft.compress_tool_results = compact.checked;
  const mask = gwField(fields, gwText('maskContacts'), gwNode('input'));
  mask.type = 'checkbox'; mask.checked = gatewayDraft.mask_contacts === true;
  mask.onchange = () => gatewayDraft.mask_contacts = mask.checked;
  const fusion = gwField(fields, gwText('allowFusion'), gwNode('input')); fusion.type = 'checkbox'; fusion.checked = gatewayDraft.allow_fusion === true; fusion.onchange = () => gatewayDraft.allow_fusion = fusion.checked;
  form.append(gwNode('p', gwText('stickyHint'), 'form-hint'));
  const search = gwNode('input'); search.id = 'gwMemberSearch'; search.placeholder = gwText('searchMembers'); search.setAttribute('aria-label', gwText('searchMembers')); search.oninput = gwRenderMembers; form.append(search);
  const members = gwNode('div'); members.id = 'gwMembers'; form.append(members);
  const save = gwNode('button', gwText('save'), 'btn btn-primary'); save.type = 'submit';
  form.append(save, gwButton(gwText('cancel'), () => { gatewayDraft = null; box.replaceChildren(); box.className = ''; }));
  form.onsubmit = async e => {
    e.preventDefault(); save.disabled = true;
    const res = await api('/api/gateway/groups' + (gatewayDraft.id ? '/' + gatewayDraft.id : ''), {method: gatewayDraft.id ? 'PUT' : 'POST', body: JSON.stringify(gatewayDraft)});
    save.disabled = false;
    if (res.error) { showToast(res.error, 'error'); return; }
    gatewayDraft = null; loadSmartGateway();
  };
  gwRenderMembers(); name.focus();
}
function gwRenderMembers() {
  const draft = gatewayDraft, box = $('gwMembers'); box.replaceChildren();
  const available = gatewayState.catalog.find(d => String(d.id) === draft.downstream_id)?.members || [];
  const same = (a,b) => a.vendor_id === b.vendor_id && a.key_id === b.key_id && a.model === b.model;
  const label = m => { const source = available.find(a => same(a,m)) || m; return `${source.vendor_name || m.vendor_id} · ${source.key_name || m.key_id} · ${m.model} · ${(source.protocols || []).join(', ')}`; };
  draft.members.forEach((m,i) => {
    const row = gwNode('div', null, 'gw-member'); row.append(gwNode('span', (i+1) + '. ' + label(m)));
    if (draft.protocol === 'openai_videos') {
      const cancel = gwField(row, gwText('videoCancel'), gwNode('input')); cancel.type='checkbox'; cancel.checked = m.video_cancel === true; cancel.onchange = () => m.video_cancel=cancel.checked;
    }
    if (draft.strategy === 'ai_advisor') {
      const radio = gwField(row, gwText('advisorMember'), gwNode('input')); radio.type = 'radio'; radio.name = 'advisor'; radio.checked = m.advisor === true;
      radio.onchange = () => { draft.members.forEach(other => delete other.advisor); m.advisor = true; };
    }
    if (draft.strategy === 'intent') {
      const intent = gwField(row, gwText('intent'), gwSelect(['general','code','summary','translate'].map(s => [s,gwText('intent_'+s)]), m.intent || 'general'));
      intent.onchange = () => m.intent = intent.value;
    }
    for (const [key, min, max] of [['weight',1,100], ['max_concurrent',0,256]]) {
      const input = gwField(row, gwText(key), gwNode('input'));
      input.type = 'number'; input.min = min; input.max = max; input.required = true; input.value = m[key] ?? min;
      input.oninput = () => { m[key] = Number(input.value); };
    }
    const up = gwButton('↑', () => { [draft.members[i-1],draft.members[i]] = [draft.members[i],draft.members[i-1]]; gwRenderMembers(); }); up.disabled = i === 0; up.setAttribute('aria-label', gwText('up'));
    const down = gwButton('↓', () => { [draft.members[i+1],draft.members[i]] = [draft.members[i],draft.members[i+1]]; gwRenderMembers(); }); down.disabled = i === draft.members.length-1; down.setAttribute('aria-label', gwText('down'));
    row.append(up, down, gwButton(gwText('remove'), () => { draft.members.splice(i,1); gwRenderMembers(); })); box.append(row);
  });
  const list = gwNode('div', null, 'gw-options'); box.append(list);
  const terms = $('gwMemberSearch').value.toLowerCase().trim().split(/\s+/).filter(Boolean);
  const media = ['openai_images','openai_videos','openai_audio'];
  const matches = available.filter(m => (media.includes(draft.protocol) ? m.protocols.includes(draft.protocol) : m.protocols.some(p=>!media.includes(p))) && !draft.members.some(a => same(a,m)) && terms.every(t => label(m).toLowerCase().includes(t)));
  for (const m of matches.slice(0,100)) list.append(gwButton('+ ' + label(m), () => {
    if (draft.members.length >= 32) return;
    draft.members.push({vendor_id:m.vendor_id,key_id:m.key_id,model:m.model}); gwRenderMembers();
  }));
  if (!matches.length) list.append(gwNode('p', gwText('noMembers'), 'form-hint'));
  if (matches.length > 100) list.append(gwNode('p', gwText('narrowSearch'), 'form-hint'));
}
async function gwMetrics(box) {
  const res = await api('/api/gateway/metrics');
  box.replaceChildren();
  if (res.error) { box.textContent = res.error; return; }
  box.append(gwNode('p', `${gwText('metricsWindow')}: ${res.requests} / ${res.window_limit} · ${gwText('metricsDirect')}: ${res.direct_requests} · ${gwText('metricsLegacy')}: ${res.unattributed_requests}`, 'form-hint'));
  for (const [key, rows] of [['metricsGroups', res.groups], ['metricsVendors', res.vendors]]) {
    box.append(gwNode('strong', gwText(key)));
    if (!rows.length) box.append(gwNode('p', '—'));
    for (const row of rows) {
      box.append(gwNode('p', `${row.name} (${row.id}) · ${gwText('success')}: ${row.successes}/${row.samples} (${row.success_pct}%) · ${gwText('metricsFallback')}: ${row.fallbacks}/${row.samples} (${row.fallback_pct}%) · P50/P95: ${row.p50_ms ?? '—'}/${row.p95_ms ?? '—'} ms (n=${row.latency_samples})`, 'form-hint'));
    }
  }
}
async function gwLiveRequests(box, button) {
  button.disabled = true;
  try {
    const res = await api('/api/gateway/requests/active');
    box.replaceChildren();
    if (res.error) { box.textContent = res.error; return; }
    box.append(gwNode('p', `${gwText('activeCount')}: ${res.total}`, 'form-hint'));
    for (const r of res.items) {
      const m = r.member;
      box.append(gwNode('p', `${r.id} · ${gwClient(r)} · ${r.requested_model} → ${m.vendor_id} / ${m.key_id} / ${m.model} · ${gwText('attempt')} ${r.attempt_number}: ${r.attempt_elapsed_ms} ms · ${gwText('elapsed')}: ${r.elapsed_ms} ms`, 'form-hint'));
    }
  } finally { button.disabled = false; }
}
async function gwRequests() {
  const box = $('gwRequests');
  const res = await api('/api/gateway/requests?' + new URLSearchParams({q:$('gwRequestSearch').value,status:$('gwRequestStatus').value,page:gatewayPage}));
  box.replaceChildren();
  if (res.error) { box.textContent = res.error; return; }
  for (const r of res.items) {
    const details = gwNode('details', null, 'gw-request');
    details.append(gwNode('summary', `${new Date(r.at).toLocaleString()} · ${r.requested_model} → ${r.actual_model || '—'} · ${gwText(r.status === 'timeout' ? 'timedOut' : r.status)} · ${r.elapsed_ms} ms`));
    if (r.alias_revision) details.append(gwNode('p',`${gwText('plugins')} v${r.alias_revision}`));
    details.append(gwNode('p', `${r.id} · ${gwText('clientSource')}: ${gwClient(r)}`, 'form-hint'));
    if (r.error_class) details.append(gwNode('p', gwStatus(r.error_class), 'form-hint'));
    if (r.advisor) {
      const a = r.advisor;
      details.append(gwNode('p', `${gwText('ai_advisor')}: ${gwStatus(a.reason)} · ${a.model || '—'} → ${a.first?.model || '—'} · ${gwText('confidence')}: ${a.confidence ?? '—'} · ${a.elapsed_ms ?? 0} ms · USD ${a.sent ? a.cost?.estimated_usd ?? '—' : 0}`, 'form-hint'));
    }
    if (r.fusion) details.append(gwNode('p', `Fusion · ${gwText('fusionCalls')}: ${r.fusion.sent_calls}/${r.fusion.planned_calls} · USD ${r.fusion.estimated_total_usd ?? '—'}`, 'form-hint'));
    if (r.tool_compression) {
      const c = r.tool_compression;
      details.append(gwNode('p', `${gwText('toolChars')}: ${c.before_chars} → ${c.after_chars} · ${gwText('toolChanged')}: ${c.changed}/${c.fields}`, 'form-hint'));
    }
    if (r.selection) {
      const s = r.selection;
      const basis = r.strategy === 'intent' ? `${gwText('intent_'+s.intent)} · ${gwText('intentCap')}: ${s.reserved_micro_usd/1e6}/${s.cap_usd}` : r.strategy === 'low_cost' ? `USD: ${s.estimated_usd ?? '—'}` : r.strategy === 'quality' ? `${gwText('quality')}: ${s.score ?? '—'}/100` : r.strategy === 'weighted' ? `${gwText('weight')}: ${s.weight}` : `P50: ${s.p50_ms ?? '—'} ms`;
      details.append(gwNode('p', `${gwText(s.reason)} · ${s.first.vendor_id}/${s.first.key_id}/${s.first.model} · ${basis}${s.samples != null ? ` (n=${s.samples})` : ''}`, 'form-hint'));
    }
    for (const a of r.attempts) {
      if (a.stage) details.append(gwNode('strong', `${gwText(a.stage === 'summary' ? 'fusionSummary' : 'fusionAnswer')} · ${a.id}`));
      const tokens = a.usage ? ' · Token: ' + (Object.keys(a.usage).length ? JSON.stringify(a.usage) : gwText('unknown')) : '';
      const outcome = gwStatus(a.status) + (a.error_class && a.error_class !== a.status ? ' · ' + gwStatus(a.error_class) : '');
      details.append(gwNode('p', `${a.vendor_name || a.vendor_id} / ${a.key_name || a.key_id} · ${a.model} · ${outcome}${a.http_status ? ' HTTP ' + a.http_status : ''} · ${a.elapsed_ms ?? '—'} ms · ${gwText('firstOutput')}: ${a.first_output_ms ?? '—'} ms${a.cooldown_until ? ' → ' + new Date(a.cooldown_until * 1000).toLocaleString() : ''}${tokens}`, 'form-hint'));
      if (a.cost) {
        const value = a.cost.estimated_usd == null ? gwText(a.cost.missing_reason || 'unknown')
          : `$${a.cost.estimated_usd} · ${gwText(a.cost.source)}`;
        details.append(gwNode('p', gwText('cost') + ': ' + value, 'form-hint'));
      }
    }
    details.append(gwNode('p', 'Token: ' + (r.usage && Object.keys(r.usage).length ? JSON.stringify(r.usage) : gwText('unknown')), 'form-hint'));
    details.append(gwNode('p', gwText('finalCost') + ': ' + (r.estimated_cost == null ? gwText('unknown') : '$' + r.estimated_cost), 'form-hint'));
    box.append(details);
  }
  if (!res.items.length) box.append(gwNode('p', gwText('noRequests'), 'form-hint'));
  const prev = gwButton('←', () => { gatewayPage--; gwRequests(); }); prev.disabled = gatewayPage <= 1;
  const next = gwButton('→', () => { gatewayPage++; gwRequests(); }); next.disabled = gatewayPage * 25 >= res.total;
  box.append(prev, gwNode('span', ` ${gatewayPage} / ${Math.max(1,Math.ceil(res.total/25))} `), next);
}
