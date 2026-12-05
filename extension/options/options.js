async function loadOptions() {
  document.getElementById('ext-id').textContent = chrome.runtime.id;
  const resp = await chrome.runtime.sendMessage({ type: 'GET_SETTINGS' });
  const s = resp?.settings || {};

  document.getElementById('opt-auto-capture').checked = Boolean(s.autoCapture);
  document.getElementById('opt-floating').checked = Boolean(s.showFloatingButton);
  document.getElementById('opt-min-kb').value = String(s.minAutoCaptureKb ?? 0);
  document.getElementById('opt-exts').value = (s.captureExtensions || []).join(' ');
  document.getElementById('opt-excluded').value = (s.excludedDomains || []).join('\n');

  document.getElementById('test-bridge').addEventListener('click', async () => {
    const out = document.getElementById('bridge-result');
    out.textContent = 'Testing...';
    const res = await chrome.runtime.sendMessage({ type: 'PING_APP' });
    if (res?.ok && res.appRunning) {
      out.textContent = 'Connected to NexusDM desktop app!';
    } else if (res?.ok) {
      out.textContent = 'Native Host registered (desktop app is currently closed).';
    } else {
      out.textContent = res?.error || 'Native Messaging not configured.';
    }
  });

  document.getElementById('save-btn').addEventListener('click', async () => {
    const rawExts = document.getElementById('opt-exts').value;
    const exts = rawExts
      .replace(/,/g, ' ')
      .split(/\s+/)
      .map((x) => x.trim().toLowerCase().replace(/^\./, ''))
      .filter(Boolean);
    const excl = document
      .getElementById('opt-excluded')
      .value.split(/\r?\n/)
      .map((x) => x.trim().toLowerCase())
      .filter(Boolean);

    const updated = {
      autoCapture: document.getElementById('opt-auto-capture').checked,
      showFloatingButton: document.getElementById('opt-floating').checked,
      minAutoCaptureKb: Math.max(0, parseInt(document.getElementById('opt-min-kb').value || '0', 10) || 0),
      captureExtensions: exts,
      excludedDomains: excl
    };

    const res = await chrome.runtime.sendMessage({ type: 'UPDATE_SETTINGS', settings: updated });
    document.getElementById('save-status').textContent = res?.ok ? 'Settings saved.' : 'Failed to save.';
  });
}

document.addEventListener('DOMContentLoaded', loadOptions);
