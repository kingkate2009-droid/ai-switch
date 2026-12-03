const active = new Map();

chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
  if (message?.type === 'AI_SWITCH_GET_ORIGINS') {
    chrome.permissions.getAll().then(permission => sendResponse({origins: permission.origins || []}))
      .catch(() => sendResponse({origins: []}));
    return true;
  }
  if (message?.type === 'AI_SWITCH_RUN') {
    runTask(message.task, message.bridgeTabId ?? sender.tab?.id).then(sendResponse).catch(() => sendResponse({ok: false}));
    return true;
  }
  if (message?.type === 'AI_SWITCH_CLICKED' && message.id && typeof message.candidateKey === 'string') {
    (async () => {
      const persisted = await chrome.storage.session.get('activeTasks');
      const tasks = persisted.activeTasks || {};
      const task = active.get(message.id) ?? tasks[message.id];
      if (!task) { sendResponse({ok: false}); return; }
      task.clickedButtons ||= [];
      if (!task.clickedButtons.includes(message.candidateKey)) task.clickedButtons.push(message.candidateKey);
      active.set(message.id, task);
      tasks[message.id] = {...tasks[message.id], ...task, clickedButtons: task.clickedButtons};
      await chrome.storage.session.set({activeTasks: tasks});
      sendResponse({ok: true});
    })().catch(() => sendResponse({ok: false}));
    return true;
  }
  if (message?.type === 'AI_SWITCH_RESULT' && message.id) {
    (async () => {
      const persisted = await chrome.storage.session.get('activeTasks');
      const task = active.get(message.id) ?? persisted.activeTasks?.[message.id];
      const bridgeTabId = task?.bridgeTabId ?? sender.tab?.id;
      if (bridgeTabId == null) return;
      let saved = false;
      try {
        const acknowledgement = await chrome.tabs.sendMessage(bridgeTabId, {
          type: 'AI_SWITCH_UPDATE', id: message.id, result: message.result
        });
        saved = acknowledgement?.ok === true;
      } catch (_) { /* Keep a successful check-in tab open if status persistence failed. */ }
      const terminal = ['success', 'done', 'failed', 'unverified', 'cancelled'].includes(message.result?.status);
      if (terminal) {
        active.delete(message.id);
        delete persisted.activeTasks?.[message.id];
      } else if (persisted.activeTasks?.[message.id]) {
        persisted.activeTasks[message.id].clicked = Boolean(message.result?.clicked || persisted.activeTasks[message.id].clicked);
        const current = active.get(message.id);
        if (current) current.clicked = persisted.activeTasks[message.id].clicked;
      }
      await chrome.storage.session.set({activeTasks: persisted.activeTasks || Object.fromEntries(active)});
      const outcome = message.result?.status;
      const unsupported = outcome === 'unverified' && message.result?.code === 'button_timeout';
      if (saved && (['success', 'done', 'failed'].includes(outcome) || unsupported)
          && task?.siteTabId != null) {
        await chrome.tabs.remove(task.siteTabId).catch(() => {});
      }
    })().catch(() => {});
    return true;
  }
  if (message?.type === 'AI_SWITCH_STOP' && message.id) {
    stopTask(message.id);
  }
});

async function stopTask(id) {
  const persisted = await chrome.storage.session.get('activeTasks');
  const tasks = persisted.activeTasks || {};
  const task = active.get(id) ?? tasks[id];
  if (task?.siteTabId != null) {
    await chrome.tabs.sendMessage(task.siteTabId, {type: 'AI_SWITCH_STOP', id}).catch(() => {});
    await chrome.tabs.remove(task.siteTabId).catch(() => {});
  }
  active.delete(id);
  delete tasks[id];
  await chrome.storage.session.set({activeTasks: tasks});
}

async function runTask(task, bridgeTabId) {
  if (!task || !bridgeTabId || !/^https?:\/\//i.test(task.url || '')) return {ok: false};
  if (active.has(task.id)) return {ok: true, duplicate: true};
  active.set(task.id, {bridgeTabId, siteTabId: null});
  await chrome.storage.session.set({activeTasks: Object.fromEntries(active)});
  const site = new URL(task.url);
  const origin = site.protocol + '//' + site.hostname + '/*';
  const granted = await chrome.permissions.contains({origins: [origin]});
  if (!granted) {
    active.delete(task.id);
    await chrome.storage.session.set({activeTasks: Object.fromEntries(active)});
    return {ok: false, needsPermission: true, origin};
  }
  chrome.tabs.sendMessage(bridgeTabId, {type: 'AI_SWITCH_UPDATE', id: task.id,
    result: {status: 'opening', clicked: false}}).catch(() => {});
  const bridgeTab = await chrome.tabs.get(bridgeTabId);
  const tab = await chrome.tabs.create({active: true, windowId: bridgeTab.windowId});
  const siteTabId = tab.id;
  active.set(task.id, {bridgeTabId, siteTabId});
  active.get(task.id).ready = false;
  await chrome.storage.session.set({activeTasks: Object.fromEntries(active)});
  const tabLoaded = new Promise((resolve, reject) => {
    const timeout = setTimeout(() => { chrome.tabs.onUpdated.removeListener(listener); reject(new Error('tab load timeout')); }, 30_000);
    function listener(id, info) {
      if (id !== siteTabId || info.status !== 'complete') return;
      clearTimeout(timeout);
      chrome.tabs.onUpdated.removeListener(listener);
      resolve();
    }
    chrome.tabs.onUpdated.addListener(listener);
    chrome.tabs.update(siteTabId, {url: task.url})
      .catch(error => { clearTimeout(timeout); chrome.tabs.onUpdated.removeListener(listener); reject(error); });
  });
  try {
    await tabLoaded;
    if (task.script) {
      const [execution] = await chrome.scripting.executeScript({target: {tabId: siteTabId}, func: async (source, jobId) => {
        let clicked = false;
        const click = async selector => {
          const matches = [...document.querySelectorAll(selector)].filter(element => {
            const style = getComputedStyle(element);
            return !element.disabled && style.display !== 'none' && style.visibility !== 'hidden' && element.getClientRects().length > 0;
          });
          if (matches.length !== 1) throw new Error('selector_not_unique');
          const armed = await chrome.runtime.sendMessage({type: 'AI_SWITCH_CLICKED', id: jobId,
            candidateKey: 'custom-script:' + selector});
          if (!armed?.ok) throw new Error('click_latch_failed');
          clicked = true;
          matches[0].click();
        };
        try {
          const run = new Function('click', 'return (async function(){\n' + source + '\n}).call(globalThis)');
          const result = await run(click);
          return result && typeof result === 'object' ? {...result, clicked} : {status: 'unverified', code: 'script_no_result', clicked};
        } catch (_) { return {status: 'failed', code: 'script_error', clicked}; }
      }, args: [task.script, task.id]});
      const outcome = execution?.result || {status: 'unverified', code: 'script_no_result'};
      let terminalStatus = ['success', 'done', 'failed', 'unverified'].includes(outcome.status)
        ? outcome.status : 'unverified';
      if (terminalStatus === 'success' && !outcome.clicked) terminalStatus = 'unverified';
      let saved = false;
      try {
        const acknowledgement = await chrome.tabs.sendMessage(bridgeTabId, {type: 'AI_SWITCH_UPDATE', id: task.id,
          result: {status: terminalStatus, code: String(outcome.code || 'script_result').slice(0, 48), clicked: Boolean(outcome.clicked)}});
        saved = acknowledgement?.ok === true;
      } catch (_) {}
      const persisted = await chrome.storage.session.get('activeTasks');
      delete persisted.activeTasks?.[task.id];
      active.delete(task.id);
      await chrome.storage.session.set({activeTasks: persisted.activeTasks || {}});
      if (saved && ['success', 'done', 'failed'].includes(terminalStatus)) await chrome.tabs.remove(siteTabId).catch(() => {});
      return {ok: true, script: true};
    }
    await chrome.scripting.executeScript({target: {tabId: siteTabId}, files: ['site.js']});
    const current = active.get(task.id);
    if (current) {
      current.ready = true;
      const persisted = await chrome.storage.session.get('activeTasks');
      persisted.activeTasks ||= {};
      persisted.activeTasks[task.id] = {...current};
      await chrome.storage.session.set({activeTasks: persisted.activeTasks});
    }
    await chrome.tabs.sendMessage(siteTabId, {type: 'AI_SWITCH_CHECKIN', id: task.id});
    return {ok: true};
  } catch (_) {
    let saved = false;
    try {
      const acknowledgement = await chrome.tabs.sendMessage(bridgeTabId, {
        type: 'AI_SWITCH_UPDATE', id: task.id,
        result: {status: 'failed', code: 'page_open_failed'}
      });
      saved = acknowledgement?.ok === true;
    } catch (_) { /* leave the tab open if failure persistence is uncertain */ }
    active.delete(task.id);
    const persisted = await chrome.storage.session.get('activeTasks');
    delete persisted.activeTasks?.[task.id];
    await chrome.storage.session.set({activeTasks: persisted.activeTasks || {}});
    if (saved) await chrome.tabs.remove(siteTabId).catch(() => {});
    return {ok: false};
  }
}

// A successful check-in may navigate/reload its tab. Reattach the observer
// after each document load and carry forward per-candidate click latches.
chrome.tabs.onUpdated.addListener(async (tabId, changeInfo) => {
  if (changeInfo.status !== 'complete') return;
  const persisted = await chrome.storage.session.get('activeTasks');
  const tasks = persisted.activeTasks || {};
  for (const [id, task] of Object.entries(tasks)) {
    if (task.siteTabId !== tabId || !task.ready || task.reinjecting) continue;
    active.set(id, task);
    task.reinjecting = true;
    try {
      await chrome.scripting.executeScript({target: {tabId}, files: ['site.js']});
       await chrome.tabs.sendMessage(tabId, {type: 'AI_SWITCH_CHECKIN', id, clickedButtons: task.clickedButtons || []});
    } catch (_) {
      // Keep the current task tab available if it cannot be observed again.
    } finally {
      task.reinjecting = false;
    }
  }
});

chrome.tabs.onRemoved.addListener(async tabId => {
  const persisted = await chrome.storage.session.get('activeTasks');
  const tasks = persisted.activeTasks || {};
  for (const [id, value] of Object.entries(tasks)) {
    if (value.siteTabId !== tabId) continue;
    chrome.tabs.sendMessage(value.bridgeTabId, {type: 'AI_SWITCH_UPDATE', id,
      result: {status: 'cancelled', code: 'browser_closed'}}).catch(() => {});
    delete tasks[id];
    active.delete(id);
  }
  await chrome.storage.session.set({activeTasks: tasks});
});
