// Cross-tool profiles use the existing local gateway and its restore journal.
var toolProfileRevision = null, profileRequest = 0;

function profileButton(label, fn) {
  var button = document.createElement('button');
  button.className = 'btn';
  button.type = 'button';
  button.textContent = _(label);
  button.onclick = fn;
  return button;
}

async function profileCall(body) {
  var requestId = ++profileRequest;
  $('profileApply').hidden = true;
  $('profilePreview').textContent = '';
  var result;
  try {
    result = await api('/api/tool-profiles', body ? {method: 'POST',
      body: JSON.stringify(Object.assign({revision: toolProfileRevision}, body))} : undefined);
  } catch (_) { result = {error: 'offline'}; }
  if (requestId !== profileRequest) return null;
  if (result.error) {
    $('profilePreview').textContent = _('profiles.error') + ' · ' + result.error;
    return null;
  }
  return result;
}

async function loadToolProfiles() {
  var state = await profileCall();
  if (!state) return;
  toolProfileRevision = state.revision;
  var list = $('profileList'), options = $('profileOptions');
  list.replaceChildren();
  options.replaceChildren();
  Object.entries(state.profiles).forEach(function(entry) {
    var id = entry[0], profile = entry[1], line = document.createElement('p');
    line.textContent = (state.active === id ? '✓ ' : '') + profile.name + ' · ' + Object.keys(profile.groups).join(', ') + ' ';
    if (!state.recovery) {
      line.append(profileButton('accounts.preview', () => previewToolProfile(id)));
      if (state.active !== id) line.append(profileButton('action.delete', async function() {
        if (confirm(_('action.delete') + ' ' + profile.name + '?') && await profileCall({action:'delete', id:id})) loadToolProfiles();
      }));
    }
    list.append(line);
  });
  if (state.active || state.recovery) list.append(profileButton('profiles.restore', () => previewToolProfile(null)));
  if (state.recovery) $('profilePreview').textContent = _('profiles.recovery');
  Object.entries(state.tools).forEach(function(entry) {
    var name = entry[0], groups = entry[1];
    if (!groups.length) return;
    var label = document.createElement('label'), select = document.createElement('select');
    label.style.display = 'block';
    label.textContent = name + ' ';
    select.dataset.tool = name;
    select.style.maxWidth = '100%';
    select.add(new Option('—', ''));
    groups.forEach(g => select.add(new Option(g.client_model + ' · ' + g.protocol + ' · ' + g.downstream_name, g.id)));
    label.append(select);
    options.append(label);
  });
  $('profileForm').hidden = !!state.recovery || !options.childElementCount;
  if (!options.childElementCount && !state.recovery) list.append(document.createTextNode(_('toolProfiles.empty')));
}

async function saveToolProfile() {
  var groups = {};
  $('profileOptions').querySelectorAll('select').forEach(function(s) { if (s.value) groups[s.dataset.tool] = s.value; });
  if (!Object.keys(groups).length) { $('profilePreview').textContent = _('toolProfiles.empty'); return; }
  if (await profileCall({action:'save', name:$('profileName').value, groups:groups})) {
    $('profileForm').reset();
    await loadToolProfiles();
  }
}

async function previewToolProfile(id) {
  var result = await profileCall({action:'preview', id:id});
  if (!result) return;
  var lines = Object.entries(result.tools).map(function(entry) {
    var target = entry[1];
    return entry[0] + ' → ' + (target.groups.map(g => [g.client_model, g.protocol, g.base_url, g.credential_ref].join(' · ')).join(', ') || _('backends.gatewayDirect'));
  });
  $('profilePreview').textContent = lines.join('\n');
  $('profileApply').hidden = false;
  $('profileApply').onclick = async function() {
    if (!confirm(_('profiles.apply') + '?\n' + lines.join('\n'))) return;
    if (await profileCall({action:'apply', id:id, token:result.token, confirmed:true})) {
      await loadToolProfiles();
      showToast(_('profiles.done'), 'success');
      loadBackends();
    }
  };
}
