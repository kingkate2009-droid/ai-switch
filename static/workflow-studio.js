/* Portable workflow templates live entirely in the browser. Only the standard
 * schedule form can persist a draft or enable it. */
let flowDirty = false;
const flowFileLimit = 256 * 1024;

function flowPresets() {
  const draft = key => ({type:'text', prompt:stText(key)});
  const edit = key => ({type:'transform', source:1, prompt:stText(key)});
  const art = source => [
    {type:'image_prompt', source, prompt:stText('extractTemplate')},
    {type:'image', source:source+1}
  ];
  return [
    ['Article', [draft('articleBrief'),edit('rewriteTemplate'),...art(2)]],
    ['Social', [draft('socialBrief'),...art(1)]],
    ['Voice', [draft('voiceBrief'),edit('voiceEdit'),{type:'speak',source:2}]],
    ['Product', [draft('productBrief'),...art(1)]],
    ['Languages', [draft('languageBrief'),edit('englishEdit'),edit('japaneseEdit')]],
    ['Ops', ['health_report','gateway_report','pricing_report'].map(type => ({type}))],
    ['Costs', ['inventory_report','model_report','cost_report'].map(type => ({type}))]
  ].map(([id, steps]) => ({id,steps,name:stText('preset'+id)}));
}

const flowOps = ['equals','not_equals','contains','not_contains'];
function flowTemplate(doc) {
  const check = ok => { if (!ok) throw new Error('invalid_flow_file'); };
  const fields = (obj,keys) => check(obj && typeof obj === 'object' && !Array.isArray(obj)
    && Object.keys(obj).every(key => keys.includes(key)));
  fields(doc,['format','version','name','steps','budget_usd','retry_policy']);
  const {name,steps} = doc;
  check(doc.format === 'ai-switch.workflow' && [1,2].includes(doc.version));
  let advanced = 'retry_policy' in doc;
  check(typeof name === 'string' && name.trim() && name.length <= 120 && !/[\r\n\0]/.test(name));
  check(Array.isArray(steps) && steps.length >= 2 && steps.length <= 12);
  const reports = stReport(steps[0]?.type);
  check(!reports || !advanced);
  const unique = new Set();
  const policy = doc.retry_policy === undefined ? {max_attempts:1} : doc.retry_policy;
  fields(policy,['max_attempts']);
  check(Number.isInteger(policy.max_attempts) && policy.max_attempts >= 1 && policy.max_attempts <= 2);
  steps.forEach((step,i) => {
    const kind = step?.type;
    if (reports) {
      fields(step,['type']);
      check(stReport(kind) && scheduledSupportedTypes.includes(kind));
    } else {
      check(i ? ['transform','image_prompt','image','speak'].includes(kind) : kind === 'text');
      const keys = ['type'];
      if ('fallback' in step) {
        advanced = true; keys.push('fallback');
        check(step.fallback === true);
      }
      if (i) {
        keys.push('source');
        const source = n => check(Number.isInteger(n) && n > 0 && n <= i && flowText(steps[n-1].type));
        source(step.source);
        if ('extra_source' in step && flowText(kind)) {
          advanced = true; keys.push('extra_source'); source(step.extra_source);
          check(step.prompt.split('{{extra}}').length === 2);
        }
        if ('when' in step) {
          advanced = true; keys.push('when');
          fields(step.when,['source','op','value']); source(step.when.source);
          const {op,value} = step.when;
          check(flowOps.includes(op) && typeof value === 'string' && value.trim() && value.length <= 500 && !/[\r\n\0]/.test(value));
        }
      } else if ('batch' in step) {
        advanced = true; keys.push('batch');
        check(step.batch === true && step.prompt.split('{{item}}').length === 2);
      }
      if (flowText(kind)) {
        keys.push('prompt');
        check(typeof step.prompt === 'string' && step.prompt.trim() && !step.prompt.includes('\0'));
        if (i) check(step.prompt.split('{{content}}').length === 2);
      }
      fields(step,keys);
    }
    if (!flowText(kind)) {
      check(!unique.has(kind));
      unique.add(kind);
    }
  });
  check(doc.version === (advanced ? 2 : 1));
  const budget = doc.budget_usd === undefined ? 0 : doc.budget_usd;
  check(typeof budget === 'number' && Number.isFinite(budget) && budget >= 0 && budget <= 1000000
    && Number(budget.toFixed(6)) === budget);
  return {name:name.trim(),steps:steps.map(({batch,fallback,...s}) => {
      if (batch) s.items = [];
      if (fallback) s.fallback = {};
      return s;
    }),
    budget_usd:budget,retry_policy:{max_attempts:policy.max_attempts}};
}

function flowExport(name, steps, config) {
  // Explicit projection: never serialize the scheduled task, bindings or runs.
  const retryPolicy = config.retry_policy?.max_attempts || 1;
  const version = steps.some(s => s.items || s.when || 'extra_source' in s || s.fallback) || retryPolicy > 1 ? 2 : 1;
  const doc = {format:'ai-switch.workflow',version,name:name.trim(),steps:steps.map(step => {
    const item = {type:step.type};
    if (flowText(step.type)) item.prompt = step.prompt;
    if (step.items) item.batch = true;
    if ('extra_source' in step) item.extra_source = step.extra_source;
    if (step.when) item.when = step.when;
    if (step.fallback) item.fallback = true;
    if (!stReport(step.type) && step.type !== 'text') item.source = step.source ?? 1;
    return item;
  })};
  const budget = config.budget_usd;
  if (budget) doc.budget_usd = budget;
  if (retryPolicy > 1) doc.retry_policy = {max_attempts: retryPolicy};
  try { flowTemplate(doc); }
  catch { showToast(stText('flowIncomplete'),'error'); return; }
  const file = new Blob([JSON.stringify(doc,null,2)], {type:'application/json'});
  if (file.size > flowFileLimit) { showToast(stText('flowFileSize'),'error'); return; }
  const link = document.createElement('a');
  link.download = doc.name.replace(/[\\/:*?"<>|]/g,'-') + '.workflow.json';
  link.href = URL.createObjectURL(file);
  link.click();
  setTimeout(() => URL.revokeObjectURL(link.href), 30000);
}

function flowOpenDraft(draft, fromEditor=false) {
  if (!workflowView || stEl('Save').disabled) return;
  if (!fromEditor && flowDirty && !confirm(stText('flowReplace'))) return;
  editScheduledTask(null,draft);
  flowDirty = true;
  stEl('EditorTitle').textContent = stText('flowDraft');
  stEl('EditorTitle').scrollIntoView({block:'start'});
}

function flowCopy({name,steps,output_dir,schedule,daily_time,interval_minutes,timezone,budget_usd,retry_policy}, fromEditor=false) {
  const suffix = ' · ' + stText('flowCopy');
  flowOpenDraft({name:name.slice(0,120-suffix.length)+suffix,steps,output_dir,schedule,
    daily_time,interval_minutes,timezone,budget_usd,retry_policy}, fromEditor);
}

function flowLibrary() {
  const root = stEl('Library');
  if (root.dataset.lang === CURRENT_LANG) return;
  if (!root.childElementCount) {
    stEl('Form').addEventListener('input', () => { if (workflowView) flowDirty = true; });
  }
  root.dataset.lang = CURRENT_LANG;
  const head = gwNode('div',null,'scheduled-actions');
  const input = gwNode('input'); input.type = 'file'; input.hidden = true; input.accept = '.json,application/json';
  const status = gwNode('p',null,'form-hint'); status.role = 'alert';
  input.onchange = async () => {
    const file = input.files[0]; input.value = ''; status.textContent = '';
    if (!file) return;
    if (file.size > flowFileLimit) { status.textContent = stText('flowFileSize'); return; }
    let draft;
    try { draft = flowTemplate(JSON.parse(await file.text())); }
    catch { status.textContent = stText('flowFileError'); return; }
    flowOpenDraft(draft);
  };
  head.append(gwNode('h3', stText('flowLibrary')),gwButton(stText('flowImport'), () => input.click()),input);
  const grid = gwNode('div'); grid.id = 'flowPresets';
  for (const {id,name,steps} of flowPresets()) {
    const button = gwButton(name, () => flowOpenDraft({name,steps}));
    button.dataset.preset = id;
    button.append(gwNode('small',steps.map(s => stText(s.type)).join(' → ')));
    grid.append(button);
  }
  root.replaceChildren(head,gwNode('p',stText('flowLibraryHint'),'form-hint'),status,grid);
}

function flowLinks(step) {
  const links = [];
  if ('source' in step) links.push([step,'source']);
  if ('extra_source' in step) links.push([step,'extra_source']);
  if (step.when) links.push([step.when,'source']);
  return links;
}

function flowControls(box,step,inputs,brief,draw) {
  const toggle = (key,checked,change) => {
    const label = gwNode('label',null,'scheduled-enabled');
    const control = gwNode('input'); control.type = 'checkbox'; control.checked = checked;
    control.dataset.control = key;
    control.onchange = () => { change(control.checked); draw(); };
    label.append(control,gwNode('span',stText(key))); box.append(label);
  };
  function sourceField(key,value,change) {
    const options = value ? inputs : [['',stText('error.invalid_source')],...inputs];
    const select = gwSelect(options,value || ''); select.required = true; select.dataset.control = key;
    select.onchange = () => { change(Number(select.value)); draw(); };
    gwField(box,stText(key),select);
  }
  function variable(on,token) {
    if (on && !step.prompt.includes(token)) step.prompt = (step.prompt + '\n\n' + token).trim();
    if (!on) step.prompt = step.prompt.replace(token,'').trim();
  }
  if (step.type === 'text') {
    toggle('batchMode',!!step.items,on => {
      if (on) step.items = []; else delete step.items;
      variable(on,'{{item}}');
    });
    if (step.items) {
      const rows = gwField(box,stText('batchLines'),gwNode('textarea'));
      rows.dataset.control = 'items'; rows.rows = 4; rows.required = true;
      rows.value = step.items.join('\n');
      rows.oninput = () => {
        step.items = rows.value.split('\n').map(s => s.trim()).filter(Boolean);
        rows.setCustomValidity(step.items.length && step.items.length <= 100 ? '' : stText('error.invalid_batch'));
      };
      rows.oninput();
    }
    return;
  }
  if (brief) {
    toggle('extraMode','extra_source' in step,on => {
      if (on) step.extra_source = inputs.find(([n]) => n !== (step.source || 1))?.[0] || 1;
      else delete step.extra_source;
      variable(on,'{{extra}}');
    });
    if ('extra_source' in step) sourceField('extraSource',step.extra_source,n => { step.extra_source = n; });
  }
  toggle('conditionMode',!!step.when,on => {
    if (on) step.when = {source:step.source || 1,op:'equals',value:''}; else delete step.when;
  });
  if (step.when) {
    sourceField('conditionSource',step.when.source,n => { step.when.source = n; });
    const op = gwSelect(flowOps.map(k => [k,stText(k)]),step.when.op);
    op.onchange = () => { step.when.op = op.value; };
    gwField(box,stText('conditionOp'),op);
    const value = gwField(box,stText('conditionValue'),gwNode('input'));
    value.required = true; value.maxLength = 500; value.value = step.when.value;
    value.oninput = () => {
      step.when.value = value.value;
      value.setCustomValidity(value.value.trim() ? '' : stText('error.invalid_condition'));
    };
    value.oninput();
  }
}

function flowGraph(steps, first, move) {
  const area = gwNode('div');
  area.append(gwNode('p', stText(first ? 'flowGraphHint' : 'flowOrderHint'),'form-hint'));
  const graph = gwNode('div'); graph.id = 'flowGraph'; area.append(graph);
  const svg = document.createElementNS('http://www.w3.org/2000/svg','svg');
  svg.setAttribute('aria-hidden','true'); graph.append(svg);
  let dragging = null;
  steps.forEach((step,i) => {
    const source = first ? (step.source ?? 1) : i;
    const node = gwButton(`#${i+1} · ${stText(step.type)}`, () => {
      const row = stEl('Flow').querySelector(`[data-step="${i+1}"]`);
      row.scrollIntoView({block:'center'});
      row.querySelector('select').focus({preventScroll:true});
    });
    node.dataset.node = i+1;
    const missing = flowLinks(step).some(([obj,key]) => !obj[key]);
    if (i && !missing) {
      // One 40px lane per node. Longer links take the outer tracks.
      const sources = new Set([source,step.extra_source,step.when?.source].filter(Boolean));
      for (const n of sources) {
        const line = document.createElementNS(svg.namespaceURI,'path');
        const y = (n-1)*40+20, end = i*40+20, x = 39-(i+1-n)*3;
        line.setAttribute('d',`M48 ${y} H${x} V${end} H47 m-5 -4 l5 4 -5 4`);
        svg.append(line);
      }
      if (first) node.append(gwNode('small',`← #${source}` + (step.extra_source ? ` + #${step.extra_source}` : '') + (step.when ? ` IF #${step.when.source}` : '')));
    } else if (i) {
      node.setAttribute('aria-invalid','true');
      node.append(gwNode('small',stText('flowMissing')));
    }
    if (i >= first) {
      node.draggable = true;
      node.ondragstart = event => {
        dragging = i;
        event.dataTransfer.effectAllowed = 'move';
        event.dataTransfer.setData('application/x-ai-switch-step',String(i));
      };
      node.ondragover = event => {
        if (dragging === null || dragging === i) return;
        event.preventDefault(); node.dataset.over = '1';
      };
      node.ondragleave = () => { delete node.dataset.over; };
      node.ondragend = () => {
        dragging = null;
        graph.querySelectorAll('[data-over]').forEach(el => { delete el.dataset.over; });
      };
      node.ondrop = event => {
        event.preventDefault();
        if (dragging !== null && dragging !== i) move(dragging,i);
        dragging = null;
      };
    }
    graph.append(node);
  });
  return area;
}
