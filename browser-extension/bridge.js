// Same-origin bridge: API calls inherit the user's AI Switch login cookie.
chrome.runtime.onMessage.addListener((message, _sender, sendResponse) => {
  if (message?.type === 'AI_SWITCH_SITES') {
    fetch('/api/checkin/browser/extension/sites', {credentials: 'same-origin'})
      .then(async response => ({ok: response.ok, body: await response.json()}))
      .then(sendResponse).catch(() => sendResponse({ok: false}));
    return true;
  }
  if (message?.type === 'AI_SWITCH_UPDATE' && typeof message.id === 'string') {
    updateJob(message.id, message.result).then(sendResponse).catch(() => sendResponse({ok: false}));
    return true;
  }
  if (message?.type === 'AI_SWITCH_RESULT' && typeof message.id === 'string') {
    updateJob(message.id, message.result).then(sendResponse).catch(() => sendResponse({ok: false}));
    return true;
  }
  if (message?.type === 'AI_SWITCH_CANCEL' && typeof message.id === 'string') {
    updateJob(message.id, {status: 'cancelled', code: 'cancelled'}).then(sendResponse).catch(() => sendResponse({ok: false}));
    return true;
  }
  if (message?.type === 'AI_SWITCH_POLL') {
    pollCheckinTasks();
    sendResponse({ok: true});
  }
});

async function updateJob(id, result) {
  const response = await fetch('/api/checkin/browser/jobs/' + encodeURIComponent(id) + '/extension-update', {
    method: 'POST', credentials: 'same-origin', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(result || {})
  });
  return {ok: response.ok};
}

let polling = false;
async function pollCheckinTasks() {
  if (polling) return;
  polling = true;
  try {
    const permission = await chrome.runtime.sendMessage({type: 'AI_SWITCH_GET_ORIGINS'});
    const response = await fetch('/api/checkin/browser/extension/next', {
      method: 'POST', credentials: 'same-origin', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({origins: permission?.origins || []})
    });
    const answer = await response.json();
    for (const id of answer.cancel_ids || []) {
      chrome.runtime.sendMessage({type: 'AI_SWITCH_STOP', id});
      chrome.runtime.sendMessage({type: 'AI_SWITCH_CANCEL', id});
    }
    if (!response.ok || !answer.task) return;
    chrome.runtime.sendMessage({type: 'AI_SWITCH_RUN', task: answer.task}).then(result => {
      if (result?.needsPermission) updateJob(answer.task.id, {status: 'needs_permission', code: 'needs_permission'});
    }).catch(() => {});
  } catch (_) {
    // The status UI remains authoritative; transient bridge failures retry.
  } finally {
    polling = false;
  }
}

setTimeout(pollCheckinTasks, 1000);
setInterval(pollCheckinTasks, 3000);
