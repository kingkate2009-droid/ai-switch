/* Site login identities are separate from API keys and current-profile jobs. */
var _checkinAccountVendorId = '';
var _checkinAccountRows = [];
var _checkinAccountPoll = null;
function closeCheckinAccounts() {
  clearTimeout(_checkinAccountPoll);
  _checkinAccountVendorId = '';
  _checkinAccountRows = [];
  $('checkinAccountForm').reset();
  $('checkinAccountId').value = '';
  $('checkinAccountsModal').classList.remove('open');
}
function resetCheckinAccountForm(account) {
  $('checkinAccountForm').reset();
  $('checkinAccountId').value = account && account.id || '';
  $('checkinAccountName').value = account && account.name || '';
  $('checkinAccountUsername').value = account && account.username || '';
  // Never read, cache or populate a saved password. Empty means unchanged.
  $('checkinAccountPassword').value = '';
  var login = account && account.login || {};
  ['LoginUrl', 'UserSelector', 'PassSelector', 'SubmitSelector', 'IdentitySelector'].forEach(function(suffix, i) {
    $('checkinAccount' + suffix).value = login[['url', 'username_selector', 'password_selector', 'submit_selector', 'identity_selector'][i]] || '';
  });
}
async function openCheckinAccounts(vendorId) {
  _checkinAccountVendorId = String(vendorId || '');
  resetCheckinAccountForm();
  $('checkinAccountsNotice').textContent = '';
  $('checkinAccountsModal').classList.add('open');
  await refreshCheckinAccounts();
}
async function refreshCheckinAccounts() {
  clearTimeout(_checkinAccountPoll);
  var vendorId = _checkinAccountVendorId;
  if (!vendorId) return;
  var base = '/api/vendors/' + encodeURIComponent(vendorId) + '/checkin-accounts';
  var answers = await Promise.all([api(base), api('/api/checkin/browser/jobs')]);
  if (vendorId !== _checkinAccountVendorId) return;
  if (answers[0].error) { $('checkinAccountsNotice').textContent = answers[0].error; return; }
  _checkinAccountRows = answers[0].accounts || [];
  var list = $('checkinAccountsList');
  list.replaceChildren();
  _checkinAccountRows.forEach(function(account) {
    var job = (answers[1].jobs || []).find(j => j.vendor_id === vendorId && j.account_id === account.id);
    var active = job && browserCheckinActive(job.status);
    var record = (account.checkin_log || {})[checkinToday()];
    var done = account.checkin_last === checkinToday() || record && ['success', 'done'].includes(record.status);
    var row = document.createElement('section');
    row.className = 'checkin-account-row';
    var title = document.createElement('strong');
    title.textContent = (account.name || account.username) + ' · ' + account.username;
    row.append(title);
    var status = document.createElement('p');
    status.className = 'form-hint';
    status.textContent = job ? job.status + ' · ' + job.code : record ? record.status : _('checkin.ready');
    row.append(status);
    function button(text, action, disabled) {
      var el = document.createElement('button'); el.type = 'button'; el.className = 'btn btn-sm';
      el.textContent = text; el.disabled = !!disabled; el.onclick = action; row.append(el);
    }
    button(_('action.edit'), () => resetCheckinAccountForm(account), active);
    button(_('checkin.accountRun'), () => runCheckinAccount(account.id), active || done);
    if (active) button(_('checkin.browserCancel'), async () => {
      await api('/api/checkin/browser/jobs/' + encodeURIComponent(job.id) + '/cancel', {method: 'POST', body: '{}'});
      await refreshCheckinAccounts();
    });
    button(_('action.delete'), async () => {
      if (!confirm(_('checkin.deleteAccountConfirm'))) return;
      var result = await api(base + '/' + encodeURIComponent(account.id), {method: 'DELETE'});
      $('checkinAccountsNotice').textContent = result.error || '';
      await refreshCheckinAccounts();
    }, active);
    list.append(row);
  });
  if (!answers[1].error && (answers[1].jobs || []).some(j => j.vendor_id === vendorId && j.account_id && browserCheckinActive(j.status))) {
    _checkinAccountPoll = setTimeout(refreshCheckinAccounts, 1500);
  }
}
async function saveCheckinAccount() {
  var vendorId = _checkinAccountVendorId;
  if (!vendorId) return;
  var payload = {id: $('checkinAccountId').value, name: $('checkinAccountName').value,
    username: $('checkinAccountUsername').value, password: $('checkinAccountPassword').value,
    login: {url: $('checkinAccountLoginUrl').value, username_selector: $('checkinAccountUserSelector').value,
      password_selector: $('checkinAccountPassSelector').value, submit_selector: $('checkinAccountSubmitSelector').value,
      identity_selector: $('checkinAccountIdentitySelector').value}};
  var result;
  try {
    result = await api('/api/vendors/' + encodeURIComponent(vendorId) + '/checkin-accounts', {method: 'POST', body: JSON.stringify(payload)});
  } catch (_) {
    result = {error: _('checkin.accountSaveError')};
  } finally { $('checkinAccountPassword').value = ''; payload.password = ''; }
  if (vendorId !== _checkinAccountVendorId) return;
  $('checkinAccountsNotice').textContent = result.error ? (_('checkin.accountSaveError') + ' · ' + result.error) : '';
  if (!result.error) { resetCheckinAccountForm(); await refreshCheckinAccounts(); }
}
async function runCheckinAccount(accountId) {
  var vendorId = _checkinAccountVendorId;
  var result = await api('/api/vendors/' + encodeURIComponent(vendorId) + '/checkin-browser', {
    method: 'POST', body: JSON.stringify({account_id: accountId})});
  $('checkinAccountsNotice').textContent = result.error || _('checkin.accountWindowHint');
  await refreshCheckinAccounts();
}
