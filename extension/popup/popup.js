function formatBytes(bytes) {
  if (!bytes || bytes <= 0) return 'Unknown size';
  const units = ['B', 'KB', 'MB', 'GB'];
  let val = bytes;
  let i = 0;
  while (val >= 1024 && i < units.length - 1) {
    val /= 1024;
    i++;
  }
  return `${val.toFixed(i === 0 ? 0 : 1)} ${units[i]}`;
}

function showToast(msg) {
  const el = document.getElementById('toast');
  if (el) el.textContent = msg;
}

async function refreshConnectionStatus() {
  const statusEl = document.getElementById('bridge-status');
  const res = await chrome.runtime.sendMessage({ type: 'PING_APP' });
  if (res?.ok && res.appRunning) {
    statusEl.textContent = 'Desktop App: Connected';
    statusEl.className = 'status ok';
  } else if (res?.ok) {
    statusEl.textContent = 'Native Host Ready (App closed)';
    statusEl.className = 'status warn';
  } else {
    statusEl.textContent = 'Native Host Not Installed';
    statusEl.className = 'status warn';
  }
}

async function initPopup() {
  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  const tabId = tab?.id ?? -1;
  let host = '';
  try {
    if (tab?.url) host = new URL(tab.url).hostname.toLowerCase();
  } catch {
    host = '';
  }

  await refreshConnectionStatus();

  const data = await chrome.runtime.sendMessage({
    type: 'GET_TAB_MEDIA',
    tabId,
    pageUrl: tab?.url || ''
  });
  const settings = data?.settings || {};
  const media = data?.media || [];
  let probed = data?.probed || null;

  if (!probed && tabId >= 0 && tab?.url && tab.url.startsWith('http')) {
    let hasVideo = false;
    try {
      const hv = await chrome.tabs.sendMessage(tabId, { type: 'HAS_VIDEO' });
      hasVideo = Boolean(hv?.hasVideo);
    } catch {
      hasVideo = false;
    }
    if (hasVideo) {
      const probeRes = await chrome.runtime.sendMessage({
        type: 'PROBE_PAGE_VIDEO',
        tabId,
        pageUrl: tab.url
      });
      if (probeRes?.ok && Array.isArray(probeRes.formats) && probeRes.formats.length > 0) {
        probed = probeRes;
      }
    }
  }

  const autoCapEl = document.getElementById('auto-capture');
  const floatEl = document.getElementById('floating-btn');
  const exclEl = document.getElementById('exclude-site');

  autoCapEl.checked = Boolean(settings.autoCapture);
  floatEl.checked = Boolean(settings.showFloatingButton);
  exclEl.disabled = !host;
  exclEl.checked = Boolean(
    host && (settings.excludedDomains || []).some((d) => host === d || host.endsWith('.' + d))
  );

  autoCapEl.addEventListener('change', async () => {
    await chrome.runtime.sendMessage({
      type: 'UPDATE_SETTINGS',
      settings: { autoCapture: autoCapEl.checked }
    });
    showToast('Saved');
  });

  floatEl.addEventListener('change', async () => {
    const res = await chrome.runtime.sendMessage({
      type: 'UPDATE_SETTINGS',
      settings: { showFloatingButton: floatEl.checked }
    });
    if (tabId >= 0) {
      try {
        await chrome.tabs.sendMessage(tabId, { type: 'SETTINGS_UPDATED', settings: res?.settings });
      } catch {
        // Tab may not have content script loaded
      }
    }
    showToast(floatEl.checked ? 'Video popup enabled' : 'Video popup disabled');
  });

  exclEl.addEventListener('change', async () => {
    if (!host) return;
    const res = await chrome.runtime.sendMessage({
      type: 'EXCLUDE_DOMAIN',
      domain: host,
      remove: !exclEl.checked
    });
    if (tabId >= 0) {
      try {
        await chrome.tabs.sendMessage(tabId, { type: 'SETTINGS_UPDATED', settings: res?.settings });
      } catch {
        // Tab may not have content script loaded
      }
    }
    showToast(exclEl.checked ? `Disabled on ${host}` : `Enabled on ${host}`);
  });

  document.getElementById('launch-btn').addEventListener('click', async () => {
    showToast('Launching...');
    const res = await chrome.runtime.sendMessage({ type: 'LAUNCH_APP' });
    await refreshConnectionStatus();
    showToast(res?.ok ? 'App running' : (res?.error || 'Launch failed'));
  });

  document.getElementById('download-page-video').addEventListener('click', async () => {
    if (!tab?.url || !tab.url.startsWith('http')) {
      showToast('Open an HTTP/HTTPS page first');
      return;
    }
    const res = await chrome.runtime.sendMessage({
      type: 'DOWNLOAD_ITEM',
      url: tab.url,
      filename: (tab.title || 'video').slice(0, 80) + '.mp4',
      mediaType: 'ytdlp',
      useYtdlp: true,
      pageUrl: tab.url
    });
    showToast(res?.ok ? 'Sent to NexusDM' : (res?.error || 'Error'));
  });

  document.getElementById('download-all-links').addEventListener('click', async () => {
    if (tabId < 0 || !tab?.url?.startsWith('http')) {
      showToast('Open an HTTP/HTTPS page first');
      return;
    }
    try {
      const [{ result: links }] = await chrome.scripting.executeScript({
        target: { tabId },
        func: () => {
          const urls = new Set();
          for (const a of document.querySelectorAll('a[href]')) {
            if (a.href && (a.href.startsWith('http://') || a.href.startsWith('https://'))) {
              urls.add(a.href);
            }
          }
          return Array.from(urls).slice(0, 500);
        }
      });
      if (!links?.length) {
        showToast('No links found');
        return;
      }
      if (links.length === 1) {
        const res = await chrome.runtime.sendMessage({
          type: 'DOWNLOAD_ITEM',
          url: links[0],
          pageUrl: tab.url
        });
        showToast(res?.ok ? 'Sent 1 link' : (res?.error || 'Error'));
      } else {
        const batchRes = await chrome.runtime.sendMessage({
          type: 'BATCH_DOWNLOAD',
          urls: links,
          referer: tab.url
        });
        showToast(batchRes?.ok ? `Sent ${links.length} links` : (batchRes?.error || 'Batch error'));
      }
    } catch (err) {
      showToast(err?.message || 'Cannot inspect tab');
    }
  });

  document.getElementById('open-options').addEventListener('click', async () => {
    await chrome.runtime.openOptionsPage();
  });

  // Render detected media streams & probed quality options
  const countEl = document.getElementById('media-count');
  const listEl = document.getElementById('media-list');
  const emptyEl = document.getElementById('media-empty');
  const probedFormats = probed?.formats || [];
  const totalCount = probedFormats.length + media.length;
  countEl.textContent = String(totalCount);
  emptyEl.hidden = totalCount > 0;

  for (const fmt of probedFormats) {
    const li = document.createElement('li');
    li.className = 'media-item';

    const info = document.createElement('div');
    info.className = 'media-info';
    const title = document.createElement('div');
    title.className = 'media-title';
    title.textContent = fmt.label;
    title.title = `${probed.title || 'Video'} — ${fmt.label}`;
    const meta = document.createElement('div');
    meta.className = 'media-meta';
    meta.textContent = `${formatBytes(fmt.filesize)} • ${probed.title || 'Video'}`;
    info.appendChild(title);
    info.appendChild(meta);

    const dlBtn = document.createElement('button');
    dlBtn.type = 'button';
    dlBtn.className = 'btn primary';
    dlBtn.textContent = 'Download';
    dlBtn.addEventListener('click', async () => {
      const ext = fmt.ext || 'mp4';
      const res = await chrome.runtime.sendMessage({
        type: 'DOWNLOAD_ITEM',
        url: tab.url,
        filename: `${(probed.title || 'video').slice(0, 75)}.${ext}`,
        mediaType: 'ytdlp',
        useYtdlp: true,
        formatId: fmt.format_id,
        fileSize: fmt.filesize || -1,
        showDialog: false,
        pageUrl: tab.url
      });
      showToast(res?.ok ? 'Sent to NexusDM' : (res?.error || 'Bridge error'));
    });

    li.appendChild(info);
    li.appendChild(dlBtn);
    listEl.appendChild(li);
  }

  for (const item of media) {
    const li = document.createElement('li');
    li.className = 'media-item';

    const info = document.createElement('div');
    info.className = 'media-info';
    const title = document.createElement('div');
    title.className = 'media-title';
    title.textContent = item.label || item.url;
    title.title = item.url;
    const meta = document.createElement('div');
    meta.className = 'media-meta';
    meta.textContent = `${(item.mediaType || 'direct').toUpperCase()} • ${formatBytes(item.fileSize)}`;
    info.appendChild(title);
    info.appendChild(meta);

    const dlBtn = document.createElement('button');
    dlBtn.type = 'button';
    dlBtn.className = 'btn primary';
    dlBtn.textContent = 'Download';
    dlBtn.addEventListener('click', async () => {
      const res = await chrome.runtime.sendMessage({
        type: 'DOWNLOAD_ITEM',
        url: item.url,
        filename: item.label || 'video.mp4',
        mimeType: item.mimeType || '',
        mediaType: item.mediaType || 'direct',
        fileSize: item.fileSize ?? -1,
        referer: item.referer || tab?.url || '',
        showDialog: false,
        pageUrl: tab?.url || ''
      });
      showToast(res?.ok ? 'Sent to NexusDM' : (res?.error || 'Bridge error'));
    });

    li.appendChild(info);
    li.appendChild(dlBtn);
    listEl.appendChild(li);
  }
}

document.addEventListener('DOMContentLoaded', initPopup);
