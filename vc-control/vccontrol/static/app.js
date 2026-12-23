const $ = (selector, root = document) => root.querySelector(selector);

document.addEventListener('submit', event => {
  const question = event.target.dataset.confirm;
  if (question && !window.confirm(question)) event.preventDefault();
});

const bulkAction = $('#bulk-action');
if (bulkAction) {
  const update = () => { $('#bulk-value').hidden = bulkAction.value !== 'volume'; };
  bulkAction.addEventListener('change', update);
  update();
}
const all = $('#all');
if (all) all.addEventListener('change', () => {
  document.querySelectorAll('input[name=device]').forEach(box => { box.checked = all.checked; });
});

const kind = $('#kind');
if (kind) {
  const update = () => {
    const choice = kind.selectedOptions[0].dataset;
    const fields = $('[data-login-fields]');
    fields.hidden = choice.login !== '1';
    fields.querySelectorAll('input').forEach(input => { input.required = choice.login === '1'; });
    $('input[name=port]').placeholder = choice.port;
    $('#kind-note').textContent = choice.note;
  };
  kind.addEventListener('change', update);
  update();
}

if ($('[data-reload]')) setTimeout(() => location.reload(), 1000);

const rows = document.querySelectorAll('[data-id]');
if (rows.length) {
  const isList = Boolean($('#devices'));
  const refresh = async () => {
    try {
      const reply = await fetch('/api/devices', {cache: 'no-store'});
      if (reply.status === 401) { location.href = '/login'; return; }
      const devices = new Map((await reply.json()).map(device => [String(device.id), device]));
      $('#stopped').hidden = true;
      rows.forEach(row => {
        const device = devices.get(row.dataset.id);
        const badge = $('[data-state]', row);
        if (!device || !badge) return;
        // The detail page shows different controls per state, so load it again when the state changes.
        if (!isList && !badge.classList.contains(device.state) && !document.activeElement.matches('input, select')) {
          location.reload();
          return;
        }
        badge.className = `badge ${device.state}`;
        badge.textContent = device.label;
        if (!isList) return;
        $('[data-message]', row).textContent = device.message;
        $('[data-muted]', row).textContent = device.muted === null ? '' : device.muted ? 'Muted' : 'On';
        $('[data-app]', row).textContent = device.app;
        $('[data-checked]', row).textContent = device.checked;
      });
    } catch {
      $('#stopped').hidden = false;
      document.querySelectorAll('[data-state]').forEach(badge => {
        badge.className = 'badge checking';
        badge.textContent = 'Unknown';
      });
    }
  };
  setInterval(refresh, 4000);
}
