const notice = document.getElementById('status');
const authorize = document.getElementById('authorize');
const siteList = document.getElementById('sites');
let origins = [];
let bridgeTabId;

async function loadSites() {
  const [tab] = await chrome.tabs.query({active: true, currentWindow: true});
  if (!/^http:\/\/(127\.0\.0\.1|localhost):8787\//.test(tab?.url || '')) {
    notice.textContent = '请在 Chrome 打开 AI Switch（127.0.0.1:8787）。';
    return;
  }
  const answer = await chrome.tabs.sendMessage(tab.id, {type: 'AI_SWITCH_SITES'});
  if (!answer?.ok || !Array.isArray(answer.body?.origins)) throw new Error('Site list unavailable');
  origins = [...new Set(answer.body.origins)];
  // A Chrome match pattern may contain wildcards. Accept only exact hosts.
  if (origins.some(origin => typeof origin !== 'string' || !/^https?:\/\/(?:[a-z0-9.-]+|\[[a-f0-9:]+\])\/\*$/i.test(origin))) {
    throw new Error('Invalid site list');
  }
  if (!origins.length) {
    notice.textContent = '没有配置可用的签到链接。';
    return;
  }
  bridgeTabId = tab.id;
  const configured = origins;
  const pending = await Promise.all(configured.map(async origin =>
    await chrome.permissions.contains({origins: [origin]}) ? null : origin));
  origins = pending.filter(Boolean);
  if (!origins.length) {
    notice.textContent = '所有已配置签到站点均已授权。';
    return;
  }
  notice.textContent = `以下 ${origins.length} 个签到站点需要授权：`;
  siteList.replaceChildren(...origins.map(origin => {
    const li = document.createElement('li');
    li.textContent = origin.slice(0, -2);
    return li;
  }));
  authorize.disabled = false;
}

authorize.addEventListener('click', () => {
  if (!origins.length || authorize.disabled) return;
  authorize.disabled = true;
  // No await before request(): Chrome requires the current click gesture.
  chrome.permissions.request({origins}, granted => {
    if (chrome.runtime.lastError) {
      notice.textContent = 'Chrome 无法打开授权提示，请重开扩展弹窗后再试。';
      return;
    }
    if (!granted) {
      notice.textContent = '未授权这些站点。';
      authorize.disabled = false;
      return;
    }
    notice.textContent = `已授权 ${origins.length} 个签到站点。`;
    siteList.replaceChildren();
    origins = [];
    chrome.tabs.sendMessage(bridgeTabId, {type: 'AI_SWITCH_POLL'}).catch(() => {});
  });
});

loadSites().catch(() => {
  notice.textContent = '无法读取签到站点。请确认 AI Switch 已加载新版接口并登录，再刷新页面、重开扩展。';
});
