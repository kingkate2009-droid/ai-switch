// Secret-bearing links are generated only after explicit user confirmation.
// No local/session storage, telemetry, automatic client launch or success claim.
var _desktopImportBlob = null;

function clearDesktopImport() {
  if (_desktopImportBlob) URL.revokeObjectURL(_desktopImportBlob);
  _desktopImportBlob = null;
}

async function renderDesktopProviderImport(name) {
  clearDesktopImport();
  _currentConfigPath = null;
  $('backendSaveConfigBtn').style.display = 'none';
  var pane = $('backendConfigPane');
  pane.innerHTML = '';
  var root = document.createElement('div');
  root.id = 'desktopImportForm';
  pane.appendChild(root);
  function text(key) {
    var p = document.createElement('p');
    p.textContent = _(key);
    root.appendChild(p);
    return p;
  }
  text('desktopImport.hint');
  text(name === 'cindy' ? 'desktopImport.cindyHint' : 'desktopImport.cherryHint');
  var message = text('common.loading');
  var result = await api('/api/backends/' + encodeURIComponent(name) + '/provider-import');
  if (!root.isConnected) return;
  if (result.error) { message.textContent = result.error; return; }
  var items = result.items || [];
  if (!items.length) { message.textContent = _('desktopImport.empty'); return; }
  message.remove();
  var label = document.createElement('label');
  label.htmlFor = 'desktopImportChoice';
  label.textContent = _('desktopImport.select');
  root.appendChild(label);
  var select = document.createElement('select');
  select.id = 'desktopImportChoice';
  select.style.maxWidth = '100%';
  items.forEach(function(item, index) {
    var option = document.createElement('option');
    option.value = String(index);
    option.textContent = item.label + ' — ' + item.protocols.join(' / ');
    select.appendChild(option);
  });
  root.appendChild(select);
  var button = document.createElement('button');
  button.className = 'btn btn-primary';
  button.id = 'desktopImportGenerate';
  button.textContent = _('desktopImport.generate');
  root.appendChild(button);
  var output = document.createElement('div');
  output.id = 'desktopImportOutput';
  root.appendChild(output);
  function clearOutput() { clearDesktopImport(); output.innerHTML = ''; }
  select.onchange = clearOutput;
  button.onclick = async function() {
    clearOutput();
    var choice = items[Number(select.value)];
    if (!choice || !confirm(_('desktopImport.confirm'))) return;
    button.disabled = true;
    select.disabled = true;
    try {
      var res = await api('/api/backends/' + encodeURIComponent(name) + '/provider-import', {
        method: 'POST', body: JSON.stringify({vendor_id: choice.vendor_id, key_id: choice.key_id,
          endpoint: choice.endpoint, confirm: true})
      });
      if (!root.isConnected) return;
      if (res.error) { output.textContent = res.error; return; }
      if (res.url) {
        var expectedPrefix = name === 'cindy' ? 'cindy://provider/import?' : 'cherrystudio://providers/api-keys?';
        if (!res.url.startsWith(expectedPrefix)) { output.textContent = _('desktopImport.invalid'); return; }
        var open = document.createElement('a');
        open.className = 'btn btn-primary';
        open.id = 'desktopImportOpen';
        open.textContent = _('desktopImport.open');
        open.href = res.url;
        open.rel = 'noreferrer';
        open.referrerPolicy = 'no-referrer';
        open.target = '_blank';
        output.appendChild(open);
      }
      if (name === 'cindy' && res.file) {
        _desktopImportBlob = URL.createObjectURL(new Blob([JSON.stringify(res.file, null, 2)], {type: 'application/json'}));
        var download = document.createElement('a');
        download.id = 'desktopImportDownload';
        download.className = 'btn';
        download.textContent = _('desktopImport.download');
        download.href = _desktopImportBlob;
        download.download = 'cindy-provider.json';
        output.appendChild(download);
      }
      var note = document.createElement('p');
      note.textContent = _(res.url ? 'desktopImport.ready' : 'desktopImport.fileOnly');
      output.appendChild(note);
      if (name === 'cindy' && (res.file.endpoints || []).some(function(e) { return e.headers; })) {
        var headersNote = document.createElement('p');
        headersNote.textContent = _('desktopImport.headersIncluded');
        output.appendChild(headersNote);
      }
    } finally {
      button.disabled = false;
      select.disabled = false;
    }
  };
}
