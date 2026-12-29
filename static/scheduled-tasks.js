/* Server-side schedules; loading/polling this page never triggers generation. */
var scheduledTasks = [], scheduledTargets = [], scheduledEditing = null;
var scheduledTextTargets = [], scheduledSpeechTargets = [], scheduledSupportedTypes = ['image'];
var scheduledDatedReports = ['cost_report','health_report','inspection_report','gateway_report'];
function stReport(type) { return scheduledDatedReports.includes(type) || ['inventory_report','model_report','pricing_report'].includes(type); }
function flowText(type) { return ['text','transform','image_prompt'].includes(type); }
function stTargets(type) { return flowText(type) ? scheduledTextTargets : type === 'speak' ? scheduledSpeechTargets : stReport(type) ? [] : scheduledTargets; }
function stConfirm(task, message, action) {
  if (task.type === 'workflow') {
    const paid = task.steps[0].type === 'text';
    const warning = paid ? stText('handoff') + '\n' + stText(action || 'costConfirm') : stText('reportConfirm');
    const costs = action === 'flowResume' ? flowCostSummary(task.runs?.at(-1)) : '';
    return flowSummary(task.steps, task) + costs + '\n\n' + warning;
  }
  return stReport(task.type) ? stText(task.type) + '\n' + stText('reportConfirm') : message;
}
var workflowView = false;
function openScheduleView(name) {
  const changed = workflowView !== (name === 'workflows');
  workflowView = name === 'workflows';
  document.getElementById('view-' + name).append(stEl('Workspace'));
  if (changed) {
    stEl('List').replaceChildren();
    if (workflowView) stEl('Type').append(stOption('workflow', stText('workflow')));
    else stEl('Type').querySelector('[value=workflow]')?.remove();
    if (scheduledLoaded) { newScheduledTask(); renderScheduledTasks(); }
  }
  loadScheduledTasks();
}
function flowTargetName(type, target) {
  const t = stTargets(type).find(t => t.vendor_id === target.vendor_id && t.key_id === target.key_id);
  return `${t?.vendor_name || target.vendor_id} / ${t?.key_name || target.key_id} / ${target.model}` + (target.endpoint ? ` / ${target.endpoint}` : '');
}
function flowSummary(steps, config={}) {
  const count = steps[0].items?.length;
  const batch = count ? `${stText('batchMode')} · ${count} × ${steps.length} = ${count * steps.length} ${stText('maxSteps')}\n` : '';
  const retry = config.retry_policy?.max_attempts === 2;
  return batch + steps.map((step,i) => {
    if (stReport(step.type)) return stText(step.type);
    const source = step.type === 'text' ? '' : ` ← #${step.source || 1}` + (step.extra_source ? ` + #${step.extra_source}` : '') + (step.when ? ` IF #${step.when.source} ${stText(step.when.op)} ${step.when.value}` : '');
    const fallback = retry && step.fallback ? ` (${stText('fallbackMode')}: ${flowTargetName(step.type,step.fallback)})` : '';
    return `#${i+1} ${stText(step.type)}${source} · ${flowTargetName(step.type,step)}${fallback}`;
  }).join(' → ') + (retry ? `\n${stText('retryHint')}` : '') + (config.budget_usd ? `\n${stText('budgetUsd')}: $${config.budget_usd}` : '');
}
function flowCostSummary(run) {
  const c = run && run.cost_summary;
  if (!c) return '';
  return ` · ${stText('costTotal')}: $${Number(c.total_usd || 0).toFixed(6)} USD · ` +
    `${stText('costReported')} ${c.reported || 0} / ${stText('costEstimated')} ${c.estimated || 0} / ${stText('costUnknown')} ${c.unknown || 0}`;
}
function flowDebug(box, step) {
  const panel = gwNode('details'); box.append(panel);
  panel.append(gwNode('summary',stText('debugStep')));
  panel.ontoggle = () => {
    if (!panel.open || panel.childElementCount > 1) return;
    const local = stReport(step.type);
    const sample = !local && step.type !== 'text' && gwField(panel,stText('sampleInput'),gwNode('textarea'));
    const extra = step.extra_source && gwField(panel,stText('extraSample'),gwNode('textarea'));
    const condition = step.when && gwField(panel,stText('conditionSample'),gwNode('textarea'));
    if (step.items) panel.append(gwNode('p',stText('firstItem'),'form-hint'));
    panel.append(gwNode('p',stText('debugHint'),'form-hint'));
    const actions = gwNode('div',null,'scheduled-actions');
    const result = gwNode('p'); result.role = 'status'; result.style.whiteSpace = 'pre-wrap';
    const preview = gwButton(stText('debugPreview'), () => submit('preview'));
    const run = gwButton(stText('debugRun'), () => submit('run'));
    actions.append(preview,run); panel.append(actions,result);
    let revision = 0;
    box.addEventListener('input', () => { revision++; result.textContent = ''; });
    async function submit(action) {
      const current = ++revision;
      const send = action === 'run';
      result.textContent = '';
      if (sample && !sample.value.trim()) { result.textContent = stText('sampleInput'); sample.focus(); return; }
      const body = {action,step,timezone:stEl('Timezone').value};
      if (sample) body.sample = sample.value;
      if (extra) body.extra_sample = extra.value;
      if (condition) body.condition_sample = condition.value;
      if (send) {
        if (!local && !Array.from(box.querySelectorAll('select,textarea,input')).every(el => el.reportValidity())) return;
        body.output_dir = stEl('Output').value;
        if (!body.output_dir.trim()) { result.textContent = stText('error.invalid_directory'); return; }
        const t = stTargets(step.type).find(t => t.vendor_id === step.vendor_id && t.key_id === step.key_id);
        const target = local ? stText('reportConfirm') : `${t?.vendor_name} / ${t?.key_name} / ${step.model}\n${stText('debugConfirm')}`;
        if (!confirm(`${stText(step.type)} · ${body.output_dir}\n${target}`)) return;
        body.cost_confirmed = true;
      }
      preview.disabled = run.disabled = true;
      result.textContent = stText('running');
      try {
        const out = await stRequest('/debug-step', {method:'POST',body:JSON.stringify(body)});
        if (send || current === revision) result.textContent = out.skipped ? stText(out.skipped) : send ? out.files.map(f=>f.path).join('\n') : out.preview;
        if (send && !result.isConnected) showToast(result.textContent,'success');
      } catch (e) {
        result.textContent = stFailureText(e.message);
        if (send && !result.isConnected) showToast(result.textContent,'error');
      } finally { preview.disabled = run.disabled = false; }
    }
  };
}
function flowEditor(saved) {
  const root = stEl('Flow'); root.replaceChildren(); root.hidden = !workflowView;
  stEl('Library').hidden = !workflowView;
  if (!workflowView) return;
  flowLibrary();
  const tools = gwNode('div',null,'scheduled-actions'); root.append(tools);
  tools.append(gwButton(stText('flowExport'), () => flowExport(stEl('Name').value, steps, flowPolicy(steps))));
   if (scheduledEditing) tools.append(gwButton(stText('flowSaveAs'), () => flowCopy({
     name:stEl('Name').value, steps, output_dir:stEl('Output').value, schedule:stEl('Schedule').value,
      daily_time:stEl('DailyTime').value, interval_minutes:stEl('Interval').value, timezone:stEl('Timezone').value,
      ...flowPolicy(steps)
   },true)));
  const reports = scheduledSupportedTypes.filter(stReport);
  let steps = saved ? structuredClone(saved) : [{type:'inventory_report'},{type:'gateway_report'}];
  const mode = gwSelect([['reports',stText('reportFlow')],['generate',stText('draftFlow')]], steps[0].type === 'text' ? 'generate' : 'reports');
  mode.id = 'flowMode'; gwField(root,stText('type'),mode);
  const rows = gwNode('div'); root.append(rows);
  const drafts = {reports: [{type:'inventory_report'},{type:'gateway_report'}],generate:[{type:'text'},{type:'image'}]};
  drafts[mode.value] = steps;
  mode.onchange = () => { steps = drafts[mode.value]; draw(); };
  root.readSteps = () => steps;
  function targetFields(box, step, type=step.type, backup=false) {
    const targets = stTargets(type);
    const index = targets.findIndex(t => t.vendor_id === step.vendor_id && t.key_id === step.key_id);
    const choices = targets.map((t,i) => [i,`${t.vendor_name} / ${t.key_name}`]);
    if (index < 0) choices.unshift(['',step.vendor_id ? stText('unavailable') : stText(targets.length ? 'vendor' : 'noTargets')]);
    const source = gwSelect(choices, index < 0 ? '' : index); source.required = true;
    gwField(box,backup ? stText('fallbackTarget') : stText('vendor') + ' / ' + stText('key'),source);
    const model = gwField(box,stText(backup ? 'fallbackModel' : 'model'),gwNode('select')); model.required = true;
    const text = flowText(type);
    const endpoint = text && gwField(box,stText('endpoint'),gwNode('select'));
    if (text) {
      endpoint.required = true;
      endpoint.onchange = () => { step.endpoint = endpoint.value; };
    }
    if (text && !backup) {
      const initial = step.type === 'text';
      const brief = gwField(box,stText(initial ? 'brief' : 'stepTemplate'),gwNode('textarea')); brief.rows = 4; brief.required = true;
      brief.value = step.prompt || '';
      brief.oninput = () => {
        step.prompt = brief.value;
        const once = token => brief.value.split(token).length === 2;
        brief.setCustomValidity(!initial && !once('{{content}}') ? stText('stepTemplate') :
          step.items && !once('{{item}}') ? stText('error.invalid_batch') :
          'extra_source' in step && !once('{{extra}}') ? stText('error.invalid_extra') : '');
      };
      brief.oninput();
    }
    function updateModel() {
      step.model = model.value;
      if (!text) return;
      const item = targets[source.value]?.models.find(m => m.id === model.value);
      endpoint.replaceChildren(...(item?.endpoints || []).map(ep => stOption(ep,ep)));
      if (step.endpoint) endpoint.value = step.endpoint;
      endpoint.onchange();
    }
    function updateSource() {
      const t = targets[source.value];
      if (t) { step.vendor_id = t.vendor_id; step.key_id = t.key_id; }
      model.replaceChildren(...(t?.models || []).map(m => stOption(m.id,m.name === m.id ? m.id : `${m.name} · ${m.id}`)));
      if (step.model) model.value = step.model;
      updateModel();
    }
    source.onchange = () => { delete step.model; delete step.endpoint; updateSource(); };
    model.onchange = () => { delete step.endpoint; updateModel(); };
    updateSource();
    if (backup) return;
    const label = gwNode('label',null,'scheduled-enabled');
    const control = gwNode('input'); control.type = 'checkbox'; control.checked = !!step.fallback;
    control.dataset.control = 'fallbackMode';
    label.append(control,gwNode('span',stText('fallbackMode'))); box.append(label);
    control.onchange = () => {
      if (control.checked) step.fallback = {};
      else delete step.fallback;
      draw();
    };
    if (step.fallback) {
      const fields = gwNode('div'); fields.dataset.control = 'fallback'; box.append(fields);
      if (text && step.fallback.model && !step.fallback.endpoint) step.fallback.endpoint = step.endpoint;
      targetFields(fields,step.fallback,type,true);
    }
  }
  function newStep(type, index, source) {
    if (!flowText(type)) return {type};
    if (!source) source = steps.slice(0,index).findLastIndex(s => flowText(s.type)) + 1;
    const {vendor_id,key_id,model,endpoint} = steps[source-1];
    const prompt = stText(type === 'image_prompt' ? 'extractTemplate' : 'rewriteTemplate');
    return {type,source,vendor_id,key_id,model,endpoint,prompt};
  }
  // Keep links attached to the same object when positions change. Never silently
  // redirect a consumer after deleting its input or moving it out of reach.
  function rearrange(change) {
    flowDirty = true;
    const links = steps.flatMap(s => flowLinks(s).map(([obj,key]) => [s,obj,key,steps[obj[key]-1]]));
    change();
    for (const [consumer,obj,key,input] of links) {
      const source = steps.indexOf(input);
      obj[key] = source >= 0 && source < steps.indexOf(consumer) ? source+1 : 0;
    }
    draw();
  }
  function draw() {
    const local = mode.value === 'reports', choices = local ? reports : ['image','speak','transform','image_prompt'];
    stEl('FlowBudget').hidden = local;
    stEl('BudgetUsd').disabled = local;
    rows.replaceChildren(gwNode('p',stText(local ? 'reportFlowHint' : 'handoff'),'form-hint'));
    const first = local ? 0 : 1;
    rows.append(flowGraph(steps, first, (from,to) => rearrange(() => {
      const [moving] = steps.splice(from,1);
      steps.splice(to,0,moving);
    })));
    steps.forEach((step,i) => {
      const box = gwNode('div',null,'scheduled-card'); rows.append(box);
      box.dataset.step = i+1;
      box.append(gwNode('strong',`${i+1}. ${stText(step.type)}`));
      if (i >= first) {
        const select = gwSelect(choices.filter(k => flowText(k) || !steps.some(s => s !== step && s.type === k)).map(k=>[k,stText(k)]),step.type);
        select.onchange = () => rearrange(() => { steps[i] = newStep(select.value,i); });
        gwField(box,stText('type'),select);
        const actions = gwNode('div',null,'scheduled-actions'); box.append(actions);
        if (i > first) actions.append(gwButton('↑ ' + stText('moveUp'), () => rearrange(() => { [steps[i-1],steps[i]] = [steps[i],steps[i-1]]; })));
        if (steps.length > 2) actions.append(gwButton(stText('delete'), () => rearrange(() => steps.splice(i,1))));
        if (step.type === 'image' && steps.length < 12 && step.source !== 0 && steps[(step.source || 1)-1].type !== 'image_prompt') {
          actions.append(gwButton('+ ' + stText('image_prompt'), () => {
            const extract = newStep('image_prompt', i, step.source || 1);
            steps.forEach(s => flowLinks(s).forEach(([obj,key]) => { if (obj[key] > i) obj[key]++; }));
            steps.splice(i,0,extract); step.source = i+1; flowDirty = true; draw();
          }));
        }
      }
      if (!local) {
        targetFields(box,step);
        const inputs = steps.slice(0,i).flatMap((s,j) => flowText(s.type) ? [[j+1,`#${j+1} · ${stText(s.type)}`]] : []);
        if (i) {
          const options = step.source === 0 ? [['',stText('error.invalid_source')],...inputs] : inputs;
          const input = gwSelect(options,step.source === 0 ? '' : step.source || 1);
          input.required = true; input.dataset.flowSource = '1';
          input.onchange = () => { step.source = Number(input.value); draw(); };
          gwField(box,stText('flowSource'),input);
        }
        flowControls(box,step,inputs,flowText(step.type),draw);
      }
      flowDebug(box,step);
    });
    const next = choices.find(k => flowText(k) || !steps.some(s => s.type === k));
    if (next && steps.length < 12) rows.append(gwButton('+ ' + stText('addStep'), () => { steps.push(newStep(next,steps.length)); flowDirty = true; draw(); }));
  }
  draw();
}
function stReportHint(type) { return stText(type === 'inventory_report' ? 'reportHint' : type + 'Hint'); }
var scheduledTimer = null, scheduledDirectory = null, scheduledLoaded = false;
var scheduledDirectoryLoading = false;
var scheduledLinePromptsSupported = false;
var scheduledLoading = false;
function stRunRevision(run) {
  return run ? [run.id, run.status, run.error, run.progress_at, run.started_at, run.finished_at, run.resumed_at].join('|') : '';
}
function stText(key) { return _('scheduled.' + key); }
function stFailureText(code) {
  var http = /^upstream_http_([1-5][0-9]{2})$/.exec(code || '');
  if (http) return stText('error.upstream_http').replace('{status}', http[1]);
  var key = 'error.' + code, text = stText(key);
  return text === 'scheduled.' + key ? stText('error.generation_failed') : text;
}
function stEl(id) { return document.getElementById('scheduled' + id); }
function stPromptLines(value) {
  return (value || '').replace(/\r\n?/g, '\n').split('\n').map(function(line) { return line.trim(); }).filter(Boolean);
}
function stPromptCountText(count) { return stText('promptCount').split('{count}').join(String(count)); }
function scheduledPromptCount() {
  var lines = stPromptLines(stEl('Prompt').value), template = stEl('Template').value;
  stEl('PromptCount').textContent = stPromptCountText(lines.length);
  var valid = !template || template.split('{{content}}').length === 2;
  stEl('Template').setCustomValidity(valid || stEl('Type').value !== 'text' ? '' : stText('error.invalid_template'));
  stEl('Preview').textContent = !valid ? stText('error.invalid_template') : !lines.length ? '' :
    template ? template.replace('{{content}}', function() { return lines[0]; }) : lines[0];
}
function stError(error) {
  var code = error && error.message || String(error);
  var translated = _('scheduled.error.' + code);
  stEl('Error').textContent = translated === 'scheduled.error.' + code ? code : translated;
}
async function stRequest(path, options) {
  var result = await api('/api/scheduled-tasks' + path, options);
  if (!result || result.error) throw new Error(result && result.error || 'request_failed');
  return result;
}
function stOption(value, label) {
  var option = document.createElement('option'); option.value = value; option.textContent = label; return option;
}
function stUnavailable(select, value) {
  if (value && !Array.from(select.options).some(function(o) { return o.value === value; }))
    select.append(stOption(value, value + ' · ' + stText('unavailable')));
  if (value) select.value = value;
}
function scheduledSelectVendor(keyId, model) {
  var select = stEl('Key'); select.replaceChildren();
  stTargets(stEl('Type').value).filter(function(t) { return t.vendor_id === stEl('Vendor').value; }).forEach(function(t) {
    select.append(stOption(t.key_id, t.key_name));
  });
  if (!select.options.length) select.append(stOption('', stText('noTargets')));
  stUnavailable(select, keyId);
  scheduledSelectKey(model);
}
function scheduledSelectKey(model) {
  var target = stTargets(stEl('Type').value).find(function(t) { return t.vendor_id === stEl('Vendor').value && t.key_id === stEl('Key').value; });
  var select = stEl('Model'); select.replaceChildren();
  (target && target.models || []).forEach(function(m) {
    select.append(stOption(m.id, m.name + (m.name !== m.id ? ' · ' + m.id : '')));
  });
  if (!select.options.length) select.append(stOption('', stText('noTargets')));
  stUnavailable(select, model);
  scheduledSelectModel();
}
function scheduledSelectModel(endpoint) {
  var target = stTargets(stEl('Type').value).find(function(t) { return t.vendor_id === stEl('Vendor').value && t.key_id === stEl('Key').value; });
  var model = target && target.models.find(function(m) { return m.id === stEl('Model').value; });
  stEl('Endpoint').replaceChildren();
  (model && model.endpoints || []).forEach(function(ep) { stEl('Endpoint').append(stOption(ep, ep)); });
  stUnavailable(stEl('Endpoint'), endpoint);
}
function scheduledTypeFields() {
  var type = stEl('Type').value, report = stReport(type) || workflowView;
  stEl('Type').hidden = workflowView;
  document.querySelector('label[for="scheduledType"]').hidden = workflowView;
  stEl('TypeHint').hidden = workflowView;
  ['Vendor','Key','Model','Prompt','Size','Endpoint'].forEach(function(field) {
    var hidden = report || (field === 'Size' && type !== 'image') || (field === 'Endpoint' && type !== 'text');
    stEl(field).hidden = hidden;
    document.querySelector('label[for="scheduled' + field + '"]').hidden = hidden;
    stEl(field).required = !hidden && field !== 'Size';
  });
  stEl('TemplateFields').hidden = type !== 'text';
  stEl('FlowBudget').hidden = !workflowView || !stEl('Flow').readSteps || stEl('Flow').readSteps()[0]?.type !== 'text';
  stEl('PromptHint').hidden = report || type === 'speak';
  stEl('PromptCount').hidden = report;
  stEl('TypeHint').textContent = report ? stReportHint(type) : stText(type === 'speak' ? 'speakHint' : type === 'text' ? 'textHint' : 'inventoryHint');
  scheduledScheduleFields();
  scheduledPromptCount();
}
function scheduledTypeChanged() {
  var select = stEl('Vendor'); select.replaceChildren();
  var seen = new Set();
  stTargets(stEl('Type').value).forEach(function(t) {
    if (!seen.has(t.vendor_id)) { select.append(stOption(t.vendor_id, t.vendor_name)); seen.add(t.vendor_id); }
  });
  if (!select.options.length) select.append(stOption('', stText('noTargets')));
  scheduledSelectVendor(); scheduledTypeFields();
}
function scheduledScheduleFields() {
  var schedule = stEl('Schedule').value;
  stEl('OnceFields').hidden = schedule !== 'once';
  stEl('RunAt').required = schedule === 'once';
  stEl('DailyFields').hidden = schedule !== 'daily';
  stEl('TimezoneFields').hidden = schedule !== 'daily' && !workflowView && !scheduledDatedReports.includes(stEl('Type').value);
  stEl('IntervalFields').hidden = schedule !== 'interval';
}
function stLocalDate(value) {
  var date = value ? new Date(value) : new Date(Date.now() + 3600000);
  return new Date(date.getTime() - date.getTimezoneOffset() * 60000).toISOString().slice(0, 16);
}
function newScheduledTask() { editScheduledTask(null); }
function editScheduledTask(id, draft) {
  var task = draft || scheduledTasks.find(function(t) { return t.id === id; }) || {};
  flowDirty = false;
  scheduledEditing = task.id || null;
  stEl('Form').reset();
  stEl('EditorTitle').textContent = stText(task.id ? 'edit' : workflowView ? 'newFlow' : 'new');
  flowEditor(task.steps);
  stEl('Error').textContent = '';
  stEl('DirectoryPicker').hidden = true;
  stEl('Type').value = workflowView ? 'workflow' : task.type || 'image';
  stEl('Type').disabled = workflowView || !!task.id;
  scheduledTypeChanged();
  stUnavailable(stEl('Vendor'), task.vendor_id);
  scheduledSelectVendor(task.key_id, task.model);
  scheduledSelectModel(task.endpoint);
  ['Name', 'Prompt', 'Output', 'Size'].forEach(function(field) {
    var key = {Name:'name', Prompt:'prompt', Output:'output_dir', Size:'size'}[field];
    stEl(field).value = task[key] || '';
  });
  stEl('Schedule').value = task.schedule || 'once';
  stEl('RunAt').value = stLocalDate();
  stEl('RunAt').dataset.initialTime = stEl('RunAt').value;
  stEl('DailyTime').value = task.daily_time || '09:00';
  stEl('Timezone').value = task.timezone || 'Asia/Shanghai';
  stEl('Interval').value = task.interval_minutes || 60;
  stEl('Enabled').checked = !!task.enabled;
  stEl('Template').value = task.template || '';
  stEl('Notify').checked = !!task.notify;
  stEl('BudgetUsd').value = String(task.budget_usd || 0);
  stEl('RetryAttempts').value = String(task.retry_policy?.max_attempts || 1);
  scheduledPromptCount();
  scheduledScheduleFields();
}
async function loadScheduledTasks(pollOnly) {
  if (!pollOnly && typeof showPromptUpdates === 'function') showPromptUpdates('scheduledUpdates');
  clearTimeout(scheduledTimer);
  if (scheduledLoading) return;
  if (pollOnly && !stEl('Workspace').closest('.view.active')) return;
  scheduledLoading = true;
  try {
    var result = await stRequest(pollOnly ? '?view=summary' : '');
    scheduledLinePromptsSupported = result.prompt_mode === 'lines';
    scheduledSupportedTypes = result.task_types || ['image'];
    if (!pollOnly) scheduledSupportedTypes.filter(type => stReport(type) || type === 'speak').forEach(function(type) {
      if (!stEl('Type').querySelector('option[value="' + type + '"]')) stEl('Type').add(new Option(stText(type),type));
    });
    if (scheduledLoaded) {
      var previousRuns = new Map(scheduledTasks.map(t => [t.id, (t.runs || []).slice(-1)[0]]));
      (result.items || []).forEach(function(task) {
        var run = (task.runs || []).slice(-1)[0];
        if (previousRuns.has(task.id) && run && ['success','failed','interrupted'].includes(run.status) &&
            stRunRevision(previousRuns.get(task.id)) !== stRunRevision(run)) {
          showToast(task.name + ' · ' + stText(run.status), run.status === 'success' ? 'success' : 'error');
        }
      });
    }
    if (pollOnly) {
      var known = new Map(scheduledTasks.map(function(task) { return [task.id, task]; }));
      if ((result.items || []).some(function(task) { return !known.has(task.id) || task.updated_at !== known.get(task.id).updated_at; })) {
        result = await stRequest(''); scheduledTasks = result.items || [];
      } else {
        scheduledTasks = (result.items || []).map(function(task) {
          var old = known.get(task.id), oldRun = (old.runs || []).slice(-1)[0], run = (task.runs || [])[0];
          if (run && oldRun && stRunRevision(oldRun) === stRunRevision(run) && oldRun.results) task.runs = old.runs;
          return Object.assign({}, old, task);
        });
      }
    } else scheduledTasks = result.items || [];
    stEl('Engine').textContent = stText(result.scheduler_running ? 'engineRunning' : 'engineStopped');
    if (!pollOnly) {
      var targets = await api('/api/chat/targets?mode=image');
      if (!targets || targets.error) throw new Error(targets && targets.error || 'request_failed');
      scheduledTargets = targets.targets || [];
      var textTargets = await api('/api/chat/targets?mode=text');
      if (!textTargets || textTargets.error) throw new Error(textTargets && textTargets.error || 'request_failed');
      scheduledTextTargets = (textTargets.targets || []).filter(function(t) { return t.kind !== 'gateway_group'; });
      if (scheduledSupportedTypes.includes('speak')) {
        var speechTargets = await api('/api/chat/targets?mode=speak');
        scheduledSpeechTargets = (speechTargets && speechTargets.targets || []).filter(t => t.kind !== 'gateway_group');
      }
      if (!scheduledLoaded) { newScheduledTask(); scheduledLoaded = true; }
    }
    renderScheduledTasks();
  } catch (error) { stError(error); }
  finally { scheduledLoading = false; }
  if (stEl('Workspace').closest('.view.active'))
    scheduledTimer = setTimeout(function() { loadScheduledTasks(true); }, 4000);
}
function stFormatDate(value) { return value ? new Date(value).toLocaleString() : '—'; }
function stRunTime(label, value, field) {
  var p = document.createElement('p'); p.dataset.runTime = field;
  p.append(stText(label) + ': ');
  if (value) {
    var time = document.createElement('time'); time.dateTime = value;
    time.textContent = stFormatDate(value); p.append(time);
  } else p.append('—');
  return p;
}
function renderScheduledTasks() {
  var list = stEl('List');
  var previous = new Map(Array.from(list.querySelectorAll('article')).map(function(card) { return [card.dataset.taskId, card]; }));
  var expanded = new Set(Array.from(list.querySelectorAll('article')).filter(function(card) {
    return card.querySelector('details[open]');
  }).map(function(card) { return card.dataset.taskId; }));
  var cards = [];
  scheduledTasks.forEach(function(task) {
    if ((task.type === 'workflow') !== workflowView) return;
    var signature = JSON.stringify([document.documentElement.lang, task.id, task.name, task.updated_at, task.running_id, task.enabled, task.can_resume, task.next_run_at, stRunRevision((task.runs || []).slice(-1)[0])]);
    var old = previous.get(task.id);
    if (old && old.dataset.signature === signature) { cards.push(old); return; }
    var card = document.createElement('article'); card.className = 'scheduled-card'; card.dataset.taskId = task.id;
    card.dataset.signature = signature;
    var title = document.createElement('h3'); title.textContent = task.name; card.append(title);
    var target = stTargets(task.type).find(function(t) { return t.vendor_id === task.vendor_id && t.key_id === task.key_id; });
    var model = target && target.models.find(function(m) { return m.id === task.model; });
    var info = document.createElement('p'); info.textContent = workflowView ? flowSummary(task.steps,task) : stText(task.type || 'image') + (stReport(task.type) ? '' : ' · ' + (target ? target.vendor_name + ' / ' + target.key_name : stText('unavailable')) + ' / ' + (model ? model.name : task.model)); card.append(info);
    if (task._promptCount === undefined) task._promptCount = stPromptLines(task.prompt).length;
    var count = document.createElement('p'); count.textContent = workflowView ? stText(task.steps[0].type === 'text' ? 'draftFlow' : 'reportFlow') : stReport(task.type) ? stReportHint(task.type) : stPromptCountText(task._promptCount); card.append(count);
    var state = document.createElement('p'); state.textContent = stText(task.running_id ? 'running' : task.enabled ? 'enabled' : 'paused') + ' · ' + stText(task.schedule) + ' · ' + stText('next') + ': ' + stFormatDate(task.next_run_at); card.append(state);
    var path = document.createElement('p'); path.textContent = stText('output') + ': ' + task.output_dir; card.append(path);
    var actions = document.createElement('div'); actions.className = 'scheduled-actions';
    var taskActions = [
      ['edit', function() { editScheduledTask(task.id); stEl('Name').focus(); }],
      [task.can_resume ? 'resume' : 'run', function() { if (task.can_resume) resumeScheduledTask(task.id); else runScheduledTask(task.id); }]
    ];
    if (task.can_resume) taskActions.push(['restart', function() { restartScheduledTask(task.id); }]);
    if (workflowView) taskActions.push(['flowCopy', () => flowCopy(task)], ['flowExport', () => flowExport(task.name,task.steps,task)]);
    taskActions.push(['pause', function() { pauseScheduledTask(task.id); }], ['delete', function() { deleteScheduledTask(task.id); }]);
    taskActions.forEach(function(action) {
      var button = document.createElement('button'); button.type = 'button'; button.className = 'btn btn-sm'; button.textContent = stText(action[0]);
      button.dataset.action = action[0]; button.disabled = !!task.running_id && action[0] !== 'pause'; button.onclick = action[1]; actions.append(button);
    }); card.append(actions);
    var runs = (task.runs || []).slice(-1);
    if (runs.length) card.append(stRunTime('latestExecution', runs[0].resumed_at || runs[0].started_at, 'latest'));
    if (runs.length && runs[0].error) {
      var failure = document.createElement('p'); failure.setAttribute('role', 'alert');
      failure.dataset.failureReason = runs[0].error;
      failure.textContent = stText('failureReason') + ': ' + stFailureText(runs[0].error); card.append(failure);
    }
    var history = document.createElement('details'); var summary = document.createElement('summary'); summary.textContent = stText('history') + ' (' + runs.length + ')'; history.append(summary);
    history.open = expanded.has(task.id);
    function fillHistory() {
    history.querySelectorAll('.scheduled-run').forEach(function(row) { row.remove(); });
    runs.forEach(function(run) {
      var row = document.createElement('div'); row.className = 'scheduled-run';
      var p = stRunTime('latestExecution', run.resumed_at || run.started_at, 'latest');
      p.append(' · ' + stText(run.status) + (run.error ? ' · ' + stFailureText(run.error) : '') + flowCostSummary(run)); row.append(p);
      if (run.resumed_at) row.append(stRunTime('batchStarted', run.started_at, 'started'));
      if (run.finished_at) row.append(stRunTime('attemptFinished', run.finished_at, 'finished'));
      function appendFiles(files) {
        (files || []).forEach(function(file) { var saved = document.createElement('p'); saved.textContent = file.path + ' (' + file.bytes + ' B)'; row.append(saved); });
      }
      if (run.results) {
        run.results.forEach(function(result) {
          var prompt = document.createElement('p');
          const label = result.batch_index ? `${stText('batchRow')} ${result.batch_index} · #${result.step_index}` : '#' + result.index;
          const state = ['condition_false','source_skipped'].includes(result.resolution) ? result.resolution : result.status;
          prompt.textContent = label + ' · ' + stText(state) + ' · ' + (task.type === 'workflow' ? stText(result.prompt) : result.prompt) + (result.error ? ' · ' + stFailureText(result.error) : '');
          if (task.type === 'workflow' && result.cost_status) {
            prompt.textContent += ` · ${stText('cost' + result.cost_status[0].toUpperCase() + result.cost_status.slice(1))}`;
            if (Number.isFinite(result.cost_usd)) prompt.textContent += ` $${result.cost_usd.toFixed(6)} USD`;
          }
          if (task.type === 'workflow' && Number.isFinite(result.duration_ms)) prompt.append(` · ${result.duration_ms} ms`);
          row.append(prompt);
          for (const attempt of result.attempts || []) {
            const line = gwNode('p',null,'form-hint'); line.dataset.attempt = attempt.number;
            const target = attempt.target ? flowTargetName(result.prompt,{...attempt.target,endpoint:attempt.endpoint}) : '—';
            const state = attempt.error ? stFailureText(attempt.error) : stText(attempt.finished_at ? 'success' : 'running');
            line.textContent = `${stText('attempt')} ${attempt.number} · ${target} · ${state} · ${stFormatDate(attempt.started_at)}`;
            if (Number.isFinite(attempt.duration_ms)) line.append(` · ${attempt.duration_ms} ms`);
            if (attempt.cost_status) line.append(` · ${stText('cost' + attempt.cost_status[0].toUpperCase() + attempt.cost_status.slice(1))}`);
            if (Number.isFinite(attempt.cost_usd)) line.append(` $${attempt.cost_usd} USD`);
            row.append(line);
          }
          appendFiles(result.files);
        });
      } else appendFiles(run.files); // Preserve old single-prompt run history.
      history.append(row);
    });
    }
    history.ontoggle = async function() {
      if (!history.open) return;
      if (runs.some(function(run) { return run.summary_only; })) {
        try {
          var latest = await stRequest('/' + encodeURIComponent(task.id));
          if (!history.isConnected || !history.open || !latest) return;
          runs = (latest.runs || []).slice(-1);
        } catch (error) { stError(error); return; }
      }
      fillHistory();
    };
    if (history.open) { fillHistory(); }
    card.append(history); cards.push(card);
  });
  if (!cards.length) {
    list.replaceChildren(); var empty = document.createElement('p'); empty.className = 'empty-state'; empty.textContent = stText('empty'); list.append(empty);
  } else {
    // Keep unchanged nodes in place: polling must not steal focus or reset scroll.
    cards.forEach(function(card, index) { if (list.children[index] !== card) list.insertBefore(card, list.children[index] || null); });
    while (list.children.length > cards.length) list.lastElementChild.remove();
  }
}
function flowPolicy(steps) {
  const paid = steps[0].type === 'text';
  return {budget_usd:paid ? Number(stEl('BudgetUsd').value || 0) : 0,
    retry_policy:{max_attempts:paid ? Number(stEl('RetryAttempts').value) : 1}};
}
async function saveScheduledTask(event) {
  event.preventDefault(); stEl('Error').textContent = '';
  var count = stPromptLines(stEl('Prompt').value).length;
  var type = stEl('Type').value;
  if (!scheduledSupportedTypes.includes(type)) { stError(new Error('restart_required')); return; }
  var steps = workflowView ? stEl('Flow').readSteps() : undefined;
  if (stReport(type) || workflowView) count = 1;
  if (!count) { stError(new Error('invalid_prompt')); return; }
  if (count > 1 && !scheduledLinePromptsSupported) { stError(new Error('restart_required')); return; }
  var enabled = stEl('Enabled').checked;
  const policy = steps ? flowPolicy(steps) : {};
  if (enabled && !confirm(stConfirm({type,steps,...policy}, stPromptCountText(count) + '\n\n' + stText('costConfirm')))) return;
  var body = {name: stEl('Name').value, type: type, vendor_id: stEl('Vendor').value,
    key_id: stEl('Key').value, model: stEl('Model').value, prompt: stEl('Prompt').value,
    size: stEl('Size').value, output_dir: stEl('Output').value, schedule: stEl('Schedule').value,
    interval_minutes: Number(stEl('Interval').value), daily_time: stEl('DailyTime').value,
    timezone: stEl('Timezone').value, enabled: enabled, cost_confirmed: enabled};
  if (type === 'text') {
    body.endpoint = stEl('Endpoint').value;
    body.template = stEl('Template').value;
  }
  body.notify = stEl('Notify').checked;
  if (steps) Object.assign(body,{steps},policy);
  // Omit an untouched edit preview: the server schedules from save time.
  if (body.schedule === 'once' && (!scheduledEditing || stEl('RunAt').value !== stEl('RunAt').dataset.initialTime)) {
    var date = new Date(stEl('RunAt').value);
    if (isNaN(date.getTime())) { stError(new Error('invalid_time')); return; }
    body.run_at = date.toISOString();
  }
  stEl('Save').disabled = true;
  try {
    await stRequest(scheduledEditing ? '/' + encodeURIComponent(scheduledEditing) : '', {method: scheduledEditing ? 'PUT' : 'POST', body: JSON.stringify(body)});
    newScheduledTask(); await loadScheduledTasks();
  } catch (error) { stError(error); }
  finally { stEl('Save').disabled = false; }
}
async function runScheduledTask(id) {
  var task = scheduledTasks.find(function(item) { return item.id === id; });
  if (task && stPromptLines(task.prompt).length > 1 && !scheduledLinePromptsSupported) { stError(new Error('restart_required')); return; }
  if (!task || !confirm(stConfirm(task, stPromptCountText(stPromptLines(task.prompt).length) + '\n\n' + stText('runConfirm'), 'runConfirm'))) return;
  try { await stRequest('/' + encodeURIComponent(id) + '/run', {method:'POST', body:JSON.stringify({cost_confirmed:true,revision:task.updated_at})}); await loadScheduledTasks(true); }
  catch (error) { stError(error); }
}
async function pauseScheduledTask(id) {
  try { await stRequest('/' + encodeURIComponent(id) + '/pause', {method:'POST', body:'{}'}); await loadScheduledTasks(true); }
  catch (error) { stError(error); }
}
async function resumeScheduledTask(id) {
  var task = scheduledTasks.find(function(item) { return item.id === id; });
  if (!task || !task.can_resume) return;
  var run = (task.runs || []).slice(-1)[0];
  var total = run.total != null ? run.total : (run.results || []).length;
  var completed = run.completed != null ? run.completed : (run.results || []).filter(function(result) {
    return ['success', 'resolved_skipped'].includes(result.status);
  }).length;
  var remaining = Math.max(0, total - completed);
  var target = stTargets(task.type).find(function(item) { return item.vendor_id === task.vendor_id && item.key_id === task.key_id; });
  var targetText = (target ? target.vendor_name + ' / ' + target.key_name : task.vendor_id + ' / ' + task.key_id) + ' / ' + task.model;
  if (!confirm(stConfirm(task, stPromptCountText(remaining) + flowCostSummary(run) + '\n' + stText('resumeTarget') + ': ' + targetText + '\n\n' + stText('resumeConfirm'), 'flowResume'))) return;
  try {
    await stRequest('/' + encodeURIComponent(id) + '/resume', {method:'POST', body:JSON.stringify({cost_confirmed:true,
      revision:task.updated_at, expected_target: {vendor_id: task.vendor_id, key_id: task.key_id, model: task.model}})});
    await loadScheduledTasks(true);
  } catch (error) { stError(error); }
}
async function restartScheduledTask(id) {
  var task = scheduledTasks.find(function(item) { return item.id === id; });
  if (!task || !task.can_resume) return;
  if (!confirm(stConfirm(task, stPromptCountText(stPromptLines(task.prompt).length) + '\n\n' + stText('restartConfirm'), 'restartConfirm'))) return;
  try {
    await stRequest('/' + encodeURIComponent(id) + '/restart', {method:'POST', body:JSON.stringify({cost_confirmed:true,revision:task.updated_at})});
    await loadScheduledTasks(true);
  } catch (error) { stError(error); }
}
async function deleteScheduledTask(id) {
  if (!confirm(stText('deleteConfirm'))) return;
  try { await stRequest('/' + encodeURIComponent(id), {method:'DELETE'}); if (scheduledEditing === id) newScheduledTask(); await loadScheduledTasks(true); }
  catch (error) { stError(error); }
}
async function browseScheduledDirectory(path) {
  if (scheduledDirectoryLoading) return;
  scheduledDirectoryLoading = true;
  var selectButton = stEl('DirectoryPicker').querySelector('[onclick="selectScheduledDirectory()"]');
  selectButton.disabled = true;
  try {
    scheduledDirectory = await stRequest('/directories', {method:'POST', body:JSON.stringify({path: path || stEl('Output').value || null})});
    stEl('DirectoryPath').textContent = scheduledDirectory.path;
    stEl('DirectoryList').replaceChildren();
    scheduledDirectory.directories.forEach(function(dir) {
      var button = document.createElement('button'); button.type = 'button'; button.className = 'btn'; button.textContent = dir.name;
      button.onclick = function() { browseScheduledDirectory(dir.path); }; stEl('DirectoryList').append(button);
    });
    stEl('DirectoryPicker').hidden = false;
  } catch (error) { stError(error); }
  finally { scheduledDirectoryLoading = false; selectButton.disabled = false; }
}
function scheduledDirectoryUp() { if (scheduledDirectory) browseScheduledDirectory(scheduledDirectory.parent); }
function selectScheduledDirectory() {
  if (scheduledDirectoryLoading) return;
  if (scheduledDirectory) {
    stEl('Output').value = scheduledDirectory.path;
    if (workflowView) flowDirty = true;
  }
  stEl('DirectoryPicker').hidden = true;
}
