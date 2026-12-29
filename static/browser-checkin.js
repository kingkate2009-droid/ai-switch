/* Local visible-browser automation; status polling never triggers a claim. */
window._browserCheckinJobs = {};
var _browserCheckinStartErrors = Object.create(null);
var _browserCheckinTimer = null;
var _browserCheckinRefreshing = false;
var _browserCheckinBatch = false;
var BROWSER_CHECKIN_TIMEOUT_MS = 5 * 60 * 1000;

function checkinToday(now) {
  // A fixed calendar boundary shared with core/checkin_time.py.
  return new Date((now == null ? Date.now() : Number(now)) + 8 * 60 * 60 * 1000).toISOString().slice(0, 10);
}

function checkinStatusDoneToday(status, today) {
  return !!(status && (status.checkin_date === today || (status.observed_date === today
    && (status.checked_in_today || status.__status === 'done'))));
}

function checkinHistoryRows(vendor) {
  var rows = [];
  function append(log, keyId, account) {
    Object.keys(log || {}).forEach(function(day) {
      rows.push(Object.assign({}, log[day], {date: day, key_id: keyId, account: account}));
    });
  }
  append(vendor.checkin_log, '', vendor.name || vendor.id);
  (vendor.checkin_accounts || []).forEach(function(account) {
    Object.keys(account.checkin_log || {}).forEach(function(day) {
      rows.push(Object.assign({}, account.checkin_log[day], {date: day, key_id: '', account_id: account.id,
        account: 'Login · ' + (account.name || account.username || account.id)}));
    });
  });
  (vendor.keys || []).forEach(function(key) {
    append(key.checkin_log, String(key.id), 'Key · ' + (key.name || key.id));
    (key.site_checkin_records || (((key.checkin_status || {}).records) || [])).forEach(function(record) {
      if (!record || !record.date) return;
      var existing = rows.find(function(row) { return row.key_id === String(key.id) && row.date === record.date
        && ['success', 'done'].includes(row.status); });
      if (existing) { if (existing.reward == null) existing.reward = record.reward; }
      else rows.push({date: record.date, key_id: String(key.id), account: 'Key · ' + (key.name || key.id),
        status: 'success', reward: record.reward, method: 'unknown', _site: true});
    });
  });
  Object.values(window._browserCheckinJobs || {}).forEach(function(job) {
    if (String(job.vendor_id) !== String(vendor.id) || !job.date || browserCheckinActive(job.status)) return;
    var keyId = String(job.key_id || '');
    var accountId = String(job.account_id || '');
    var error = ['success', 'done'].includes(job.status) ? '' : (job.code || job.status);
    // The persisted daily row is preferred when this exact outcome is present.
    if (rows.some(function(row) { return row.date === job.date && row.key_id === keyId
      && String(row.account_id || '') === accountId
      && row.status === job.status && (row.error || '') === error; })) return;
    var key = (vendor.keys || []).find(function(item) { return String(item.id) === keyId; });
    var account = (vendor.checkin_accounts || []).find(item => String(item.id) === accountId);
    rows.push({date: job.date, key_id: keyId, account_id: accountId,
      account: accountId ? 'Login · ' + (account && (account.name || account.username) || accountId)
        : keyId ? 'Key · ' + (key && key.name || keyId) : vendor.name || vendor.id,
      status: job.status, error: error, method: job.method || 'browser', ts: job.finished_at || job.started_at});
  });
  var info = (window._checkinData || {})[String(vendor.id)] || {};
  (info.siteRecords || []).forEach(function(record) {
    if (!record || !record.date) return;
    var existing = rows.find(function(row) { return !row.key_id && !row.account_id && row.date === record.date
      && ['success', 'done'].includes(row.status); });
    if (existing) { if (existing.reward == null) existing.reward = record.reward; }
    else rows.push({date: record.date, account: vendor.name || vendor.id, status: 'success',
      reward: record.reward, method: 'unknown', _site: true});
  });
  return rows.sort(function(a, b) { return String(b.date).localeCompare(String(a.date))
    || String(b.ts || '').localeCompare(String(a.ts || '')); });
}

function checkinHistoryReason(record) {
  var code = record.error || '';
  if (!code) return ['success', 'done'].includes(record.status) ? '' : _('checkin.reasonUnknown');
  var key = 'checkin.browserCode.' + code;
  var translated = _(key);
  return translated && translated !== key ? translated : code;
}

var _checkinDisplayDay = checkinToday();
function resetCheckinDay() {
  var today = checkinToday();
  if (today === _checkinDisplayDay) return false;
  _checkinDisplayDay = today;
  _browserCheckinStartErrors = Object.create(null);
  // Persistent history stays intact; undated booleans and old failures do not.
  Object.values(window._checkinData || {}).forEach(function(info) {
    if (info.checkin && info.checkin.observed_date !== today) delete info.checkin;
  });
  (window._checkinVendors || []).forEach(function(vendor) {
    (vendor.keys || []).forEach(function(key) {
      if (key.checkin_status && key.checkin_status.observed_date !== today) delete key.checkin_status;
    });
  });
  if (typeof renderCheckinTable === 'function') renderCheckinTable();
  return true;
}
setInterval(resetCheckinDay, 1000);
document.addEventListener('visibilitychange', resetCheckinDay);

async function browserCheckinRequest(path, options) {
  var controller = new AbortController();
  var timer = setTimeout(function() { controller.abort(); }, 10000);
  try {
    return await api(path, Object.assign({}, options || {}, {signal: controller.signal}));
  } finally {
    clearTimeout(timer);
  }
}

function vendorSupportsBrowserCheckin(vendor) {
  return vendorHasBrowserCheckinCapability(vendor) && vendor.checkin_enabled !== false
    && vendor.browser_checkin_enabled !== false;
}

function vendorHasBrowserCheckinCapability(vendor) {
  if (!vendor || vendor.archived) return false;
  if (typeof vendor.supports_browser_checkin === 'boolean') return vendor.supports_browser_checkin;
  return /^https?:\/\//i.test(String(vendor.checkin_url || '').trim());
}

function vendorUnavailableForBrowserCheckin(vendor) {
  var availability = vendor && vendor.availability;
  return !!((availability && availability.reachable === false)
    || ['unreachable', 'banned'].includes(String(vendor && vendor.status || '').toLowerCase()));
}

function vendorCheckedInToday(vendor, today, keyId) {
  var key = keyId == null ? null : (vendor.keys || []).find(function(item) { return String(item.id) === String(keyId); });
  var vendorRecord = ((vendor && vendor.checkin_log) || {})[today];
  var vendorDone = !!(vendor && vendor.checkin_last === today)
    || !!(vendorRecord && ['success', 'done'].includes(vendorRecord.status));
  var row = key || vendor;
  var record = ((row && row.checkin_log) || {})[today];
  var status = key && key.checkin_status;
  var vendorStatus = !key && window._checkinData && window._checkinData[String(vendor.id)]
    && window._checkinData[String(vendor.id)].checkin;
  var jobKey = key ? String(vendor.id) + ':' + String(key.id) : String(vendor.id);
  var job = window._browserCheckinJobs[jobKey];
  var done = vendorDone
    || row.checkin_last === today
    || !!(record && ['success', 'done'].includes(record.status))
    || checkinStatusDoneToday(status, today)
    || checkinStatusDoneToday(vendorStatus, today)
    || !!(job && job.date === today && ['success', 'done'].includes(job.status));
  return done;
}

function browserCheckinActive(status) {
  return ['queued', 'needs_permission', 'opening', 'waiting_button', 'needs_login', 'needs_captcha', 'verifying'].indexOf(status) !== -1;
}

function browserCheckinStatusHtml(job) {
  var good = ['success', 'done'].indexOf(job.status) !== -1;
  var cls = good ? 'badge-ok' : browserCheckinActive(job.status) ? 'badge-warn' : 'badge-fail';
  var hint = job.code === 'needs_login' || job.code === 'needs_captcha'
    ? 'checkin.browserUseAutomationWindow' : 'checkin.browserCode.' + job.code;
  return '<span class="badge ' + cls + '">' + esc(_('checkin.browser.' + job.status)) + '</span>'
    + '<div class="form-hint">' + esc(_(hint)) + '</div>';
}

async function refreshBrowserCheckins() {
  if (_browserCheckinRefreshing) return;
  _browserCheckinRefreshing = true;
  clearTimeout(_browserCheckinTimer);
  try {
    var result = await browserCheckinRequest('/api/checkin/browser/jobs');
    if (!result || !Array.isArray(result.jobs)) return;
    window._browserCheckinJobs = {};
    result.jobs.forEach(function(job) {
      var jobKey = job.account_id ? String(job.vendor_id) + ':account:' + String(job.account_id)
        : job.key_id ? String(job.vendor_id) + ':' + String(job.key_id) : String(job.vendor_id);
      window._browserCheckinJobs[jobKey] = job;
    });
    if (typeof renderCheckinTable === 'function') renderCheckinTable();
  } catch (e) {
    // Surface start/cancel errors to the caller; transient status errors retry.
  } finally {
    _browserCheckinRefreshing = false;
    var active = Object.values(window._browserCheckinJobs).some(function(job) { return browserCheckinActive(job.status); });
    if (active || _browserCheckinBatch) _browserCheckinTimer = setTimeout(refreshBrowserCheckins, 1500);
  }
}

async function startBrowserCheckin(vendorId) {
  vendorId = String(vendorId);
  var vendor = (_checkinVendors || []).find(function(row) { return String(row.id) === vendorId; });
  var today = checkinToday();
  if (!vendor || !vendorSupportsBrowserCheckin(vendor) || vendorUnavailableForBrowserCheckin(vendor)
      || vendorCheckedInToday(vendor, today)) return null;
  delete _browserCheckinStartErrors[vendorId];
  var errorKey = 'checkin.browserStartFailed';
  var requestTimeout = null;
  try {
    var controller = new AbortController();
    requestTimeout = setTimeout(function() { controller.abort(); }, 15000);
    var job = await api('/api/vendors/' + encodeURIComponent(vendorId) + '/checkin-browser', {
      method: 'POST', body: JSON.stringify({}), signal: controller.signal
    });
    clearTimeout(requestTimeout);
    requestTimeout = null;
    if (!job || job.error || !job.id || job.vendor_id !== vendorId) {
      if (job && job.status === 404) errorKey = 'checkin.browserRouteUnavailable';
      else if (job && job.error === 'browser_busy') errorKey = 'checkin.browserBusy';
      else if (job && job.error === 'browser_checkin_disabled') errorKey = 'checkin.browserCode.browser_checkin_disabled';
      throw new Error('Browser check-in did not start');
    }
    window._browserCheckinJobs[vendorId] = job;
    renderCheckinTable();
    showToast(_('checkin.browserHint'), 'info');
    await refreshBrowserCheckins();
    return job;
  } catch (e) {
    if (requestTimeout) clearTimeout(requestTimeout);
    var messageKeys = [errorKey];
    _browserCheckinStartErrors[vendorId] = messageKeys;
    renderCheckinTable();
    showToast(messageKeys.map(_).join(' '), 'warning');
    return null;
  }
}

async function toggleVendorCheckinSetting(vendorId, setting, enabled) {
  var vendor = (_checkinVendors || []).find(function(row) { return String(row.id) === String(vendorId); });
  if (!vendor || ['checkin_enabled', 'browser_checkin_enabled'].indexOf(setting) < 0) {
    showToast(_('checkin.settingSaveFailed') + ': vendor_not_found', 'error');
    return;
  }
  if (!enabled) {
    var confirmKey = setting === 'checkin_enabled'
      ? 'checkin.disableConfirm'
      : 'checkin.browserDisableConfirm';
    if (!confirm(_(confirmKey) || (setting === 'checkin_enabled'
        ? 'Disable check-in for this vendor?'
        : 'Disable browser check-in for this vendor?'))) return;
  }
  if (setting === 'browser_checkin_enabled' && enabled && !vendorHasBrowserCheckinCapability(vendor)) {
    showToast(_('checkin.browserUnsupported'), 'warning');
    return;
  }
  var button = document.querySelector('tr[data-vendor-id="' + String(vendorId).replace(/[^a-zA-Z0-9_-]/g, '') + '"] [data-checkin-setting="' + setting + '"]');
  if (button) button.disabled = true;
  try {
    var result = await api('/api/vendors/' + encodeURIComponent(vendorId) + '/checkin-settings', {
      method: 'PATCH', body: JSON.stringify({[setting]: !!enabled})
    });
    if (!result || result.error) throw new Error(result && result.error || 'save_failed');
    if (String(result.id) !== String(vendorId)) throw new Error('unexpected_vendor_response');
    var index = _checkinVendors.findIndex(function(row) { return String(row.id) === String(vendorId); });
    if (index < 0) throw new Error('vendor_not_found');
    if (index >= 0) _checkinVendors[index] = result;
    renderCheckinTable();
    if (setting === 'checkin_enabled' && !enabled && window._browserCheckinJobs[vendorId]
        && browserCheckinActive(window._browserCheckinJobs[vendorId].status)) {
      await cancelBrowserCheckin(window._browserCheckinJobs[vendorId].id);
    }
    showToast(_('checkin.settingSaved'), 'success');
  } catch (error) {
    showToast(_('checkin.settingSaveFailed') + ': ' + String(error.message || error), 'error');
    if (button) button.disabled = false;
  }
}

async function cancelBrowserCheckin(ident) {
  try {
    await browserCheckinRequest('/api/checkin/browser/jobs/' + encodeURIComponent(ident) + '/cancel', {method: 'POST', body: '{}'});
    await refreshBrowserCheckins();
  } catch (e) { showToast(String(e.message || e), 'error'); }
}

async function timeoutBrowserCheckin(ident) {
  try {
    await browserCheckinRequest('/api/checkin/browser/jobs/' + encodeURIComponent(ident) + '/cancel', {
      method: 'POST', body: JSON.stringify({reason: 'timeout'})
    });
    await refreshBrowserCheckins();
  } catch (_) {}
}

async function browserCheckinAll() {
  if (_browserCheckinBatch) return;
  _browserCheckinBatch = true;
  var btn = $('browserCheckinAllBtn');
  if (btn) btn.disabled = true;
  try {
    var list = [];
    (_checkinVendors || []).forEach(function(vendor) {
      if (!vendorSupportsBrowserCheckin(vendor) || vendorUnavailableForBrowserCheckin(vendor)) return;
      // One supplier task uses the current browser login. API keys do not
      // identify usernames/passwords and must never expand the task queue.
      list.push(vendor);
    });
    if (!list.length) return;
    for (var i = 0; i < list.length; i++) {
      var vendor = list[i];
      var today = checkinToday();
      var jobKey = String(vendor.id);
      var old = window._browserCheckinJobs[jobKey];
      if (vendorCheckedInToday(vendor, today)) continue;
      // A click with unknown outcome is never repeated by the batch runner.
      if (old && old.date === today && old.clicked && ['unverified', 'interrupted'].indexOf(old.status) !== -1) continue;
      var deadline = Date.now() + BROWSER_CHECKIN_TIMEOUT_MS;
      var job = await startBrowserCheckin(String(vendor.id));
      if (!job) continue;
      while (job && browserCheckinActive(job.status) && Date.now() < deadline) {
        await new Promise(function(resolve) { setTimeout(resolve, 1500); });
        await refreshBrowserCheckins();
        job = window._browserCheckinJobs[jobKey];
      }
      if (job && browserCheckinActive(job.status)) {
        await timeoutBrowserCheckin(job.id);
        continue;
      }
      // A user cancellation ends the batch; a timeout is recorded as failure
      // and deliberately advances to the next supplier.
      if (!job || job.status === 'cancelled' || job.status === 'interrupted') break;
    }
  } finally {
    _browserCheckinBatch = false;
    if (btn) btn.disabled = false;
  }
}
