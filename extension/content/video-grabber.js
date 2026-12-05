/**
 * NexusDM Floating Video Grabber Content Script
 * Renders an IDM-style floating bar ("[▶ Download this video] [?] [×]") in Shadow DOM
 * with a numbered quality dropdown (1080p HD, 720p HD, 480p, 360p, Audio, etc.).
 */

(() => {
  if (window.__nexusdmContentInitialized) return;
  window.__nexusdmContentInitialized = true;

  let detectedMedia = [];
  let probedData = { url: '', title: '', formats: [] };
  let isProbing = false;
  let probingUrl = '';
  let probeAttemptedUrl = '';
  let probeNote = '';
  let probeNonce = 0;
  let lastObservedUrl = location.href;
  let dismissedForPage = false;
  let settingsCache = { showFloatingButton: true, excludedDomains: [] };
  const attachedVideos = new Map(); // videoEl -> { host, menu, refreshPos, rebuildMenu }
  let rafScheduled = false;

  function formatBytes(bytes) {
    if (!bytes || bytes <= 0) return '';
    const units = ['B', 'KB', 'MB', 'GB'];
    let val = bytes;
    let i = 0;
    while (val >= 1024 && i < units.length - 1) {
      val /= 1024;
      i++;
    }
    return `${val.toFixed(i === 0 ? 0 : 1)} ${units[i]}`;
  }

  function cleanPageTitle() {
    return (probedData.title || document.title || 'video')
      .replace(/^\(\d+\)\s*/, '')
      .replace(/\s*-\s*YouTube$/i, '')
      .trim()
      .slice(0, 75);
  }

  function isCurrentSiteExcluded() {
    const host = location.hostname.toLowerCase();
    return (settingsCache.excludedDomains || []).some(
      (d) => host === d || host.endsWith('.' + d)
    );
  }

  async function ensureFormatsProbed(forceRetry = false) {
    const targetUrl = location.href;
    if (!targetUrl.startsWith('http')) return;
    if (probedData.url === targetUrl && probedData.formats.length > 0) {
      return;
    }
    if (isProbing && probingUrl === targetUrl) return;
    if (!forceRetry && probeAttemptedUrl === targetUrl) return;

    const myNonce = ++probeNonce;
    isProbing = true;
    probingUrl = targetUrl;
    probeAttemptedUrl = targetUrl;
    probeNote = '';
    refreshOpenMenus();
    try {
      const res = await chrome.runtime.sendMessage({
        type: 'PROBE_PAGE_VIDEO',
        pageUrl: targetUrl
      });
      if (myNonce !== probeNonce) return;
      if (res?.ok && Array.isArray(res.formats) && res.formats.length > 0) {
        probedData = {
          url: res.url || targetUrl,
          title: res.title || document.title,
          formats: res.formats
        };
        probeNote = '';
      } else {
        probeNote = res?.error || 'Use Download Best Quality above (play video first if formats did not list yet).';
      }
    } catch {
      if (myNonce === probeNonce) {
        probeNote = 'Use Download Best Quality above or reload extension.';
      }
    } finally {
      if (myNonce === probeNonce) {
        isProbing = false;
        probingUrl = '';
      }
      refreshOpenMenus();
    }
  }

  function refreshOpenMenus() {
    for (const entry of attachedVideos.values()) {
      if (entry.menu.classList.contains('open')) {
        entry.rebuildMenu();
      }
    }
  }

  function createShadowOverlay(videoEl) {
    const host = document.createElement('div');
    host.className = 'nexusdm-video-overlay-host';
    const shadow = host.attachShadow({ mode: 'open' });

    const style = document.createElement('style');
    style.textContent = `
      :host {
        position: fixed;
        z-index: 2147483646;
        pointer-events: auto;
        font-family: "Segoe UI", system-ui, -apple-system, sans-serif;
        color-scheme: dark;
      }
      .wrap {
        position: relative;
        display: inline-flex;
        flex-direction: column;
        align-items: flex-end;
      }
      .bar {
        display: inline-flex;
        align-items: center;
        border: 1px solid rgba(0, 240, 255, 0.78);
        border-top: 2px solid #FCEE0A;
        border-radius: 4px;
        background: rgba(9, 11, 18, 0.94);
        backdrop-filter: blur(8px);
        box-shadow: 0 4px 18px rgba(0, 240, 255, 0.24), 0 4px 16px rgba(0, 0, 0, 0.65);
        overflow: hidden;
      }
      .pill {
        display: inline-flex;
        align-items: center;
        gap: 6px;
        min-height: 28px;
        padding: 4px 10px;
        border: none;
        background: transparent;
        color: #FCEE0A;
        font-size: 12px;
        font-weight: 700;
        cursor: pointer;
      }
      .pill:hover, .pill:focus-visible {
        background: #FCEE0A;
        color: #090B12;
        outline: none;
      }
      .pill:hover .play-tri, .pill:focus-visible .play-tri {
        border-left-color: #090B12;
      }
      .icon-btn {
        display: inline-flex;
        align-items: center;
        justify-content: center;
        width: 24px;
        height: 28px;
        border: none;
        border-left: 1px solid rgba(0, 240, 255, 0.28);
        background: transparent;
        color: #00F0FF;
        font-size: 12px;
        font-weight: 700;
        cursor: pointer;
      }
      .icon-btn:hover, .icon-btn:focus-visible {
        background: rgba(0, 240, 255, 0.22);
        color: #F8FAFC;
        outline: none;
      }
      .play-tri {
        width: 0;
        height: 0;
        border-left: 8px solid #FCEE0A;
        border-top: 5px solid transparent;
        border-bottom: 5px solid transparent;
        flex-shrink: 0;
      }
      .menu {
        margin-top: 4px;
        min-width: 440px;
        max-width: min(640px, 92vw);
        max-height: 360px;
        overflow-y: auto;
        background: rgba(9, 11, 18, 0.98);
        border: 1px solid #00F0FF;
        border-radius: 5px;
        padding: 6px;
        box-shadow: 0 14px 32px rgba(0, 0, 0, 0.78), 0 0 18px rgba(0, 240, 255, 0.18);
        display: none;
        flex-direction: column;
        gap: 3px;
      }
      .menu.open {
        display: flex;
      }
      .menu-btn {
        display: flex;
        justify-content: space-between;
        align-items: center;
        gap: 8px;
        width: 100%;
        padding: 7px 10px;
        border: 1px solid transparent;
        border-radius: 4px;
        background: transparent;
        color: #E2E8F0;
        font-size: 12px;
        text-align: left;
        cursor: pointer;
      }
      .menu-btn:hover, .menu-btn:focus-visible {
        background: #00F0FF;
        color: #090B12;
        font-weight: 600;
        outline: none;
      }
      .menu-btn.primary {
        background: rgba(252, 238, 10, 0.14);
        border-color: rgba(252, 238, 10, 0.42);
        color: #FCEE0A;
        font-weight: 700;
      }
      .menu-btn.primary:hover, .menu-btn.primary:focus-visible {
        background: #FCEE0A;
        color: #090B12;
      }
      .meta {
        color: #00F0FF;
        font-size: 11px;
        font-weight: 700;
        flex-shrink: 0;
        white-space: nowrap;
      }
      .menu-btn:hover .meta, .menu-btn:focus-visible .meta,
      .menu-btn:hover .title-clip, .menu-btn:focus-visible .title-clip {
        color: #090B12;
      }
      .fmt-main {
        flex-shrink: 0;
        white-space: nowrap;
        font-weight: 600;
      }
      .title-clip {
        overflow: hidden;
        text-overflow: ellipsis;
        white-space: nowrap;
        min-width: 0;
        flex: 1 1 auto;
        color: #94A3B8;
        font-size: 11px;
      }
      .label {
        overflow: hidden;
        text-overflow: ellipsis;
        white-space: nowrap;
        min-width: 0;
      }
      .sep {
        height: 1px;
        background: rgba(0, 240, 255, 0.25);
        margin: 3px 4px;
      }
      .status-note {
        padding: 6px 10px;
        color: #94A3B8;
        font-size: 12px;
      }
    `;

    const wrap = document.createElement('div');
    wrap.className = 'wrap';

    const bar = document.createElement('div');
    bar.className = 'bar';

    const pill = document.createElement('button');
    pill.type = 'button';
    pill.className = 'pill';
    pill.setAttribute('aria-label', 'Download this video with NexusDM');
    pill.innerHTML = '<span class="play-tri"></span><span>Download this video</span>';

    const helpBtn = document.createElement('button');
    helpBtn.type = 'button';
    helpBtn.className = 'icon-btn';
    helpBtn.title = 'NexusDM Video Grabber Info';
    helpBtn.textContent = '?';

    const closeBtn = document.createElement('button');
    closeBtn.type = 'button';
    closeBtn.className = 'icon-btn';
    closeBtn.title = 'Hide video bar (reappears on refresh)';
    closeBtn.textContent = '×';

    const menu = document.createElement('div');
    menu.className = 'menu';

    function rebuildMenu() {
      menu.replaceChildren();
      const title = cleanPageTitle();
      const hasCurrentFormats = probedData.url === location.href && probedData.formats.length > 0;

      // Top quick action (like IDM's "Download all" / Best Quality)
      const bestBtn = document.createElement('button');
      bestBtn.type = 'button';
      bestBtn.className = 'menu-btn primary';
      bestBtn.innerHTML = '<span class="label">Download Best Quality (Auto)</span><span class="meta">MP4</span>';
      bestBtn.addEventListener('click', async () => {
        menu.classList.remove('open');
        await chrome.runtime.sendMessage({
          type: 'DOWNLOAD_ITEM',
          url: location.href,
          filename: title + '.mp4',
          mediaType: 'ytdlp',
          useYtdlp: true,
          showDialog: false,
          pageUrl: location.href
        });
      });
      menu.appendChild(bestBtn);

      const sep1 = document.createElement('div');
      sep1.className = 'sep';
      menu.appendChild(sep1);

      // Numbered quality list (format/resolution shown in full, long video titles cleanly ellipsized)
      let itemIdx = 1;
      if (hasCurrentFormats) {
        for (const fmt of probedData.formats) {
          const b = document.createElement('button');
          b.type = 'button';
          b.className = 'menu-btn';
          const lbl = document.createElement('span');
          lbl.className = 'fmt-main';
          lbl.textContent = `${itemIdx}. ${fmt.label}`;
          const nameSpan = document.createElement('span');
          nameSpan.className = 'title-clip';
          nameSpan.textContent = `— ${title}`;
          nameSpan.title = `${title}, ${fmt.label}`;
          const meta = document.createElement('span');
          meta.className = 'meta';
          meta.textContent = formatBytes(fmt.filesize);
          b.appendChild(lbl);
          b.appendChild(nameSpan);
          if (meta.textContent) b.appendChild(meta);
          b.addEventListener('click', async () => {
            menu.classList.remove('open');
            const ext = fmt.ext || 'mp4';
            await chrome.runtime.sendMessage({
              type: 'DOWNLOAD_ITEM',
              url: location.href,
              filename: `${title}.${ext}`,
              mediaType: 'ytdlp',
              useYtdlp: true,
              formatId: fmt.format_id,
              fileSize: fmt.filesize || -1,
              showDialog: false,
              pageUrl: location.href
            });
          });
          menu.appendChild(b);
          itemIdx++;
        }
      } else if (isProbing && probingUrl === location.href) {
        const loading = document.createElement('div');
        loading.className = 'status-note';
        loading.textContent = 'Detecting available video qualities...';
        menu.appendChild(loading);
      } else if (probeNote && detectedMedia.length === 0) {
        const note = document.createElement('div');
        note.className = 'status-note';
        note.textContent = probeNote;
        menu.appendChild(note);
      }

      // Direct <video src> if HTTP(S)
      const src = videoEl.currentSrc || videoEl.src || '';
      if (src.startsWith('http://') || src.startsWith('https://')) {
        const b = document.createElement('button');
        b.type = 'button';
        b.className = 'menu-btn';
        const lbl = document.createElement('span');
        lbl.className = 'fmt-main';
        lbl.textContent = `${itemIdx}. Direct Video Stream`;
        const nameSpan = document.createElement('span');
        nameSpan.className = 'title-clip';
        nameSpan.textContent = `— ${title}`;
        const meta = document.createElement('span');
        meta.className = 'meta';
        meta.textContent = 'MP4';
        b.appendChild(lbl);
        b.appendChild(nameSpan);
        b.appendChild(meta);
        b.addEventListener('click', async () => {
          menu.classList.remove('open');
          await chrome.runtime.sendMessage({
            type: 'DOWNLOAD_ITEM',
            url: src,
            filename: `${title}.mp4`,
            showDialog: false,
            pageUrl: location.href
          });
        });
        menu.appendChild(b);
        itemIdx++;
      }

      // Sniffed HLS / DASH / Media streams
      for (const item of detectedMedia.slice(0, 6)) {
        if (item.url === src) continue;
        const b = document.createElement('button');
        b.type = 'button';
        b.className = 'menu-btn';
        const mType = (item.mediaType || 'direct').toUpperCase();
        const ext = (item.mimeType || '').split('/').pop()?.split(';')[0]?.toUpperCase() || mType;
        const lbl = document.createElement('span');
        lbl.className = 'fmt-main';
        lbl.textContent = `${itemIdx}. ${ext} Stream`;
        const nameSpan = document.createElement('span');
        nameSpan.className = 'title-clip';
        nameSpan.textContent = `— ${item.label || 'Media Stream'}`;
        nameSpan.title = item.label || item.url;
        const meta = document.createElement('span');
        meta.className = 'meta';
        meta.textContent = `${mType} ${formatBytes(item.fileSize)}`.trim();
        b.appendChild(lbl);
        b.appendChild(nameSpan);
        b.appendChild(meta);
        b.addEventListener('click', async () => {
          menu.classList.remove('open');
          await chrome.runtime.sendMessage({
            type: 'DOWNLOAD_ITEM',
            url: item.url,
            filename: item.label || 'video.mp4',
            mimeType: item.mimeType || '',
            mediaType: item.mediaType || 'direct',
            fileSize: item.fileSize ?? -1,
            showDialog: false,
            pageUrl: location.href
          });
        });
        menu.appendChild(b);
        itemIdx++;
      }
    }

    pill.addEventListener('click', async (e) => {
      e.stopPropagation();
      const willOpen = !menu.classList.contains('open');
      menu.classList.toggle('open');
      if (willOpen) {
        rebuildMenu();
        await ensureFormatsProbed(true);
      }
    });

    helpBtn.addEventListener('click', (e) => {
      e.stopPropagation();
      menu.classList.add('open');
      rebuildMenu();
      const sep = document.createElement('div');
      sep.className = 'sep';
      menu.appendChild(sep);

      const info = document.createElement('div');
      info.className = 'status-note';
      info.textContent = 'Select a quality above to auto-start. Press × to hide only until you refresh, or disable below:';
      menu.appendChild(info);

      const disSiteBtn = document.createElement('button');
      disSiteBtn.type = 'button';
      disSiteBtn.className = 'menu-btn';
      disSiteBtn.textContent = `Disable video popup on ${location.hostname}`;
      disSiteBtn.addEventListener('click', async () => {
        menu.classList.remove('open');
        await chrome.runtime.sendMessage({ type: 'EXCLUDE_DOMAIN', domain: location.hostname });
        settingsCache.excludedDomains.push(location.hostname);
        cleanupAllOverlays();
      });
      menu.appendChild(disSiteBtn);

      const disAllBtn = document.createElement('button');
      disAllBtn.type = 'button';
      disAllBtn.className = 'menu-btn';
      disAllBtn.textContent = 'Disable video popup everywhere (re-enable in extension icon)';
      disAllBtn.addEventListener('click', async () => {
        menu.classList.remove('open');
        settingsCache.showFloatingButton = false;
        await chrome.runtime.sendMessage({
          type: 'UPDATE_SETTINGS',
          settings: { showFloatingButton: false }
        });
        cleanupAllOverlays();
      });
      menu.appendChild(disAllBtn);
    });

    closeBtn.addEventListener('click', (e) => {
      e.stopPropagation();
      menu.classList.remove('open');
      // Hide ONLY for this page view; refreshing or navigating brings it back cleanly
      dismissedForPage = true;
      cleanupAllOverlays();
    });

    document.addEventListener('click', (e) => {
      if (!host.contains(e.target)) {
        menu.classList.remove('open');
      }
    });

    bar.appendChild(pill);
    bar.appendChild(helpBtn);
    bar.appendChild(closeBtn);
    wrap.appendChild(bar);
    wrap.appendChild(menu);
    shadow.appendChild(style);
    shadow.appendChild(wrap);
    document.documentElement.appendChild(host);

    function refreshPos() {
      const rect = videoEl.getBoundingClientRect();
      const visible =
        rect.width >= 160 &&
        rect.height >= 90 &&
        rect.bottom > 0 &&
        rect.right > 0 &&
        rect.top < window.innerHeight &&
        rect.left < window.innerWidth;
      if (!visible || dismissedForPage || !settingsCache.showFloatingButton || isCurrentSiteExcluded()) {
        host.style.display = 'none';
        return;
      }
      host.style.display = 'block';
      const top = Math.max(8, rect.top + 8);
      const right = Math.max(8, window.innerWidth - rect.right + 8);
      host.style.top = `${top}px`;
      host.style.right = `${right}px`;
    }

    return { host, menu, refreshPos, rebuildMenu };
  }

  function cleanupAllOverlays() {
    for (const [, entry] of attachedVideos.entries()) {
      entry.host.remove();
    }
    attachedVideos.clear();
  }

  function scanAndSyncVideos() {
    rafScheduled = false;
    if (location.href !== lastObservedUrl) {
      lastObservedUrl = location.href;
      dismissedForPage = false;
      probeAttemptedUrl = '';
      probeNote = '';
      isProbing = false;
      probingUrl = '';
      probeNonce++;
      probedData = { url: '', title: '', formats: [] };
      setTimeout(() => {
        if (probedData.url !== location.href || probedData.formats.length === 0) {
          ensureFormatsProbed(true);
        }
      }, 650);
    }

    if (dismissedForPage || !settingsCache.showFloatingButton || isCurrentSiteExcluded()) {
      cleanupAllOverlays();
      return;
    }

    const activeSet = new Set(document.querySelectorAll('video'));
    for (const [vid, entry] of attachedVideos.entries()) {
      if (!activeSet.has(vid) || !vid.isConnected) {
        entry.host.remove();
        attachedVideos.delete(vid);
      }
    }

    let hasNewPlayer = false;
    for (const vid of activeSet) {
      if (!attachedVideos.has(vid)) {
        attachedVideos.set(vid, createShadowOverlay(vid));
      }
      const entry = attachedVideos.get(vid);
      entry.refreshPos();
      const rect = vid.getBoundingClientRect();
      if (rect.width >= 200 && rect.height >= 120 && probedData.url !== location.href) {
        hasNewPlayer = true;
      }
    }

    // Background-probe qualities automatically when a real video player appears (just like IDM)
    if (hasNewPlayer && window === window.top && location.href.startsWith('http')) {
      ensureFormatsProbed();
    }
  }

  function scheduleSync() {
    if (rafScheduled) return;
    rafScheduled = true;
    requestAnimationFrame(scanAndSyncVideos);
  }

  async function init() {
    try {
      const resp = await chrome.runtime.sendMessage({
        type: 'GET_TAB_MEDIA',
        pageUrl: location.href
      });
      if (resp?.ok) {
        detectedMedia = resp.media || [];
        if (resp.probed) probedData = resp.probed;
        settingsCache = { ...settingsCache, ...(resp.settings || {}) };
      }
    } catch {
      // Service worker waking up
    }

    scheduleSync();
    const obs = new MutationObserver(scheduleSync);
    obs.observe(document.documentElement, { childList: true, subtree: true });
    window.addEventListener('scroll', scheduleSync, { passive: true });
    window.addEventListener('resize', scheduleSync, { passive: true });
    window.addEventListener('yt-navigate-finish', () => {
      scheduleSync();
      setTimeout(() => ensureFormatsProbed(true), 450);
    }, { passive: true });
  }

  chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
    if (msg?.type === 'MEDIA_LIST_UPDATED' && Array.isArray(msg.media)) {
      detectedMedia = msg.media;
      refreshOpenMenus();
    } else if (msg?.type === 'VIDEO_FORMATS_UPDATED' && Array.isArray(msg.formats)) {
      probedData = {
        url: msg.url || location.href,
        title: msg.title || document.title,
        formats: msg.formats
      };
      refreshOpenMenus();
    } else if (msg?.type === 'SETTINGS_UPDATED' && msg.settings) {
      settingsCache = { ...settingsCache, ...msg.settings };
      scheduleSync();
    } else if (msg?.type === 'HAS_VIDEO') {
      const hasVideo = Array.from(document.querySelectorAll('video')).some((v) => {
        const r = v.getBoundingClientRect();
        return r.width >= 160 && r.height >= 90;
      });
      sendResponse({ hasVideo });
    }
  });

    chrome.storage.onChanged.addListener((changes, areaName) => {
      if (areaName === 'local' && changes.nexusdmSettings?.newValue) {
        settingsCache = { ...settingsCache, ...changes.nexusdmSettings.newValue };
        scheduleSync();
      }
    });

    init();
  })();
