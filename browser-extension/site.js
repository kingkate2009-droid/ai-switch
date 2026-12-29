(() => {
if (globalThis.__AI_SWITCH_CHECKIN_SITE_LOADED__) return;
globalThis.__AI_SWITCH_CHECKIN_SITE_LOADED__ = true;

const BUTTON = /签到|簽到|check[\s-]?in/i;
// Require today's completion: calendar legends/history saying only "已签到"
// or "已连续签到" do not prove that today's reward has been claimed.
const DONE = /(?:今日|今天)\s*(?:已经|已經|已)\s*(?:领取|領取|签到|簽到)|already\s+checked\s+in(?:\s+today)?|checked\s+in\s+today|(?:already\s+)?claimed\s+today/i;
const DONE_LABEL = /(?:^|\n)\s*(?:checked\s+in|today\s+you\s+(?:have\s+)?checked\s+in)\s*[.!]?\s*(?:\n|$)/im;
const DONE_CONTROL = /^(?:(?:今日|今天)\s*)?(?:已经|已經|已)\s*(?:签到|簽到)(?:\s*[✓✔✅！!。.])?$|^(?:already\s+)?checked\s+in(?:\s+today)?[.!]?$/i;
const SUCCESS = /(?:签到|簽到).{0,32}(?:成功|完成|已完成)|(?:成功|完成).{0,32}(?:签到|簽到)|(?:check[\s-]?in|sign[\s-]?in).{0,48}(?:success(?:ful(?:ly)?)?|completed|done)|(?:success(?:ful(?:ly)?)?|completed|done).{0,48}(?:check[\s-]?in|sign[\s-]?in)/i;
const FAILURE = /(?:签到|簽到).{0,32}(?:失败|失敗)|(?:failed|failure|error).{0,48}(?:check[\s-]?in|sign[\s-]?in)|(?:check[\s-]?in|sign[\s-]?in).{0,48}(?:failed|failure|error)/i;
const CLOSE_ANNOUNCEMENT = /^(?:×|✕|✖|关闭|關閉|关闭公告|關閉公告|知道了|我知道了|了解|我知道|close|dismiss|got it|acknowledge)$/i;
const CLOSE_CONTROL = /(?:^|[\s_-])(?:close|dismiss|modal-close|popup-close)(?:$|[\s_-])/i;
const CAPTCHA_TEXT = /人机(?:验证|检测)|人機(?:驗證|檢測)|安全验证|安全驗證|完成验证|完成驗證|请验证|請驗證|captcha|human verification|security verification|prove you are human/i;
const CAPTCHA_PASS = /验证通过|驗證通過|验证成功|驗證成功|verification passed|verification successful|challenge passed/i;
const CAPTCHA_ACTION = /^(?:确认|確認|确定|確定|验证|驗證|继续|繼續|重新检测|重新檢測|重新验证|重新驗證|重试|重試|再试一次|再試一次|confirm|verify|continue|retry|try again|recheck)$/i;
const stopped = new Set();
const running = new Set();

function rendered(element) {
  if (!element || element.closest('[aria-hidden="true"], [hidden]')) return false;
  const view = element.ownerDocument.defaultView;
  if (!view || !element.getClientRects().length) return false;
  for (let node = element; node; node = node.parentElement) {
    const style = view.getComputedStyle(node);
    if (style.display === 'none' || style.visibility === 'hidden' || Number(style.opacity || 1) === 0) return false;
  }
  return true;
}

function visible(element) {
  return !!element && !element.disabled && rendered(element);
}

function visibleDocuments() {
  const documents = [];
  function visit(doc, prefix, depth) {
    if (depth > 4 || documents.length >= 32) return;
    documents.push({doc, prefix});
    const occurrences = new Map();
    for (const frame of doc.querySelectorAll('iframe')) {
      // DOM access is deliberately same-origin only. Do not grant permissions,
      // read URL query tokens, or inject scripts into third-party frames.
      const identity = frame.id ? `id:${frame.id}` : frame.name ? `name:${frame.name}` : 'iframe';
      const occurrence = occurrences.get(identity) || 0;
      occurrences.set(identity, occurrence + 1);
      if (!rendered(frame)) continue;
      try {
        const child = frame.contentDocument;
        if (child?.body) visit(child, `${prefix}frame:${identity}#${occurrence}/`, depth + 1);
      } catch (_) { /* Cross-origin/sandboxed frames are left for the user. */ }
    }
  }
  visit(document, '', 0);
  return documents;
}

function pageResultText(doc = document) {
  // Disabled controls can be the authoritative "already checked in" state.
  // Read rendered text nodes, including text next to nested icons/spans, rather
  // than only childless, actionable elements. Never read hidden/template text.
  if (!doc.body) return '';
  const walker = doc.createTreeWalker(doc.body, NodeFilter.SHOW_TEXT);
  const parts = [];
  while (walker.nextNode()) {
    const node = walker.currentNode;
    const parent = node.parentElement;
    if (!node.textContent.trim() || !parent || parent.closest('script,style,noscript,template')) continue;
    if (!rendered(parent)) continue;
    parts.push(node.textContent.trim());
  }
  return parts.join('\n');
}

function activeAnnouncement(doc = document) {
  const dialogs = [...doc.querySelectorAll(
    '[aria-modal="true"], [role="dialog"], [role="alertdialog"], dialog[open], '
      + '.ant-modal, .el-dialog, .modal.show, [class*="modal" i], [class*="dialog" i], '
      + '[class*="popup" i], [class*="announcement" i], [class*="notice" i]'
  )].filter(element => {
    if (!visible(element)) return false;
    if (element.matches('[aria-modal="true"], [role="dialog"], [role="alertdialog"], dialog[open]')) return true;
    const style = doc.defaultView.getComputedStyle(element);
    const zIndex = Number.parseInt(style.zIndex, 10);
    return ['fixed', 'absolute'].includes(style.position) && Number.isFinite(zIndex) && zIndex > 0;
  });
  // Use the outermost visible modal so nested controls are considered once.
  return dialogs.find(dialog => !dialogs.some(other => other !== dialog && other.contains(dialog))) || null;
}

function dismissAnnouncement(dialog) {
  const controls = [...dialog.querySelectorAll('button, [role="button"], a')].filter(visible);
  const explicit = controls.filter(control => {
    const labels = [control.innerText, control.getAttribute('aria-label'), control.getAttribute('title')]
      .filter(Boolean).join(' ').trim();
    const classes = typeof control.className === 'string' ? control.className : '';
    return CLOSE_ANNOUNCEMENT.test(labels) || CLOSE_CONTROL.test(classes);
  });
  if (explicit.length !== 1) return false;
  explicit[0].click();
  return true;
}

function checkinCandidates(doc = document, prefix = '') {
  const buttons = [...doc.querySelectorAll('button,a,[role=button],input[type="button"],input[type="submit"]')]
    .filter(el => {
      if (!visible(el)) return false;
      const label = [el.innerText, el.textContent, el.value, el.getAttribute('aria-label'), el.getAttribute('title')]
        .filter(Boolean).join(' ').trim();
      return BUTTON.test(label);
    })
    .filter((el, _index, all) => !all.some(other => other !== el && other.contains(el)));
  const occurrences = new Map();
  return buttons.map(el => {
    const label = [el.innerText, el.textContent, el.value, el.getAttribute('aria-label'), el.getAttribute('title')]
      .filter(Boolean).join(' ').trim().replace(/\s+/g, ' ').toLowerCase();
    const identity = el.id ? `id:${el.id}` : el.getAttribute('name') ? `name:${el.getAttribute('name')}`
      : el.getAttribute('href') ? `href:${el.getAttribute('href')}` : `label:${label}`;
    const occurrence = occurrences.get(identity) || 0;
    occurrences.set(identity, occurrence + 1);
    return {el, key: `${prefix}${identity}#${occurrence}`};
  });
}

function completedCheckinControl(doc) {
  // Context matters: a calendar legend or old history is not a daily action.
  return [...doc.querySelectorAll('button,[role="button"],input[type="button"],input[type="submit"]')]
    .some(el => rendered(el) && [el.innerText, el.textContent, el.value,
      el.getAttribute('aria-label'), el.getAttribute('title')]
      .some(label => DONE_CONTROL.test(String(label || '').trim().replace(/\s+/g, ' ').replace(/^[✓✔✅]\s*/, ''))));
}

function humanChallenge(doc = document) {
  const widgets = [...doc.querySelectorAll(
    'iframe[src*="challenges.cloudflare.com"], iframe[title*="captcha" i], iframe[src*="captcha" i], '
      + '.g-recaptcha, .h-captcha, .cf-turnstile, [data-sitekey], [class*="captcha" i], [id*="captcha" i]'
  )].filter(visible);
  const dialogs = [...doc.querySelectorAll('[aria-modal="true"], [role="dialog"], [role="alertdialog"], dialog[open], [class*="modal" i], [class*="dialog" i]')]
    .filter(visible);
  const textDialog = dialogs.find(el => CAPTCHA_TEXT.test(el.innerText || el.textContent || ''));
  let root = textDialog || widgets.map(el => el.closest('[aria-modal="true"], [role="dialog"], [role="alertdialog"], dialog, section, form, [class*="modal" i], [class*="captcha" i]') || el)[0] || null;
  const text = (root?.innerText || root?.textContent || '').trim();
  const hasWidget = widgets.length > 0;
  if (!root && CAPTCHA_TEXT.test(doc.body?.innerText || '')) root = doc.body;
  const active = (hasWidget || (root && CAPTCHA_TEXT.test(text))) && !CAPTCHA_PASS.test(text);
  return active ? {root, text} : null;
}

function challengeAction(challenge, clickedButtons) {
  const controls = [...challenge.root.querySelectorAll('button,[role="button"],input[type="button"],input[type="submit"]')].filter(visible);
  const actions = controls.map(control => {
    const label = [...new Set([control.innerText, control.textContent, control.value, control.getAttribute('aria-label'), control.getAttribute('title')]
      .filter(Boolean).map(value => value.trim().replace(/\s+/g, ' ')))].join(' ');
    const key = `human-check:${label.toLowerCase()}|${challenge.text.toLowerCase()}`;
    return {control, label, key};
  }).filter(action => CAPTCHA_ACTION.test(action.label) && !clickedButtons.has(action.key));
  return actions.length === 1 ? actions[0] : null;
}

chrome.runtime.onMessage.addListener(message => {
  if (message?.type === 'AI_SWITCH_CHECKIN') checkin(message.id, message.clickedButtons || [], !!message.manualChallenge);
  if (message?.type === 'AI_SWITCH_STOP') stopped.add(message.id);
});

async function checkin(id, clickedBefore = [], manualChallenge = false) {
  if (running.has(id)) return;
  running.add(id);
  const clickedButtons = new Set(clickedBefore);
  const hasClicked = () => clickedButtons.size > 0;
  let lastAttention = '';
  let lastHeartbeat = 0;
  let lastWaitingReport = 0;
  let lastVerifyHeartbeat = 0;
  let lastAnnouncementReport = 0;
  const initialText = visibleDocuments().map(({doc}) => pageResultText(doc)).join('\n');
  const settleUntil = Date.now() + 5000;
  let deadline = Date.now() + 600_000;
  while (Date.now() < deadline) {
    if (stopped.has(id)) return report(id, 'cancelled', 'cancelled', hasClicked());
    const contexts = visibleDocuments();
    const visibleText = contexts.map(({doc}) => pageResultText(doc)).join('\n');
    const challenge = contexts.map(({doc}) => humanChallenge(doc)).find(Boolean);
    if (challenge) {
      lastAttention = 'needs_captcha';
      deadline = Date.now() + 600_000;
      const action = manualChallenge ? null : challengeAction(challenge, clickedButtons);
      if (action) {
        const armed = await chrome.runtime.sendMessage({type: 'AI_SWITCH_CLICKED', id, candidateKey: action.key});
        if (!armed?.ok) return finish(id, 'failed', 'click_latch_failed', hasClicked());
        clickedButtons.add(action.key);
        action.control.click();
      }
      if (Date.now() - lastHeartbeat > 5000) {
        chrome.runtime.sendMessage({type: 'AI_SWITCH_RESULT', id, result: {
          status: 'needs_captcha', code: action ? 'captcha_action_submitted' : 'captcha_waiting', clicked: hasClicked()
        }});
        lastHeartbeat = Date.now();
      }
      await new Promise(resolve => setTimeout(resolve, 700));
      continue;
    }
    // Let dynamically rendered pages settle before interpreting result text or
    // activating any check-in control. Challenge handling above remains live.
    if (Date.now() < settleUntil) {
      if (Date.now() - lastWaitingReport > 3000) {
        chrome.runtime.sendMessage({type: 'AI_SWITCH_RESULT', id, result: {
          status: 'waiting_button', code: 'page_settling', clicked: hasClicked()
        }});
        lastWaitingReport = Date.now();
      }
      await new Promise(resolve => setTimeout(resolve, 300));
      continue;
    }
    if (FAILURE.test(visibleText)) return finish(id, 'failed', 'site_rejected', hasClicked());
    // Some check-in pages keep the claim button visible after today's quota is
    // used. A clear already-checked-in message must win before button clicks.
    if (DONE.test(visibleText) || DONE_LABEL.test(visibleText) || contexts.some(({doc}) => completedCheckinControl(doc))) {
      return finish(id, hasClicked() ? 'success' : 'done', 'verified_today', hasClicked());
    }
    const candidates = contexts.flatMap(({doc, prefix}) => checkinCandidates(doc, prefix));
    const next = candidates.find(candidate => !clickedButtons.has(candidate.key));
    if (!next && hasClicked() && SUCCESS.test(visibleText) && (clickedBefore.length > 0 || visibleText !== initialText)) {
      return finish(id, 'success', 'verified_message', true);
    }
    if (hasClicked() && Date.now() - lastVerifyHeartbeat > 5000) {
      chrome.runtime.sendMessage({type: 'AI_SWITCH_RESULT', id, result: {status: 'verifying', clicked: true}});
      lastVerifyHeartbeat = Date.now();
    }
    {
      const announcement = contexts.map(({doc}) => activeAnnouncement(doc)).find(Boolean);
      if (announcement) {
        deadline = Date.now() + 600_000;
        if (dismissAnnouncement(announcement)) {
          lastAttention = '';
          await new Promise(resolve => setTimeout(resolve, 150));
          continue;
        }
        if (Date.now() - lastAnnouncementReport > 5000) {
          chrome.runtime.sendMessage({type: 'AI_SWITCH_RESULT', id, result: {
            status: 'waiting_button', code: 'waiting_announcement', clicked: false
          }});
          lastAnnouncementReport = Date.now();
        }
        lastAttention = 'announcement';
      } else {
        lastAttention = '';
      const needsLogin = contexts.some(({doc}) => [...doc.querySelectorAll('input[type=password]')].some(rendered));
        if (needsLogin) {
          const status = 'needs_login';
          if (status !== lastAttention || Date.now() - lastHeartbeat > 5000) {
          chrome.runtime.sendMessage({type: 'AI_SWITCH_RESULT', id, result: {status, clicked: hasClicked()}});
          lastAttention = status;
          lastHeartbeat = Date.now();
        }
      } else {
        if (next) {
          const armed = await chrome.runtime.sendMessage({type: 'AI_SWITCH_CLICKED', id, candidateKey: next.key});
          if (!armed?.ok) return finish(id, 'failed', 'click_latch_failed', hasClicked());
          clickedButtons.add(next.key);
          next.el.click();
        }
      }
      }
      if (!hasClicked() && !lastAttention && Date.now() - lastWaitingReport > 5000) {
        chrome.runtime.sendMessage({type: 'AI_SWITCH_RESULT', id, result: {status: 'waiting_button', clicked: false}});
        lastWaitingReport = Date.now();
      }
    }
    await new Promise(resolve => setTimeout(resolve, 700));
  }
  return finish(id, 'unverified', hasClicked() ? 'verification_timeout' : 'button_timeout', hasClicked());
}

function finish(id, status, code, clicked) {
  running.delete(id);
  chrome.runtime.sendMessage({type: 'AI_SWITCH_RESULT', id, result: {status, code, clicked}});
}

function report(id, status, code, clicked) {
  return finish(id, status, code, clicked);
}
})();
