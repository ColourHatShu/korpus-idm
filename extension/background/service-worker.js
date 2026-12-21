/**
 * NexusDM Manifest V3 Service Worker
 * - Intercepts matching browser downloads via chrome.downloads
 * - Sniffs streaming media (MP4, WebM, HLS .m3u8, DASH .mpd, audio) via webRequest
 * - Registers context menus ("Download with NexusDM", "Download all links")
 * - Bridges to the local NexusDM desktop app via Chromium Native Messaging
 * - Stores all runtime state in chrome.storage (zero persistent global state)
 */

const NATIVE_HOST_NAME = 'com.idmclone.native';

const DEFAULT_SETTINGS = {
  autoCapture: true,
  showFloatingButton: true,
  minAutoCaptureKb: 0,
  captureExtensions: [
    '3gp', '7z', 'aac', 'apk', 'avi', 'bin', 'bz2', 'dmg', 'doc', 'docx',
    'epub', 'exe', 'flac', 'flv', 'gz', 'iso', 'm4a', 'm4v', 'mkv', 'mov',
    'mp3', 'mp4', 'mpeg', 'mpg', 'msi', 'msix', 'ogg', 'opus', 'pdf', 'ppt',
    'pptx', 'rar', 'tar', 'torrent', 'wav', 'webm', 'wma', 'wmv', 'xls',
    'xlsx', 'xz', 'zip'
  ],
  excludedDomains: []
};

const MEDIA_EXT_RE = /\.(mp4|webm|mkv|mov|flv|m4v|m4a|mp3|aac|ogg|opus|flac|m3u8|mpd)(\?|#|$)/i;
const MEDIA_MIME_PREFIXES = ['video/', 'audio/'];
const MANIFEST_MIMES = new Set([
  'application/vnd.apple.mpegurl',
  'application/x-mpegurl',
  'audio/mpegurl',
  'application/dash+xml'
]);

// Short per-tab async queue solely to serialize concurrent storage.session updates
const tabWriteQueues = new Map();

function enqueueTabTask(tabId, fn) {
  const prev = tabWriteQueues.get(tabId) || Promise.resolve();
  const next = (async () => {
    try {
      await prev;
    } catch {
      // Ignore prior task errors so subsequent updates continue
    }
    try {
      return await fn();
    } finally {
      if (tabWriteQueues.get(tabId) === next) {
        tabWriteQueues.delete(tabId);
      }
    }
  })();
  tabWriteQueues.set(tabId, next);
  return next;
}

async function getSettings() {
  const stored = await chrome.storage.local.get('nexusdmSettings');
  return { ...DEFAULT_SETTINGS, ...(stored.nexusdmSettings || {}) };
}

function getHostname(urlStr) {
  try {
    return new URL(urlStr).hostname.toLowerCase();
  } catch {
    return '';
  }
}

function isDomainExcluded(urlStr, excludedDomains) {
  const host = getHostname(urlStr);
  if (!host) return false;
  return (excludedDomains || []).some((d) => {
    const clean = String(d || '').trim().toLowerCase();
    return clean && (host === clean || host.endsWith('.' + clean));
  });
}

function getFileExtension(urlStr, filename) {
  const candidate = filename || (() => {
    try {
      return new URL(urlStr).pathname;
    } catch {
      return urlStr.split('?')[0];
    }
  })();
  const dotIdx = candidate.lastIndexOf('.');
  if (dotIdx < 0) return '';
  return candidate.slice(dotIdx + 1).toLowerCase().split(/[?#]/)[0];
}

function detectMediaType(urlStr, mimeType) {
  const cleanUrl = urlStr.split('?')[0].toLowerCase();
  const mime = String(mimeType || '').split(';')[0].trim().toLowerCase();
  if (cleanUrl.endsWith('.m3u8') || mime.includes('mpegurl')) return 'hls';
  if (cleanUrl.endsWith('.mpd') || mime === 'application/dash+xml') return 'dash';
  return 'direct';
}

async function sendToNativeHost(payload) {
  try {
    const response = await chrome.runtime.sendNativeMessage(NATIVE_HOST_NAME, payload);
    return response || { ok: false, error: 'Empty response from native host.' };
  } catch (err) {
    return {
      ok: false,
      error: err?.message || 'Native host unreachable. Ensure Native Messaging is installed in NexusDM Options.'
    };
  }
}

async function notifyUser(title, message) {
  try {
    await chrome.notifications.create({
      type: 'basic',
      iconUrl: chrome.runtime.getURL('icons/icon-128.png'),
      title,
      message
    });
  } catch (err) {
    console.warn('Notification error:', err);
  }
}

async function updateTabBadge(tabId, count) {
  if (tabId < 0) return;
  try {
    await chrome.action.setBadgeText({
      tabId,
      text: count > 0 ? String(count) : ''
    });
    if (count > 0) {
      await chrome.action.setBadgeBackgroundColor({ tabId, color: '#090B12' });
    }
  } catch {
    // Tab may already be closed
  }
}

async function recordTabMedia(tabId, mediaEntry) {
  if (tabId < 0 || !mediaEntry.url) return;
  await enqueueTabTask(tabId, async () => {
    const key = `tabMedia:${tabId}`;
    const data = await chrome.storage.session.get(key);
    const list = Array.isArray(data[key]) ? data[key] : [];
    const existingIdx = list.findIndex((item) => item.url === mediaEntry.url);
    if (existingIdx >= 0) {
      list[existingIdx] = { ...list[existingIdx], ...mediaEntry };
    } else {
      list.unshift(mediaEntry);
      if (list.length > 40) list.length = 40;
    }
    await chrome.storage.session.set({ [key]: list });
    await updateTabBadge(tabId, list.length);
    try {
      await chrome.tabs.sendMessage(tabId, { type: 'MEDIA_LIST_UPDATED', media: list });
    } catch {
      // Tab may not have content script injected (e.g. chrome://)
    }
  });
}

async function getTabMedia(tabId) {
  if (tabId < 0) return [];
  const key = `tabMedia:${tabId}`;
  const data = await chrome.storage.session.get(key);
  return Array.isArray(data[key]) ? data[key] : [];
}

async function clearTabMedia(tabId) {
  if (tabId < 0) return;
  await enqueueTabTask(tabId, async () => {
    await chrome.storage.session.remove([`tabMedia:${tabId}`, `tabFormats:${tabId}`]);
    await updateTabBadge(tabId, 0);
  });
}

async function getTabProbedFormats(tabId, pageUrl) {
  if (tabId < 0) return null;
  const key = `tabFormats:${tabId}`;
  const data = await chrome.storage.session.get(key);
  const entry = data[key];
  if (!entry || (pageUrl && entry.url !== pageUrl)) return null;
  if (Date.now() - (entry.probedAt || 0) > 300000) return null;
  return entry;
}

async function getHttpCookieHeader(targetUrl) {
  try {
    if (!chrome.cookies || !targetUrl || !String(targetUrl).startsWith('http')) return '';
    const list = await chrome.cookies.getAll({ url: targetUrl });
    const byName = new Map();
    for (const c of list || []) {
      if (c.name && !byName.has(c.name)) {
        byName.set(c.name, c.value ?? '');
      }
    }
    if (byName.size === 0) return '';
    return Array.from(byName.entries())
      .map(([k, v]) => `${k}=${v}`)
      .join('; ');
  } catch {
    return '';
  }
}

function isTransientCdnRedirect(urlStr) {
  try {
    const u = new URL(urlStr);
    const host = u.hostname.toLowerCase();
    const path = u.pathname.toLowerCase();
    if (host.endsWith('dropboxusercontent.com') && path.includes('/cd/0/get/')) return true;
    if (host === 'objects.githubusercontent.com' || host.endsWith('.googleusercontent.com')) return true;
    if (host.endsWith('mediafire.com') && path.includes('/')) return true;
    return false;
  } catch {
    return false;
  }
}

async function getNetscapeCookiesForUrl(targetUrl) {
  try {
    if (!chrome.cookies || !targetUrl || !targetUrl.startsWith('http')) return '';
    const parsed = new URL(targetUrl);
    const seen = new Set();
    const merged = [];
    const addList = (arr) => {
      for (const c of arr || []) {
        const key = `${c.domain}|${c.path}|${c.name}`;
        if (!seen.has(key)) {
          seen.add(key);
          merged.push(c);
        }
      }
    };
    addList(await chrome.cookies.getAll({ url: targetUrl }));
    if (parsed.hostname.endsWith('youtube.com') || parsed.hostname.endsWith('youtu.be')) {
      addList(await chrome.cookies.getAll({ domain: 'youtube.com' }));
    }
    if (!merged.length) return '';
    const lines = ['# Netscape HTTP Cookie File'];
    for (const c of merged) {
      const dom = c.domain.startsWith('.') ? c.domain : (c.hostOnly ? c.domain : `.${c.domain}`);
      const includeSub = dom.startsWith('.') ? 'TRUE' : 'FALSE';
      const secure = c.secure ? 'TRUE' : 'FALSE';
      const exp = c.expirationDate ? Math.floor(c.expirationDate) : 0;
      lines.push(`${dom}\t${includeSub}\t${c.path || '/'}\t${secure}\t${exp}\t${c.name}\t${c.value}`);
    }
    return lines.join('\n') + '\n';
  } catch {
    return '';
  }
}

async function extractPlayerFormatsFromTab(tabId, pageUrl) {
  if (tabId < 0 || !pageUrl || !pageUrl.startsWith('http')) return null;
  let expectedId = '';
  try {
    const u = new URL(pageUrl);
    if (!u.hostname.endsWith('youtube.com') && !u.hostname.endsWith('youtu.be')) {
      return null;
    }
    expectedId =
      u.searchParams.get('v') ||
      (u.pathname.match(/\/(?:shorts|embed|live)\/([^/?#]+)/)?.[1] || '') ||
      (u.hostname.endsWith('youtu.be') ? u.pathname.replace(/^\/+/, '').split('/')[0] : '');
  } catch {
    return null;
  }

  try {
    const injected = await chrome.scripting.executeScript({
      target: { tabId },
      world: 'MAIN',
      args: [expectedId],
      func: (expId) => {
        try {
          let pr = null;
          const mp = document.getElementById('movie_player');
          if (mp && typeof mp.getPlayerResponse === 'function') {
            const cand = mp.getPlayerResponse();
            if (cand && (!expId || cand.videoDetails?.videoId === expId)) {
              pr = cand;
            }
          }
          if (!pr && window.ytInitialPlayerResponse) {
            const cand = window.ytInitialPlayerResponse;
            if (!expId || cand.videoDetails?.videoId === expId) {
              pr = cand;
            }
          }
          if (!pr || !pr.streamingData) return null;
          const title = String(pr.videoDetails?.title || document.title || 'video')
            .replace(/\s*-\s*YouTube$/i, '')
            .trim();
          const allRaw = [
            ...(Array.isArray(pr.streamingData.adaptiveFormats) ? pr.streamingData.adaptiveFormats : []),
            ...(Array.isArray(pr.streamingData.formats) ? pr.streamingData.formats : [])
          ];
          if (!allRaw.length) return null;

          let bestM4a = null;
          let bestAudio = null;
          for (const f of allRaw) {
            const mime = String(f.mimeType || '').toLowerCase();
            if (!mime.startsWith('audio/')) continue;
            const br = Number(f.bitrate || f.averageBitrate || 0);
            if (mime.includes('audio/mp4') && (!bestM4a || br > Number(bestM4a.bitrate || 0))) {
              bestM4a = f;
            }
            if (!bestAudio || br > Number(bestAudio.bitrate || 0)) {
              bestAudio = f;
            }
          }
          const chosenAudio = bestM4a || bestAudio;
          const aKbps = chosenAudio ? Math.round(Number(chosenAudio.bitrate || 128000) / 1000) : 128;
          const aBytes = chosenAudio ? Number(chosenAudio.contentLength || 0) : 0;

          const byHeight = new Map();
          for (const f of allRaw) {
            const mime = String(f.mimeType || '').toLowerCase();
            if (!mime.startsWith('video/')) continue;
            const h = Number(f.height || 0);
            if (h <= 0) continue;
            const isMp4 = mime.includes('video/mp4');
            const isAvc = mime.includes('avc1') || mime.includes('h264');
            const isAv1 = mime.includes('av01');
            const hasAudio = mime.includes('mp4a') || mime.includes('opus');
            const kbps = Math.round(Number(f.bitrate || f.averageBitrate || 0) / 1000);
            const vBytes = Number(f.contentLength || 0);
            const score = (isMp4 ? 100 : 20) + (isAvc ? 50 : (isAv1 ? 25 : 10)) + (kbps / 100000);
            const prev = byHeight.get(h);
            if (!prev || score > prev._score) {
              const ext = isMp4 ? 'mp4' : 'mkv';
              const audObj = hasAudio ? null : (isMp4 ? (bestM4a || bestAudio) : (bestAudio || bestM4a));
              const audBytes = audObj ? Number(audObj.contentLength || 0) : 0;
              const audKbps = audObj ? Math.round(Number(audObj.bitrate || 128000) / 1000) : (hasAudio ? 0 : 128);
              const totalKbps = kbps + audKbps;
              const estBytes = vBytes > 0 ? (vBytes + audBytes) : 0;
              const hdTag = h >= 720 ? ' HD' : '';
              const kbpsTxt = totalKbps > 0 ? `, ${totalKbps} kbps` : '';
              const fmtId = audObj ? `${f.itag}+${audObj.itag}` : String(f.itag);
              byHeight.set(h, {
                format_id: fmtId,
                ext,
                height: h,
                tbr: totalKbps,
                filesize: estBytes,
                label: `${ext.toUpperCase()} file, quality ${h}p${hdTag}${kbpsTxt}`,
                _score: score
              });
            }
          }

          const out = Array.from(byHeight.values())
            .sort((a, b) => b.height - a.height)
            .map(({ _score, ...rest }) => rest);

          if (chosenAudio) {
            const aMime = String(chosenAudio.mimeType || '').toLowerCase();
            const aExt = aMime.includes('mp4') ? 'm4a' : 'webm';
            out.push({
              format_id: String(chosenAudio.itag),
              ext: aExt,
              height: 0,
              tbr: aKbps,
              filesize: aBytes,
              label: `Audio Only (${aExt.toUpperCase()}, ${aKbps} kbps)`
            });
          }
          return out.length ? { ok: true, title, formats: out, source: 'page-player' } : null;
        } catch {
          return null;
        }
      }
    });
    return injected?.[0]?.result || null;
  } catch {
    return null;
  }
}

async function probeTabVideoFormats(tabId, pageUrl) {
  if (!pageUrl || !pageUrl.startsWith('http')) {
    return { ok: false, error: 'Unsupported URL' };
  }
  try {
    const parsed = new URL(pageUrl);
    const host = parsed.hostname.toLowerCase();
    const path = parsed.pathname.toLowerCase();
    // Skip search/listing/forum pages so yt-dlp never rate-limits YouTube search results or spams logs
    if (
      (host.endsWith('youtube.com') && (path === '/results' || path === '/' || path.startsWith('/feed/'))) ||
      path.includes('/search') ||
      path.includes('/tracker.php') ||
      path.includes('/viewtopic.php') ||
      path.includes('/dl.php') ||
      path.startsWith('/user/') ||
      (host === 'github.com' && path.includes('/issues'))
    ) {
      return { ok: false, formats: [], error: 'Not a video watch page.' };
    }
  } catch {
    return { ok: false, error: 'Invalid URL' };
  }
  const existing = await getTabProbedFormats(tabId, pageUrl);
  if (existing && Array.isArray(existing.formats) && existing.formats.length > 0) {
    return { ok: true, ...existing };
  }

  // Fast-path: read YouTube's active HTML5 player response in-tab (<10ms, zero bot-check triggers)
  let entry = null;
  const pageExtracted = await extractPlayerFormatsFromTab(tabId, pageUrl);
  if (pageExtracted?.ok && Array.isArray(pageExtracted.formats) && pageExtracted.formats.length > 0) {
    entry = {
      url: pageUrl,
      title: pageExtracted.title || '',
      formats: pageExtracted.formats,
      probedAt: Date.now()
    };
  } else {
    const cookieData = await getNetscapeCookiesForUrl(pageUrl);
    const res = await sendToNativeHost({ action: 'probe_video', url: pageUrl, cookieData });
    if (!res?.ok || !Array.isArray(res.formats) || res.formats.length === 0) {
      return {
        ok: false,
        formats: [],
        error: res?.error || 'No downloadable video qualities detected on this URL yet.'
      };
    }
    entry = {
      url: pageUrl,
      title: res.title || '',
      formats: res.formats,
      probedAt: Date.now()
    };
  }

  if (tabId >= 0 && entry.formats.length > 0) {
    await chrome.storage.session.set({ [`tabFormats:${tabId}`]: entry });
    const media = await getTabMedia(tabId);
    await updateTabBadge(tabId, Math.max(media.length, entry.formats.length));
    try {
      await chrome.tabs.sendMessage(tabId, { type: 'VIDEO_FORMATS_UPDATED', ...entry });
    } catch {
      // Tab may not have listener ready
    }
  }
  return { ok: true, ...entry };
}

async function sendDownloadToDesktop(details) {
  const cookieUrl = details.pageUrl || details.referer || details.url;
  const isYtdlp = Boolean(details.useYtdlp || details.mediaType === 'ytdlp');
  const cookieData = isYtdlp ? await getNetscapeCookiesForUrl(cookieUrl) : '';
  // Strictly send cookies scoped ONLY to details.url (never leak third-party site cookies from referer/pageUrl)
  const cookies = isYtdlp ? '' : await getHttpCookieHeader(details.url);
  const cleanUrl = String(details.url || '').replace(/#$/, '');
  const cleanOrig = String(details.originalUrl || '').replace(/#$/, '');
  const payload = {
    action: 'add_download',
    url: cleanUrl,
    originalUrl: cleanOrig,
    filename: details.filename || '',
    referer: details.referer || '',
    pageUrl: details.pageUrl || details.referer || '',
    userAgent: navigator.userAgent,
    mimeType: details.mimeType || '',
    mediaType: details.mediaType || detectMediaType(cleanUrl, details.mimeType),
    fileSize: Number.isFinite(details.fileSize) ? details.fileSize : -1,
    formatId: details.formatId || '',
    useYtdlp: Boolean(details.useYtdlp),
    cookieData,
    cookies,
    checkReachable: Boolean(details.checkReachable),
    showDialog: details.showDialog !== undefined ? Boolean(details.showDialog) : undefined
  };
  const res = await sendToNativeHost(payload);
  if (!res.ok) {
    await notifyUser('NexusDM Bridge Error', res.error || 'Could not hand download to desktop app.');
  }
  return res;
}

// ------------------------------------------------------------------ Context Menus
async function createContextMenus() {
  await chrome.contextMenus.removeAll();
  chrome.contextMenus.create({
    id: 'nexusdm-download-target',
    title: 'Download with NexusDM',
    contexts: ['link', 'video', 'audio', 'image']
  });
  chrome.contextMenus.create({
    id: 'nexusdm-download-page-video',
    title: 'Download page video with NexusDM',
    contexts: ['page']
  });
  chrome.contextMenus.create({
    id: 'nexusdm-download-all-links',
    title: 'Download all links with NexusDM',
    contexts: ['page', 'selection']
  });
}

chrome.runtime.onInstalled.addListener(async (details) => {
  const existing = await chrome.storage.local.get(['nexusdmSettings', 'nexusdmCloseBtnMigrated']);
  if (!existing.nexusdmSettings) {
    await chrome.storage.local.set({ nexusdmSettings: DEFAULT_SETTINGS });
  } else if (!existing.nexusdmCloseBtnMigrated) {
    // One-time cleanup: older builds added video domains permanently on '×' click
    const cur = existing.nexusdmSettings;
    const cleaned = (cur.excludedDomains || []).filter(
      (d) => d !== 'www.youtube.com' && d !== 'youtube.com'
    );
    await chrome.storage.local.set({
      nexusdmSettings: { ...DEFAULT_SETTINGS, ...cur, excludedDomains: cleaned },
      nexusdmCloseBtnMigrated: true
    });
  }
  await createContextMenus();
});

chrome.runtime.onStartup.addListener(async () => {
  await createContextMenus();
});

chrome.contextMenus.onClicked.addListener(async (info, tab) => {
  const pageUrl = tab?.url || info.pageUrl || '';
  if (info.menuItemId === 'nexusdm-download-target') {
    const targetUrl = info.linkUrl || info.srcUrl || pageUrl;
    if (!targetUrl || !targetUrl.startsWith('http')) return;
    const res = await sendDownloadToDesktop({
      url: targetUrl,
      referer: pageUrl,
      pageUrl
    });
    if (res.ok) {
      await notifyUser('Sent to NexusDM', `Queued: ${targetUrl}`);
    }
    return;
  }

  if (info.menuItemId === 'nexusdm-download-page-video') {
    if (!pageUrl.startsWith('http')) return;
    const res = await sendDownloadToDesktop({
      url: pageUrl,
      referer: pageUrl,
      pageUrl,
      useYtdlp: true,
      mediaType: 'ytdlp'
    });
    if (res.ok) {
      await notifyUser('Video Probe Sent', `Analyzing video on: ${tab?.title || pageUrl}`);
    }
    return;
  }

  if (info.menuItemId === 'nexusdm-download-all-links' && tab?.id >= 0) {
    try {
      const [{ result: links }] = await chrome.scripting.executeScript({
        target: { tabId: tab.id },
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
      if (Array.isArray(links) && links.length > 0) {
        const res = await sendToNativeHost({
          action: 'add_batch',
          urls: links,
          referer: pageUrl
        });
        if (res.ok) {
          await notifyUser('Batch Sent to NexusDM', `Sent ${links.length} page links.`);
        } else {
          await notifyUser('NexusDM Bridge Error', res.error || 'Could not send batch.');
        }
      } else {
        await notifyUser('NexusDM', 'No HTTP/HTTPS links found on this page.');
      }
    } catch (err) {
      await notifyUser('NexusDM Error', err?.message || 'Unable to inspect page links.');
    }
  }
});

// ------------------------------------------------------------------ Download Interception
chrome.downloads.onDeterminingFilename.addListener((downloadItem, suggest) => {
  // We must keep Chrome download decision synchronous or return true for async suggest
  (async () => {
    try {
      const settings = await getSettings();
      const originalUrl = downloadItem.url || '';
      const finalUrl = downloadItem.finalUrl || '';
      const preferOriginal = Boolean(originalUrl && finalUrl && originalUrl !== finalUrl && isTransientCdnRedirect(finalUrl));
      const url = preferOriginal ? originalUrl : (finalUrl || originalUrl);
      if (!settings.autoCapture || !url.startsWith('http')) {
        suggest();
        return;
      }
      if (downloadItem.byExtensionId === chrome.runtime.id) {
        suggest();
        return;
      }
      if (isDomainExcluded(url, settings.excludedDomains) || isDomainExcluded(downloadItem.referrer || '', settings.excludedDomains)) {
        suggest();
        return;
      }

      const ext = getFileExtension(url, downloadItem.filename);
      // Tiny metadata files like .torrent are often behind Cloudflare/tracker auth; let Chrome save them cleanly.
      if (ext === 'torrent') {
        suggest();
        return;
      }
      const captureSet = new Set((settings.captureExtensions || []).map((e) => e.toLowerCase()));
      const minBytes = Math.max(0, Number(settings.minAutoCaptureKb || 0)) * 1024;
      const matchesSize = downloadItem.totalBytes > 0 && minBytes > 0 && downloadItem.totalBytes >= minBytes;

      if (!captureSet.has(ext) && !matchesSize) {
        suggest();
        return;
      }

      // Check whether desktop app is reachable before cancelling Chrome's download!
      const ping = await sendToNativeHost({ action: 'ping' });
      if (!ping.ok) {
        suggest();
        return;
      }

      let fallbackPageUrl = downloadItem.referrer || '';
      if (!fallbackPageUrl) {
        try {
          const [activeTab] = await chrome.tabs.query({ active: true, lastFocusedWindow: true });
          if (activeTab?.url && activeTab.url.startsWith('http')) {
            fallbackPageUrl = activeTab.url;
          }
        } catch {
          // Ignore tab lookup failure
        }
      }

      const sent = await sendDownloadToDesktop({
        url,
        originalUrl,
        filename: downloadItem.filename || '',
        referer: downloadItem.referrer || fallbackPageUrl || '',
        pageUrl: fallbackPageUrl || '',
        mimeType: downloadItem.mime || '',
        fileSize: downloadItem.totalBytes || -1,
        checkReachable: true
      });
      if (sent.ok && sent.accepted !== false && !sent.fallbackToBrowser) {
        try {
          await chrome.downloads.cancel(downloadItem.id);
          await chrome.downloads.erase({ id: downloadItem.id });
        } catch {
          // Download may already be cancelled
        }
        return;
      }
      suggest();
    } catch {
      suggest();
    }
  })();
  return true;
});

// ------------------------------------------------------------------ Media Stream Sniffing
chrome.webRequest.onHeadersReceived.addListener(
  (details) => {
    if (details.tabId < 0 || !details.url.startsWith('http')) return;
    if (details.statusCode < 200 || details.statusCode >= 400) return;

    const headers = details.responseHeaders || [];
    let contentType = '';
    let contentLength = -1;
    for (const h of headers) {
      const name = h.name.toLowerCase();
      if (name === 'content-type' && h.value) contentType = h.value;
      if (name === 'content-length' && h.value) {
        const parsed = parseInt(h.value, 10);
        if (!Number.isNaN(parsed)) contentLength = parsed;
      }
    }

    const mime = contentType.split(';')[0].trim().toLowerCase();
    const isMediaMime = MEDIA_MIME_PREFIXES.some((p) => mime.startsWith(p)) || MANIFEST_MIMES.has(mime);
    const isMediaExt = MEDIA_EXT_RE.test(details.url);
    if (!isMediaMime && !isMediaExt) return;

    // Ignore tiny initialization/UI sound-effect clips (< 64 KB) unless manifest
    const mediaType = detectMediaType(details.url, mime);
    if (mediaType === 'direct' && details.url.match(/\.(ts|m4s)(\?|$)/i)) {
      return;
    }
    if (mediaType === 'direct' && contentLength > 0 && contentLength < 65536) {
      return;
    }

    let label = 'Media';
    try {
      const pathname = new URL(details.url).pathname;
      const base = pathname.split('/').filter(Boolean).pop() || 'stream';
      label = decodeURIComponent(base).slice(0, 48);
    } catch {
      label = 'stream';
    }

    recordTabMedia(details.tabId, {
      url: details.url,
      label,
      mimeType: mime,
      mediaType,
      fileSize: contentLength,
      referer: details.initiator || details.documentUrl || '',
      detectedAt: Date.now()
    });
  },
  { urls: ['http://*/*', 'https://*/*'] },
  ['responseHeaders']
);

chrome.tabs.onUpdated.addListener(async (tabId, changeInfo) => {
  if (changeInfo.status === 'loading' && changeInfo.url) {
    await clearTabMedia(tabId);
  }
});

chrome.tabs.onRemoved.addListener(async (tabId) => {
  await clearTabMedia(tabId);
});

// ------------------------------------------------------------------ Extension Messaging
chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
  (async () => {
    try {
      const type = message?.type;
      if (type === 'PING_APP') {
        const res = await sendToNativeHost({ action: 'ping' });
        sendResponse(res);
        return;
      }

      if (type === 'LAUNCH_APP') {
        const res = await sendToNativeHost({ action: 'launch_app' });
        sendResponse(res);
        return;
      }

      if (type === 'GET_TAB_MEDIA') {
        const tabId = message.tabId ?? sender.tab?.id ?? -1;
        const pageUrl = message.pageUrl || sender.tab?.url || '';
        const media = await getTabMedia(tabId);
        const probed = await getTabProbedFormats(tabId, pageUrl);
        const settings = await getSettings();
        sendResponse({ ok: true, media, probed, settings });
        return;
      }

      if (type === 'PROBE_PAGE_VIDEO') {
        const tab = sender.tab || (await chrome.tabs.query({ active: true, currentWindow: true }))[0];
        const tabId = message.tabId ?? tab?.id ?? -1;
        const pageUrl = message.pageUrl || tab?.url || '';
        const probed = await probeTabVideoFormats(tabId, pageUrl);
        sendResponse(probed);
        return;
      }

      if (type === 'DOWNLOAD_ITEM') {
        const tab = sender.tab || (await chrome.tabs.query({ active: true, currentWindow: true }))[0];
        const res = await sendDownloadToDesktop({
          url: message.url,
          filename: message.filename || '',
          referer: message.referer || tab?.url || '',
          pageUrl: message.pageUrl || tab?.url || '',
          mimeType: message.mimeType || '',
          mediaType: message.mediaType || '',
          fileSize: message.fileSize ?? -1,
          formatId: message.formatId || '',
          useYtdlp: Boolean(message.useYtdlp),
          showDialog: message.showDialog
        });
        sendResponse(res);
        return;
      }

      if (type === 'BATCH_DOWNLOAD') {
        const tab = sender.tab || (await chrome.tabs.query({ active: true, currentWindow: true }))[0];
        const res = await sendToNativeHost({
          action: 'add_batch',
          urls: Array.isArray(message.urls) ? message.urls : [],
          referer: message.referer || tab?.url || ''
        });
        sendResponse(res);
        return;
      }

      if (type === 'GET_SETTINGS') {
        const settings = await getSettings();
        sendResponse({ ok: true, settings });
        return;
      }

      if (type === 'UPDATE_SETTINGS') {
        const cur = await getSettings();
        const updated = { ...cur, ...(message.settings || {}) };
        await chrome.storage.local.set({ nexusdmSettings: updated });
        sendResponse({ ok: true, settings: updated });
        return;
      }

      if (type === 'EXCLUDE_DOMAIN') {
        const domain = String(message.domain || '').trim().toLowerCase();
        if (domain) {
          const cur = await getSettings();
          const set = new Set(cur.excludedDomains || []);
          if (message.remove) {
            set.delete(domain);
          } else {
            set.add(domain);
          }
          cur.excludedDomains = Array.from(set);
          await chrome.storage.local.set({ nexusdmSettings: cur });
          sendResponse({ ok: true, settings: cur });
          return;
        }
        sendResponse({ ok: false, error: 'Missing domain' });
        return;
      }

      sendResponse({ ok: false, error: 'Unknown message type' });
    } catch (err) {
      sendResponse({ ok: false, error: err?.message || String(err) });
    }
  })();
  return true;
});
