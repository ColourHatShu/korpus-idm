"""Video Grabber media engine: HLS (.m3u8), DASH (.mpd), FFmpeg muxing, and yt-dlp support."""

from __future__ import annotations

import asyncio
from collections import deque
import concurrent.futures
import copy
from dataclasses import dataclass, field, replace
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import threading
import time
from typing import Any
from urllib.parse import urljoin, urlparse
import xml.etree.ElementTree as ET

import aiohttp
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from .engine import DynamicDownloadTask, ProgressCallback, _build_headers, _proxy_kwargs
from .models import AppSettings, DownloadItem, DownloadStatus, MediaType, SegmentState
from .speed_limiter import AsyncTokenBucket
from .utils import clean_subprocess_env, get_app_logger, resolve_target_path, sanitize_filename

_ATTR_RE = re.compile(r'([A-Z0-9-]+)=("([^"]*)"|([^,]*))')
_YTDLP_INFO_LOCK = threading.Lock()
_YTDLP_INFO_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_YTDLP_INFO_TTL = 240.0
_SESSION_COOKIES_LOCK = threading.Lock()
_SESSION_COOKIES_CACHE: dict[str, tuple[float, str]] = {}
_SESSION_COOKIES_TTL = 900.0


def store_session_cookies(url: str, cookie_data: str) -> None:
    """Keep transient Netscape cookies from the browser extension in memory only (never DB-persisted)."""
    if not url or not cookie_data or "# Netscape" not in cookie_data:
        return
    with _SESSION_COOKIES_LOCK:
        if len(_SESSION_COOKIES_CACHE) >= 32:
            oldest = min(_SESSION_COOKIES_CACHE.items(), key=lambda kv: kv[1][0])[0]
            _SESSION_COOKIES_CACHE.pop(oldest, None)
        _SESSION_COOKIES_CACHE[url] = (time.monotonic(), cookie_data)


def get_session_cookies(url: str) -> str:
    if not url:
        return ""
    with _SESSION_COOKIES_LOCK:
        entry = _SESSION_COOKIES_CACHE.get(url)
        if not entry:
            return ""
        ts, data = entry
        if (time.monotonic() - ts) > _SESSION_COOKIES_TTL:
            _SESSION_COOKIES_CACHE.pop(url, None)
            return ""
        return data


def _store_cached_ytdlp_info(url: str, info: dict[str, Any]) -> None:
    if not url or not isinstance(info, dict):
        return
    with _YTDLP_INFO_LOCK:
        if len(_YTDLP_INFO_CACHE) >= 16:
            oldest = min(_YTDLP_INFO_CACHE.items(), key=lambda kv: kv[1][0])[0]
            _YTDLP_INFO_CACHE.pop(oldest, None)
        _YTDLP_INFO_CACHE[url] = (time.monotonic(), copy.deepcopy(info))


def _get_cached_ytdlp_info(url: str) -> dict[str, Any] | None:
    if not url:
        return None
    with _YTDLP_INFO_LOCK:
        entry = _YTDLP_INFO_CACHE.get(url)
        if not entry:
            return None
        ts, info = entry
        if (time.monotonic() - ts) > _YTDLP_INFO_TTL:
            _YTDLP_INFO_CACHE.pop(url, None)
            return None
        return copy.deepcopy(info)


_YOUTUBE_HOSTS = ("youtube.com", "youtu.be", "youtube-nocookie.com")


def _is_youtube_url(url: str) -> bool:
    try:
        host = (urlparse(url).hostname or "").lower()
    except Exception:
        return False
    return any(host == d or host.endswith(f".{d}") for d in _YOUTUBE_HOSTS)


class _YtdlpCaptureLogger:
    """Bridges yt-dlp log callbacks into Korpus IDM's rotating log without noisy progress lines."""

    def __init__(self, context: str = "") -> None:
        self._log = get_app_logger()
        self._ctx = f"[{context}] " if context else ""
        self.warnings: list[str] = []
        self.errors: list[str] = []

    def debug(self, msg: str) -> None:
        text = str(msg or "").strip()
        if not text or text.startswith("[download]"):
            return
        lower = text.lower()
        if any(tok in lower for tok in ("player", "client", "jsc", "ejs", "challenge", "cookie", "format", "sabr", "error")):
            self._log.debug("yt-dlp %s%s", self._ctx, text)

    def info(self, msg: str) -> None:
        text = str(msg or "").strip()
        if text:
            self._log.info("yt-dlp %s%s", self._ctx, text)

    def warning(self, msg: str) -> None:
        text = str(msg or "").strip()
        if not text:
            return
        if len(self.warnings) < 20:
            self.warnings.append(text)
        self._log.warning("yt-dlp %s%s", self._ctx, text)

    def error(self, msg: str) -> None:
        text = str(msg or "").strip()
        if not text:
            return
        if len(self.errors) < 20:
            self.errors.append(text)
        self._log.error("yt-dlp %s%s", self._ctx, text)


def _strip_cookie_header(headers: dict[str, str] | None) -> dict[str, str] | None:
    if not headers:
        return None
    cleaned = {k: v for k, v in headers.items() if k.lower() != "cookie"}
    return cleaned or None


def _is_retryable_ytdlp_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    return any(
        needle in msg
        for needle in (
            "requested format is not available",
            "only images are available",
            "no video formats found",
            "page needs to be reloaded",
            "n challenge",
            "sabr",
            "sign in to confirm",
            "player response",
            "unavailable",
        )
    )


def _build_ytdlp_attempt_configs(
    url: str,
    base_opts: dict[str, Any],
    cookie_txt: str,
    http_headers: dict[str, str] | None,
    js_runtimes: dict[str, dict[str, str]],
    requested_fmt: str = "",
) -> list[tuple[str, dict[str, Any]]]:
    """
    Orders yt-dlp extraction attempts cleanly across JS-runtime & YouTube cookie states.

    Why: yt-dlp skips JS-less YouTube clients (e.g. 'visionos') whenever authenticated cookies
    are provided, forcing JS-challenged clients ('tv_samsung', 'web_embedded', 'web') that fail
    with 'Requested format is not available' when Node/Deno is absent on the machine.
    """
    is_yt = _is_youtube_url(url)
    has_js = bool(js_runtimes)
    no_cookie_headers = _strip_cookie_header(http_headers)
    has_cookies = bool(cookie_txt) or (bool(http_headers) and len(http_headers or {}) != len(no_cookie_headers or {}))
    best_fmt = "bestvideo*+bestaudio/best"

    def _make_opts(use_cookies: bool, fmt_override: str | None = None, extra: dict[str, Any] | None = None) -> dict[str, Any]:
        opts = dict(base_opts)
        hdrs = dict(http_headers) if use_cookies and http_headers else (dict(no_cookie_headers) if no_cookie_headers else None)
        if hdrs:
            opts["http_headers"] = hdrs
        else:
            opts.pop("http_headers", None)
        if use_cookies and cookie_txt:
            opts["cookiefile"] = io.StringIO(cookie_txt)
        else:
            opts.pop("cookiefile", None)
        if fmt_override is not None:
            opts["format"] = fmt_override
        if extra:
            opts.update(extra)
        return opts

    attempts: list[tuple[str, dict[str, Any]]] = []
    if is_yt and not has_js:
        attempts.append(("yt_jsless_nocookie", _make_opts(use_cookies=False)))
        if requested_fmt and requested_fmt != best_fmt:
            attempts.append(("yt_jsless_best_nocookie", _make_opts(use_cookies=False, fmt_override=best_fmt)))
        attempts.append(
            (
                "yt_jsless_client_rescue",
                _make_opts(
                    use_cookies=False,
                    fmt_override=best_fmt if requested_fmt else None,
                    extra={"extractor_args": {"youtube": {"player_client": ["visionos", "android_vr", "android"]}}},
                ),
            )
        )
        if has_cookies:
            attempts.append(("yt_authed_retry", _make_opts(use_cookies=True)))
    elif is_yt:
        attempts.append(("yt_primary", _make_opts(use_cookies=bool(cookie_txt))))
        if has_cookies:
            attempts.append(("yt_nocookie_fallback", _make_opts(use_cookies=False)))
        if requested_fmt and requested_fmt != best_fmt:
            attempts.append(("yt_best_fallback", _make_opts(use_cookies=False, fmt_override=best_fmt)))
        attempts.append(
            (
                "yt_client_rescue",
                _make_opts(
                    use_cookies=False,
                    fmt_override=best_fmt if requested_fmt else None,
                    extra={"extractor_args": {"youtube": {"player_client": ["visionos", "android", "tv"]}}},
                ),
            )
        )
    else:
        attempts.append(("default", _make_opts(use_cookies=bool(cookie_txt))))
        if has_cookies:
            attempts.append(("default_nocookie_fallback", _make_opts(use_cookies=False)))
        if requested_fmt and requested_fmt != best_fmt:
            attempts.append(("default_best_fallback", _make_opts(use_cookies=bool(cookie_txt), fmt_override=best_fmt)))

    return attempts


def _extract_info_with_attempts(
    yt_dlp_mod: Any,
    url: str,
    attempts: list[tuple[str, dict[str, Any]]],
    *,
    allow_cache: bool,
    ydl_logger: _YtdlpCaptureLogger,
    ydl_cls: Any = None,
) -> tuple[Any, dict[str, Any], dict[str, Any], bool]:
    """Runs yt-dlp extraction across ordered fallback configs, returning (ydl, info, opts, from_cache)."""
    log = get_app_logger()
    last_exc: Exception | None = None
    cls = ydl_cls or yt_dlp_mod.YoutubeDL

    for idx, (label, opts) in enumerate(attempts):
        ydl = cls(opts)
        try:
            info = None
            from_cache = False
            if allow_cache and idx == 0:
                cached = _get_cached_ytdlp_info(url)
                if cached and isinstance(cached.get("formats"), list):
                    try:
                        cached.pop("requested_formats", None)
                        cached.pop("requested_downloads", None)
                        selected = ydl.process_video_result(cached, download=False)
                        if isinstance(selected, dict) and (selected.get("requested_formats") or selected.get("url")):
                            info = selected
                            from_cache = True
                    except Exception:
                        info = None
            if info is None:
                info = ydl.extract_info(url, download=False)
                if isinstance(info, dict) and isinstance(info.get("formats"), list):
                    _store_cached_ytdlp_info(url, info)
            if idx > 0:
                log.info("yt-dlp extraction recovered on fallback attempt=%s url=%s", label, url)
            return ydl, info, opts, from_cache
        except Exception as exc:
            last_exc = exc
            try:
                ydl.close()
            except Exception:
                pass
            log.warning(
                "yt-dlp attempt=%s failed url=%s has_cookie=%s err=%s warnings=%s",
                label,
                url,
                "cookiefile" in opts,
                exc,
                ydl_logger.warnings[-3:],
            )
            if not _is_retryable_ytdlp_error(exc) and idx + 1 < len(attempts):
                # Non-format/auth network or unsupported URL error: avoid needless extra retries
                msg_low = str(exc).lower()
                if "private" not in msg_low and "cookie" not in msg_low and "age" not in msg_low and "members" not in msg_low:
                    raise
    assert last_exc is not None
    raise last_exc


_RANGE_TOTAL_RE = re.compile(r"/(\d+)$")
_PARALLEL_CHUNK_SIZE = 8 * 1024 * 1024  # < 10 MiB to keep YouTube CDN bursts at full line rate
_PARALLEL_MIN_BYTES = 12 * 1024 * 1024


def _make_korpus_ydl_class(
    yt_dlp_mod: Any,
    *,
    max_workers: int,
    stop_reason_fn: Any,
    speed_limit_fn: Any,
):
    """Builds a YoutubeDL subclass that accelerates large HTTP/HTTPS streams with parallel 8 MiB range workers."""
    from yt_dlp.downloader import get_suitable_downloader
    from yt_dlp.downloader.http import HttpFD
    from yt_dlp.networking import Request

    class _ParallelHttpChunkDownloader(HttpFD):
        def real_download(self, filename, info_dict):
            if self.params.get("test") or Path(filename).exists():
                return super().real_download(filename, info_dict)
            if str(info_dict.get("protocol") or "").lower() not in ("http", "https"):
                return super().real_download(filename, info_dict)
            if info_dict.get("fragments"):
                return super().real_download(filename, info_dict)

            url = str(info_dict.get("url") or "")
            if not url.startswith(("http://", "https://")):
                return super().real_download(filename, info_dict)

            headers = dict(info_dict.get("http_headers") or {})
            req_data = info_dict.get("request_data")

            # Probe byte-range support and exact total size with a 1-byte Range request
            total_size = 0
            try:
                probe_hdrs = {**headers, "Range": "bytes=0-0"}
                with self.ydl.urlopen(Request(url, req_data, probe_hdrs)) as resp:
                    if getattr(resp, "status", 0) != 206:
                        return super().real_download(filename, info_dict)
                    cr = str(resp.headers.get("Content-Range") or "")
                    m = _RANGE_TOTAL_RE.search(cr)
                    if m:
                        total_size = int(m.group(1))
            except Exception as exc:
                get_app_logger().debug("parallel_http probe fallback url=%s err=%s", url[:80], exc)
                return super().real_download(filename, info_dict)

            if total_size < _PARALLEL_MIN_BYTES:
                return super().real_download(filename, info_dict)

            part_path = Path(self.temp_name(filename))
            part_path.parent.mkdir(parents=True, exist_ok=True)
            meta_path = Path(f"{part_path}.korpus.json")
            chunk_sz = _PARALLEL_CHUNK_SIZE
            num_chunks = (total_size + chunk_sz - 1) // chunk_sz
            workers = max(2, min(max_workers, num_chunks))

            completed: set[int] = set()
            resumed = False
            if meta_path.exists() and part_path.exists():
                try:
                    meta = json.loads(meta_path.read_text(encoding="utf-8"))
                    if (
                        int(meta.get("total", -1)) == total_size
                        and int(meta.get("chunk_size", -1)) == chunk_sz
                        and part_path.stat().st_size == total_size
                    ):
                        completed = {int(c) for c in meta.get("completed", []) if 0 <= int(c) < num_chunks}
                        resumed = True
                except Exception:
                    completed = set()

            if not resumed:
                with open(part_path, "wb") as f:
                    f.truncate(total_size)
                try:
                    meta_path.write_text(
                        json.dumps({"total": total_size, "chunk_size": chunk_sz, "completed": []}),
                        encoding="utf-8",
                    )
                except OSError:
                    pass

            # Partition contiguous chunk bands across workers for IDM-style parallel progress & work-stealing
            queues: list[deque[int]] = [deque() for _ in range(workers)]
            chunk_owner: list[int] = [0] * num_chunks
            slice_totals: list[int] = [0] * workers
            slice_bounds: list[tuple[int, int]] = []
            slice_done: list[int] = [0] * workers
            worker_active: list[int] = [0] * workers
            worker_windows: list[deque[tuple[float, int]]] = [deque() for _ in range(workers)]
            global_window: deque[tuple[float, int]] = deque()
            smoothed_speed = [0.0]

            base_count, extra = divmod(num_chunks, workers)
            cur = 0
            for w in range(workers):
                cnt = base_count + (1 if w < extra else 0)
                sb = cur * chunk_sz
                eb = min(total_size - 1, (cur + cnt) * chunk_sz - 1) if cnt > 0 else max(0, sb - 1)
                slice_bounds.append((sb, eb))
                slice_totals[w] = max(0, eb - sb + 1)
                for c in range(cur, cur + cnt):
                    chunk_owner[c] = w
                    c_len = min(chunk_sz, total_size - c * chunk_sz)
                    if c in completed:
                        slice_done[w] += c_len
                    else:
                        queues[w].append(c)
                cur += cnt

            completed_total = [sum(slice_done)]
            state_lock = threading.Lock()
            file_lock = threading.Lock()
            fh = open(part_path, "r+b")
            last_emit = [0.0]
            last_meta_flush = [time.monotonic()]
            first_error: list[Exception] = []
            t_start = time.monotonic()

            def _save_meta_locked() -> None:
                try:
                    tmp_meta = meta_path.with_suffix(".tmp")
                    tmp_meta.write_text(
                        json.dumps({"total": total_size, "chunk_size": chunk_sz, "completed": sorted(completed)}),
                        encoding="utf-8",
                    )
                    os.replace(tmp_meta, meta_path)
                except OSError:
                    pass

            def _emit_locked(force: bool = False) -> None:
                now = time.monotonic()
                if not force and (now - last_emit[0]) < 0.12:
                    return
                last_emit[0] = now
                cutoff = now - 1.25
                while global_window and global_window[0][0] < cutoff:
                    global_window.popleft()
                if global_window:
                    span = max(0.35, now - global_window[0][0])
                    inst = sum(b for _, b in global_window) / span
                    smoothed_speed[0] = inst if smoothed_speed[0] <= 0 else (0.35 * inst + 0.65 * smoothed_speed[0])
                spd = smoothed_speed[0]

                dl_bytes = min(total_size, completed_total[0] + sum(worker_active))
                eta = (total_size - dl_bytes) / spd if spd > 100 else -1.0

                segs: list[SegmentState] = []
                for w in range(workers):
                    sb, eb = slice_bounds[w]
                    w_tot = slice_totals[w]
                    w_dl = min(w_tot, slice_done[w] + worker_active[w])
                    w_win = worker_windows[w]
                    while w_win and w_win[0][0] < cutoff:
                        w_win.popleft()
                    w_spd = (sum(b for _, b in w_win) / max(0.35, now - w_win[0][0])) if w_win else 0.0
                    is_done_w = slice_done[w] >= w_tot
                    st = "completed" if is_done_w else ("downloading" if (w_spd > 0 or queues[w] or worker_active[w] > 0) else "pending")
                    segs.append(
                        SegmentState(
                            index=w,
                            start_byte=sb,
                            end_byte=eb,
                            downloaded_bytes=w_dl,
                            status=st,
                            speed_bps=w_spd if st == "downloading" else 0.0,
                        )
                    )

                self._hook_progress(
                    {
                        "status": "downloading",
                        "filename": filename,
                        "downloaded_bytes": dl_bytes,
                        "total_bytes": total_size,
                        "speed": spd,
                        "eta": eta,
                        "korpus_segments": segs,
                    },
                    info_dict,
                )

            def _next_chunk(w: int) -> int | None:
                with state_lock:
                    if queues[w]:
                        return queues[w].popleft()
                    # Work steal 1 chunk from the tail of the busiest queue
                    busiest = max(range(workers), key=lambda k: len(queues[k]))
                    if len(queues[busiest]) > 0:
                        return queues[busiest].pop()
                return None

            def _worker(w: int) -> None:
                while True:
                    if stop_reason_fn() or first_error:
                        return
                    chunk_idx = _next_chunk(w)
                    if chunk_idx is None:
                        return
                    c_start = chunk_idx * chunk_sz
                    c_end = min(total_size - 1, c_start + chunk_sz - 1)
                    expected_len = c_end - c_start + 1
                    chunk_buf = bytearray()
                    ok = False

                    for attempt in range(3):
                        if stop_reason_fn() or first_error:
                            return
                        chunk_buf.clear()
                        with state_lock:
                            worker_active[w] = 0
                        req_hdrs = {**headers, "Range": f"bytes={c_start}-{c_end}"}
                        try:
                            with self.ydl.urlopen(Request(url, req_data, req_hdrs)) as resp:
                                if getattr(resp, "status", 0) not in (200, 206):
                                    raise RuntimeError(f"HTTP {getattr(resp, 'status', 0)}")
                                while len(chunk_buf) < expected_len:
                                    if stop_reason_fn() or first_error:
                                        return
                                    lim_bps = float(speed_limit_fn() or 0.0)
                                    to_read = min(131072, expected_len - len(chunk_buf))
                                    buf = resp.read(to_read)
                                    if not buf:
                                        break
                                    chunk_buf.extend(buf)
                                    n = len(buf)
                                    now = time.monotonic()
                                    with state_lock:
                                        worker_active[w] += n
                                        worker_windows[w].append((now, n))
                                        global_window.append((now, n))
                                        _emit_locked(force=False)
                                    if lim_bps > 0:
                                        per_w_lim = max(8192.0, lim_bps / workers)
                                        time.sleep(min(0.25, n / per_w_lim))
                            if len(chunk_buf) == expected_len:
                                ok = True
                                break
                        except _YtdlpStopSignal:
                            return
                        except Exception as exc:
                            if attempt == 2:
                                first_error.append(exc)
                                return
                            time.sleep(0.25 * (attempt + 1))

                    if not ok:
                        return

                    with file_lock:
                        fh.seek(c_start)
                        fh.write(chunk_buf)
                    owner = chunk_owner[chunk_idx]
                    with state_lock:
                        worker_active[w] = 0
                        completed.add(chunk_idx)
                        slice_done[owner] += expected_len
                        completed_total[0] += expected_len
                        if time.monotonic() - last_meta_flush[0] >= 0.75:
                            _save_meta_locked()
                            last_meta_flush[0] = time.monotonic()
                        _emit_locked(force=False)

            try:
                get_app_logger().info(
                    "parallel_http start file=%s size_mb=%.2f workers=%d resumed_chunks=%d/%d",
                    Path(filename).name,
                    total_size / 1048576.0,
                    workers,
                    len(completed),
                    num_chunks,
                )
                with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
                    futures = [pool.submit(_worker, w) for w in range(workers)]
                    for fut in concurrent.futures.as_completed(futures):
                        fut.result()
            finally:
                with file_lock:
                    try:
                        fh.flush()
                    except OSError:
                        pass
                    try:
                        fh.close()
                    except OSError:
                        pass
                with state_lock:
                    _save_meta_locked()

            reason = stop_reason_fn()
            if reason == "cancelled":
                meta_path.unlink(missing_ok=True)
                part_path.unlink(missing_ok=True)
                raise _YtdlpStopSignal("cancelled")
            if reason == "paused":
                raise _YtdlpStopSignal("paused")
            if first_error:
                raise first_error[0]

            if len(completed) < num_chunks:
                raise RuntimeError(f"Incomplete parallel download ({len(completed)}/{num_chunks} chunks)")

            meta_path.unlink(missing_ok=True)
            self.try_rename(str(part_path), filename)
            dt = max(0.01, time.monotonic() - t_start)
            get_app_logger().info(
                "parallel_http complete file=%s avg_speed=%.2f MB/s elapsed=%.2fs",
                Path(filename).name,
                (total_size / 1048576.0) / dt,
                dt,
            )
            self._hook_progress(
                {
                    "status": "finished",
                    "filename": filename,
                    "total_bytes": total_size,
                    "downloaded_bytes": total_size,
                },
                info_dict,
            )
            return True

    class _KorpusYoutubeDL(yt_dlp_mod.YoutubeDL):
        def dl(self, name, info, subtitle=False, test=False):
            if (
                not test
                and not subtitle
                and name != "-"
                and str(info.get("protocol") or "").lower() in ("http", "https")
                and not info.get("fragments")
                and not info.get("requested_formats")
                and get_suitable_downloader(info, self.params) is HttpFD
            ):
                fd = _ParallelHttpChunkDownloader(self, self.params)
                for ph in self._progress_hooks:
                    fd.add_progress_hook(ph)
                new_info = self._copy_infodict(info)
                if new_info.get("http_headers") is None:
                    new_info["http_headers"] = self._calc_headers(new_info)
                return fd.download(name, new_info, subtitle)
            return super().dl(name, info, subtitle=subtitle, test=test)

    return _KorpusYoutubeDL


def sanitize_environment_path() -> list[str]:
    """
    Filters PATH entries that cannot be traversed (such as untrusted NTFS mount points /
    Scoop junctions throwing WinError 448 under Chrome RedirectionGuard) and updates os.environ['PATH'].
    """
    raw_path = os.environ.get("PATH", "")
    clean: list[str] = []
    seen: set[str] = set()
    for entry in raw_path.split(os.pathsep):
        if not entry:
            continue
        try:
            resolved = os.path.realpath(entry, strict=True)
            if not os.path.isdir(resolved):
                continue
        except OSError:
            continue
        key = os.path.normcase(entry)
        if key not in seen:
            seen.add(key)
            clean.append(entry)
    os.environ["PATH"] = os.pathsep.join(clean)
    return clean


def _find_safe_exe(exe_names: tuple[str, ...], extra_candidates: tuple[Path, ...] = ()) -> str | None:
    """Safely locates an executable without crashing on WinError 448 untrusted junctions."""
    for cand in extra_candidates:
        try:
            resolved = os.path.realpath(str(cand), strict=True)
            if os.path.isfile(resolved):
                return resolved
        except OSError:
            continue

    for directory in sanitize_environment_path():
        for name in exe_names:
            candidate = os.path.join(directory, name)
            try:
                resolved = os.path.realpath(candidate, strict=True)
                if os.path.isfile(resolved):
                    return resolved
            except OSError:
                continue
    return None


_JS_RUNTIME_CACHE: dict[str, dict[str, dict[str, str]]] = {}


def _exe_version_tuple(exe_path: str, args: tuple[str, ...] = ("--version",)) -> tuple[int, ...]:
    """Runs `<exe> --version` quietly (no console window) and parses numeric version tuple."""
    creationflags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    try:
        proc = subprocess.run(
            [exe_path, *args],
            capture_output=True,
            text=True,
            timeout=3,
            env=clean_subprocess_env(),
            creationflags=creationflags,
        )
        out = (proc.stdout or "") + " " + (proc.stderr or "")
        m = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", out)
        if m:
            return tuple(int(x) for x in m.groups() if x is not None)
    except Exception:
        pass
    return ()


def find_safe_js_runtimes() -> dict[str, dict[str, str]]:
    """
    Detects supported yt-dlp JS runtimes (bundled QuickJS-ng, Node >= 22, Deno >= 2.3)
    without triggering PATH junction errors or accepting unsupported legacy Node versions.
    """
    import sys

    cached = _JS_RUNTIME_CACHE.get("runtimes")
    if cached is not None:
        return copy.deepcopy(cached)

    runtimes: dict[str, dict[str, str]] = {}

    qjs_candidates: list[Path] = []
    if getattr(sys, "frozen", False):
        exe_dir = Path(sys.executable).resolve().parent
        qjs_candidates.extend([exe_dir / "qjs.exe", exe_dir / "_internal" / "qjs.exe"])
    qjs_candidates.append(Path(__file__).resolve().parent.parent / "installer" / "qjs.exe")
    qjs_exe = _find_safe_exe(("qjs.exe", "qjs"), tuple(qjs_candidates))
    if qjs_exe:
        runtimes["quickjs"] = {"path": qjs_exe}

    node_exe = _find_safe_exe(
        ("node.exe", "node"),
        (
            Path(r"C:\Program Files\nodejs\node.exe"),
            Path(r"C:\Program Files (x86)\nodejs\node.exe"),
        ),
    )
    if node_exe and _exe_version_tuple(node_exe) >= (22, 0, 0):
        runtimes["node"] = {"path": node_exe}

    deno_exe = _find_safe_exe(
        ("deno.exe", "deno"),
        (Path.home() / ".deno" / "bin" / "deno.exe",),
    )
    if deno_exe and _exe_version_tuple(deno_exe) >= (2, 3, 0):
        runtimes["deno"] = {"path": deno_exe}

    _JS_RUNTIME_CACHE["runtimes"] = copy.deepcopy(runtimes)
    return runtimes


def find_ffmpeg() -> str | None:
    """Finds ffmpeg executable in bundled app dir, PATH, or common Windows install locations."""
    import sys

    if getattr(sys, "frozen", False):
        exe_dir = Path(sys.executable).resolve().parent
        for rel in (exe_dir / "ffmpeg.exe", exe_dir / "ffmpeg" / "ffmpeg.exe", exe_dir / "_internal" / "ffmpeg.exe"):
            try:
                if rel.is_file():
                    return str(rel)
            except OSError:
                pass

    safe_found = _find_safe_exe(("ffmpeg.exe", "ffmpeg"))
    if safe_found:
        return safe_found

    candidates = [
        Path.home() / "AppData/Local/Microsoft/WinGet/Packages",
        Path("C:/ffmpeg/bin/ffmpeg.exe"),
        Path("C:/Program Files/ffmpeg/bin/ffmpeg.exe"),
    ]
    for c in candidates:
        try:
            if c.is_file():
                return str(c)
            if c.is_dir():
                for match in c.rglob("ffmpeg.exe"):
                    return str(match)
        except OSError:
            continue
    return None


def _parse_attrs(line: str) -> dict[str, str]:
    attrs: dict[str, str] = {}
    for m in _ATTR_RE.finditer(line):
        key = m.group(1)
        val = m.group(3) if m.group(3) is not None else (m.group(4) or "")
        attrs[key] = val
    return attrs


@dataclass
class HLSVariant:
    url: str
    bandwidth: int = 0
    resolution: str = ""
    codecs: str = ""
    label: str = ""


@dataclass
class HLSSegmentInfo:
    index: int
    url: str
    duration: float = 0.0
    key_method: str = ""
    key_uri: str = ""
    key_iv: bytes | None = None
    init_url: str = ""


@dataclass
class HLSPlaylist:
    is_master: bool
    variants: list[HLSVariant] = field(default_factory=list)
    segments: list[HLSSegmentInfo] = field(default_factory=list)
    init_url: str = ""
    target_duration: float = 0.0


def parse_m3u8(content: str, base_url: str) -> HLSPlaylist:
    """Parses a master or media M3U8 playlist."""
    lines = [ln.strip() for ln in content.splitlines() if ln.strip()]
    if any(ln.startswith("#EXT-X-STREAM-INF") for ln in lines):
        variants: list[HLSVariant] = []
        i = 0
        while i < len(lines):
            ln = lines[i]
            if ln.startswith("#EXT-X-STREAM-INF:"):
                attrs = _parse_attrs(ln.split(":", 1)[1])
                bw = int(attrs.get("BANDWIDTH", "0") or 0)
                res = attrs.get("RESOLUTION", "")
                codecs = attrs.get("CODECS", "")
                next_uri = ""
                j = i + 1
                while j < len(lines) and lines[j].startswith("#"):
                    j += 1
                if j < len(lines):
                    next_uri = urljoin(base_url, lines[j])
                if next_uri:
                    label = f"{res} ({bw // 1000} kbps)" if res else f"{bw // 1000} kbps"
                    variants.append(
                        HLSVariant(url=next_uri, bandwidth=bw, resolution=res, codecs=codecs, label=label)
                    )
                i = j + 1
            else:
                i += 1
        variants.sort(key=lambda v: v.bandwidth, reverse=True)
        return HLSPlaylist(is_master=True, variants=variants)

    segments: list[HLSSegmentInfo] = []
    cur_key_method = ""
    cur_key_uri = ""
    cur_key_iv: bytes | None = None
    cur_init_url = ""
    cur_dur = 0.0
    media_seq = 0
    seg_idx = 0

    for ln in lines:
        if ln.startswith("#EXT-X-MEDIA-SEQUENCE:"):
            try:
                media_seq = int(ln.split(":", 1)[1].strip())
            except ValueError:
                media_seq = 0
        elif ln.startswith("#EXT-X-TARGETDURATION:"):
            try:
                pass
            except ValueError:
                pass
        elif ln.startswith("#EXT-X-MAP:"):
            attrs = _parse_attrs(ln.split(":", 1)[1])
            if "URI" in attrs:
                cur_init_url = urljoin(base_url, attrs["URI"])
        elif ln.startswith("#EXT-X-KEY:"):
            attrs = _parse_attrs(ln.split(":", 1)[1])
            cur_key_method = attrs.get("METHOD", "NONE").upper()
            cur_key_uri = urljoin(base_url, attrs["URI"]) if "URI" in attrs else ""
            iv_raw = attrs.get("IV", "")
            if iv_raw.startswith(("0x", "0X")):
                cur_key_iv = bytes.fromhex(iv_raw[2:].zfill(32))
            else:
                cur_key_iv = None
        elif ln.startswith("#EXTINF:"):
            dur_str = ln.split(":", 1)[1].split(",", 1)[0].strip()
            try:
                cur_dur = float(dur_str)
            except ValueError:
                cur_dur = 0.0
        elif not ln.startswith("#"):
            seq_num = media_seq + seg_idx
            iv = cur_key_iv if cur_key_iv is not None else seq_num.to_bytes(16, "big")
            segments.append(
                HLSSegmentInfo(
                    index=seg_idx,
                    url=urljoin(base_url, ln),
                    duration=cur_dur,
                    key_method=cur_key_method,
                    key_uri=cur_key_uri,
                    key_iv=iv,
                    init_url=cur_init_url,
                )
            )
            seg_idx += 1
            cur_dur = 0.0

    return HLSPlaylist(is_master=False, segments=segments, init_url=cur_init_url)


@dataclass
class DASHTrack:
    track_type: str  # video | audio
    rep_id: str
    bandwidth: int
    mime_type: str
    width: int = 0
    height: int = 0
    init_url: str = ""
    segment_urls: list[str] = field(default_factory=list)


def _strip_ns(tag: str) -> str:
    return tag.split("}", 1)[-1] if "}" in tag else tag


def _expand_dash_template(tmpl: str, rep_id: str, number: int = 0, time_val: int = 0, bandwidth: int = 0) -> str:
    out = tmpl.replace("$RepresentationID$", rep_id).replace("$Bandwidth$", str(bandwidth))
    out = re.sub(
        r"\$Number(?:%0(\d+)d)?\$",
        lambda m: f"{number:0{int(m.group(1))}d}" if m.group(1) else str(number),
        out,
    )
    out = re.sub(
        r"\$Time(?:%0(\d+)d)?\$",
        lambda m: f"{time_val:0{int(m.group(1))}d}" if m.group(1) else str(time_val),
        out,
    )
    return out


def parse_mpd(xml_text: str, base_url: str) -> list[DASHTrack]:
    """Parses a DASH MPD manifest into video and audio tracks with segment URLs."""
    root = ET.fromstring(xml_text)
    mpd_base = base_url
    for child in root:
        if _strip_ns(child.tag) == "BaseURL" and child.text:
            mpd_base = urljoin(base_url, child.text.strip())

    tracks: list[DASHTrack] = []
    for period in root:
        if _strip_ns(period.tag) != "Period":
            continue
        period_base = mpd_base
        for child in period:
            if _strip_ns(child.tag) == "BaseURL" and child.text:
                period_base = urljoin(mpd_base, child.text.strip())

        for aset in period:
            if _strip_ns(aset.tag) != "AdaptationSet":
                continue
            aset_mime = aset.attrib.get("mimeType", "")
            aset_content = aset.attrib.get("contentType", "")
            aset_base = period_base
            aset_tmpl = None
            for child in aset:
                tag = _strip_ns(child.tag)
                if tag == "BaseURL" and child.text:
                    aset_base = urljoin(period_base, child.text.strip())
                elif tag == "SegmentTemplate":
                    aset_tmpl = child

            for rep in aset:
                if _strip_ns(rep.tag) != "Representation":
                    continue
                rep_id = rep.attrib.get("id", "0")
                bw = int(rep.attrib.get("bandwidth", "0") or 0)
                mime = rep.attrib.get("mimeType", aset_mime)
                width = int(rep.attrib.get("width", "0") or 0)
                height = int(rep.attrib.get("height", "0") or 0)
                track_type = "audio" if ("audio" in mime or aset_content == "audio") else "video"

                rep_base = aset_base
                rep_tmpl = aset_tmpl
                seg_list_el = None
                for child in rep:
                    tag = _strip_ns(child.tag)
                    if tag == "BaseURL" and child.text:
                        rep_base = urljoin(aset_base, child.text.strip())
                    elif tag == "SegmentTemplate":
                        rep_tmpl = child
                    elif tag == "SegmentList":
                        seg_list_el = child

                init_url = ""
                seg_urls: list[str] = []

                if seg_list_el is not None:
                    for c in seg_list_el:
                        ctag = _strip_ns(c.tag)
                        if ctag == "Initialization" and c.attrib.get("sourceURL"):
                            init_url = urljoin(rep_base, c.attrib["sourceURL"])
                        elif ctag == "SegmentURL" and c.attrib.get("media"):
                            seg_urls.append(urljoin(rep_base, c.attrib["media"]))
                elif rep_tmpl is not None:
                    init_t = rep_tmpl.attrib.get("initialization", "")
                    media_t = rep_tmpl.attrib.get("media", "")
                    start_num = int(rep_tmpl.attrib.get("startNumber", "1") or 1)
                    if init_t:
                        init_url = urljoin(rep_base, _expand_dash_template(init_t, rep_id, bandwidth=bw))

                    timeline = None
                    for c in rep_tmpl:
                        if _strip_ns(c.tag) == "SegmentTimeline":
                            timeline = c
                            break

                    if timeline is not None and media_t:
                        cur_t = 0
                        num = start_num
                        for s_el in timeline:
                            if _strip_ns(s_el.tag) != "S":
                                continue
                            if "t" in s_el.attrib:
                                cur_t = int(s_el.attrib["t"])
                            d = int(s_el.attrib.get("d", "0") or 0)
                            r = int(s_el.attrib.get("r", "0") or 0)
                            for _ in range(r + 1):
                                seg_urls.append(
                                    urljoin(
                                        rep_base,
                                        _expand_dash_template(media_t, rep_id, number=num, time_val=cur_t, bandwidth=bw),
                                    )
                                )
                                cur_t += d
                                num += 1
                    elif media_t:
                        # Single-media or duration-based if MPD@mediaPresentationDuration exists
                        dur_str = root.attrib.get("mediaPresentationDuration", "")
                        seg_dur = float(rep_tmpl.attrib.get("duration", "0") or 0)
                        timescale = float(rep_tmpl.attrib.get("timescale", "1") or 1)
                        total_sec = _parse_iso_duration(dur_str)
                        if seg_dur > 0 and total_sec > 0:
                            count = max(1, int(round(total_sec / (seg_dur / timescale))))
                            for n in range(start_num, start_num + count):
                                seg_urls.append(
                                    urljoin(
                                        rep_base,
                                        _expand_dash_template(media_t, rep_id, number=n, bandwidth=bw),
                                    )
                                )
                elif rep_base != base_url or rep_base.endswith((".mp4", ".m4s", ".webm", ".m4a")):
                    seg_urls.append(rep_base)

                if seg_urls or init_url:
                    tracks.append(
                        DASHTrack(
                            track_type=track_type,
                            rep_id=rep_id,
                            bandwidth=bw,
                            mime_type=mime,
                            width=width,
                            height=height,
                            init_url=init_url,
                            segment_urls=seg_urls,
                        )
                    )
    tracks.sort(key=lambda t: (t.height, t.bandwidth), reverse=True)
    return tracks


def _parse_iso_duration(iso_str: str) -> float:
    m = re.match(r"PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+(?:\.\d+)?)S)?", iso_str or "")
    if not m:
        return 0.0
    h = float(m.group(1) or 0)
    mn = float(m.group(2) or 0)
    s = float(m.group(3) or 0)
    return h * 3600 + mn * 60 + s


def _decrypt_aes128_cbc(ciphertext: bytes, key: bytes, iv: bytes) -> bytes:
    cipher = Cipher(algorithms.AES(key), modes.CBC(iv))
    dec = cipher.decryptor()
    padded = dec.update(ciphertext) + dec.finalize()
    if padded:
        pad_len = padded[-1]
        if 1 <= pad_len <= 16 and padded.endswith(bytes([pad_len]) * pad_len):
            return padded[:-pad_len]
    return padded


def _run_ffmpeg_sync(args: list[str]) -> tuple[int, str]:
    ffmpeg_bin = find_ffmpeg()
    if not ffmpeg_bin:
        return 127, "FFmpeg executable not found."
    creationflags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    proc = subprocess.run(
        [ffmpeg_bin, "-hide_banner", "-loglevel", "error", *args],
        capture_output=True,
        text=True,
        creationflags=creationflags,
    )
    return proc.returncode, proc.stderr.strip()


class HLSDownloadTask:
    """Downloads an HLS (.m3u8) stream concurrently with optional AES-128 decryption and FFmpeg muxing."""

    def __init__(
        self,
        item: DownloadItem,
        settings: AppSettings,
        global_limiter: AsyncTokenBucket,
        on_progress: ProgressCallback | None = None,
    ) -> None:
        self.item = item
        self.settings = settings
        self.global_limiter = global_limiter
        self.item_limiter = AsyncTokenBucket(
            item.speed_limit_kbps * 1024 if (item.speed_limiter_enabled and item.speed_limit_kbps > 0) else 0.0
        )
        self.on_progress = on_progress
        self.pause_event = asyncio.Event()
        self.cancel_event = asyncio.Event()
        self._stop_event = asyncio.Event()
        self._recent_bytes: list[tuple[float, int]] = []
        self._fatal_error = ""

    def request_pause(self) -> None:
        self.pause_event.set()
        self._stop_event.set()

    def request_cancel(self) -> None:
        self.cancel_event.set()
        self._stop_event.set()

    def update_speed_limit(self, enabled: bool, kbps: int) -> None:
        self.item.speed_limiter_enabled = enabled
        self.item.speed_limit_kbps = max(0, int(kbps))
        self.item_limiter.set_rate((kbps * 1024.0) if (enabled and kbps > 0) else 0.0)

    def _temp_dir(self) -> Path:
        if not self.item.temp_dir:
            self.item.temp_dir = str(Path(self.settings.temp_dir) / self.item.id)
        d = Path(self.item.temp_dir)
        d.mkdir(parents=True, exist_ok=True)
        return d

    async def _emit(self) -> None:
        now = time.monotonic()
        cutoff = now - 2.0
        self._recent_bytes = [(t, b) for (t, b) in self._recent_bytes if t >= cutoff]
        recent = sum(b for _, b in self._recent_bytes)
        span = max(0.25, now - self._recent_bytes[0][0]) if self._recent_bytes else 1.0
        self.item.speed_bps = recent / span if self._recent_bytes else 0.0
        if self.on_progress:
            res = self.on_progress(self.item)
            if asyncio.iscoroutine(res):
                await res

    async def run(self) -> DownloadItem:
        self.item.status = DownloadStatus.CONNECTING.value
        self.item.error_message = ""
        await self._emit()

        headers = _build_headers(self.settings, self.item.headers)
        proxy_kw = _proxy_kwargs(self.settings)
        timeout = aiohttp.ClientTimeout(total=self.settings.timeout_seconds)
        temp_dir = self._temp_dir()

        async with aiohttp.ClientSession(
            timeout=timeout, trust_env=(self.settings.proxy_mode == "system")
        ) as session:
            try:
                async with session.get(self.item.url, headers=headers, **proxy_kw) as resp:
                    if resp.status >= 400:
                        raise RuntimeError(f"HLS manifest HTTP {resp.status}")
                    playlist_url = str(resp.url)
                    text = await resp.text()

                playlist = parse_m3u8(text, playlist_url)
                if playlist.is_master:
                    if not playlist.variants:
                        raise RuntimeError("No stream variants found in master M3U8.")
                    chosen = playlist.variants[0]
                    if self.item.media_format_id:
                        for v in playlist.variants:
                            if v.url == self.item.media_format_id or v.resolution == self.item.media_format_id:
                                chosen = v
                                break
                    async with session.get(chosen.url, headers=headers, **proxy_kw) as vresp:
                        if vresp.status >= 400:
                            raise RuntimeError(f"HLS variant HTTP {vresp.status}")
                        playlist_url = str(vresp.url)
                        text = await vresp.text()
                    playlist = parse_m3u8(text, playlist_url)

                if not playlist.segments:
                    raise RuntimeError("M3U8 playlist contains zero segments.")
            except Exception as exc:
                self.item.status = DownloadStatus.ERROR.value
                self.item.error_message = str(exc)
                await self._emit()
                return self.item

            # Prepare segment state list for live progress & resume
            total_segs = len(playlist.segments)
            if len(self.item.segments) != total_segs:
                self.item.segments = [
                    SegmentState(index=s.index, start_byte=s.index, end_byte=s.index, downloaded_bytes=0, status="pending")
                    for s in playlist.segments
                ]
            self.item.resumable = True
            self.item.total_size = total_segs  # Track segment units until final muxed byte size is known
            self.item.status = DownloadStatus.DOWNLOADING.value

            # Fetch optional init segment & AES keys
            key_cache: dict[str, bytes] = {}
            init_path = temp_dir / "init.mp4"
            if playlist.init_url and not init_path.exists():
                async with session.get(playlist.init_url, headers=headers, **proxy_kw) as ir:
                    if ir.status < 400:
                        init_path.write_bytes(await ir.read())

            for seg in playlist.segments:
                if seg.key_method == "AES-128" and seg.key_uri and seg.key_uri not in key_cache:
                    async with session.get(seg.key_uri, headers=headers, **proxy_kw) as kr:
                        if kr.status >= 400:
                            self.item.status = DownloadStatus.ERROR.value
                            self.item.error_message = f"Failed to fetch AES key: HTTP {kr.status}"
                            await self._emit()
                            return self.item
                        key_cache[seg.key_uri] = await kr.read()

            sem = asyncio.Semaphore(max(1, min(self.item.connections, self.settings.max_connections_per_download)))

            async def fetch_one(seg_info: HLSSegmentInfo) -> None:
                st = self.item.segments[seg_info.index]
                part = temp_dir / f"hls_{seg_info.index:05d}.ts"
                if part.exists() and st.status == "completed":
                    return
                async with sem:
                    if self._stop_event.is_set() or self._fatal_error:
                        return
                    st.status = "downloading"
                    for attempt in range(self.settings.max_retries + 1):
                        if self._stop_event.is_set():
                            st.status = "paused" if self.pause_event.is_set() else "cancelled"
                            return
                        try:
                            async with session.get(seg_info.url, headers=headers, **proxy_kw) as sr:
                                if sr.status >= 400:
                                    raise RuntimeError(f"Segment {seg_info.index} HTTP {sr.status}")
                                data = await sr.read()
                            if not await self.global_limiter.acquire(len(data), self._stop_event):
                                st.status = "paused"
                                return
                            if not await self.item_limiter.acquire(len(data), self._stop_event):
                                st.status = "paused"
                                return
                            if seg_info.key_method == "AES-128" and seg_info.key_uri in key_cache:
                                data = _decrypt_aes128_cbc(
                                    data, key_cache[seg_info.key_uri], seg_info.key_iv or (b"\x00" * 16)
                                )
                            part.write_bytes(data)
                            st.downloaded_bytes = 1
                            st.status = "completed"
                            self._recent_bytes.append((time.monotonic(), len(data)))
                            self.item.downloaded_size = sum(1 for x in self.item.segments if x.status == "completed")
                            return
                        except Exception as exc:
                            if attempt >= self.settings.max_retries:
                                st.status = "error"
                                st.error = str(exc)
                                self._fatal_error = str(exc)
                                return
                            await asyncio.sleep(0.5 * (attempt + 1))

            tasks = [asyncio.create_task(fetch_one(s)) for s in playlist.segments]

            async def ticker() -> None:
                while not all(t.done() for t in tasks):
                    await asyncio.sleep(0.25)
                    await self._emit()

            tk = asyncio.create_task(ticker())
            try:
                await asyncio.gather(*tasks)
            finally:
                if not tk.done():
                    tk.cancel()
                    try:
                        await tk
                    except asyncio.CancelledError:
                        pass

        self.item.speed_bps = 0.0
        if self.cancel_event.is_set():
            self.item.status = DownloadStatus.CANCELLED.value
            shutil.rmtree(temp_dir, ignore_errors=True)
            await self._emit()
            return self.item

        if self.pause_event.is_set():
            self.item.status = DownloadStatus.PAUSED.value
            await self._emit()
            return self.item

        if self._fatal_error:
            self.item.status = DownloadStatus.ERROR.value
            self.item.error_message = self._fatal_error
            await self._emit()
            return self.item

        self.item.status = DownloadStatus.MERGING.value
        await self._emit()

        out_name = Path(self.item.filename or "video.mp4").stem + ".mp4"
        dest_path = resolve_target_path(self.item.save_dir, out_name, self.settings.duplicate_action)
        self.item.filename = dest_path.name

        raw_combined = temp_dir / "combined_raw.bin"
        with open(raw_combined, "wb") as out_fh:
            if init_path.exists():
                out_fh.write(init_path.read_bytes())
            for seg_info in playlist.segments:
                part = temp_dir / f"hls_{seg_info.index:05d}.ts"
                out_fh.write(part.read_bytes())

        code, err = await asyncio.to_thread(
            _run_ffmpeg_sync,
            ["-y", "-i", str(raw_combined), "-c", "copy", str(dest_path)],
        )
        if code != 0 or not dest_path.exists():
            # Fallback if stream is non-standard for mp4 remux: keep playable .ts/.mp4 copy
            shutil.copyfile(raw_combined, dest_path)

        latest_dir = Path(self.item.save_dir)
        target_name = Path(self.item.filename or dest_path.name).stem + ".mp4"
        if (latest_dir != dest_path.parent or target_name != dest_path.name) and dest_path.exists():
            final_dest = resolve_target_path(latest_dir, target_name, self.settings.duplicate_action)
            if final_dest != dest_path:
                final_dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(dest_path), str(final_dest))
                dest_path = final_dest
                self.item.filename = dest_path.name
                self.item.save_dir = str(dest_path.parent)

        final_size = dest_path.stat().st_size
        shutil.rmtree(temp_dir, ignore_errors=True)
        self.item.total_size = final_size
        self.item.downloaded_size = final_size
        self.item.status = DownloadStatus.COMPLETED.value
        self.item.completed_at = time.time()
        await self._emit()
        return self.item


class DASHDownloadTask:
    """Downloads DASH (.mpd) video + audio tracks concurrently and muxes them with FFmpeg."""

    def __init__(
        self,
        item: DownloadItem,
        settings: AppSettings,
        global_limiter: AsyncTokenBucket,
        on_progress: ProgressCallback | None = None,
    ) -> None:
        self.item = item
        self.settings = settings
        self.global_limiter = global_limiter
        self.item_limiter = AsyncTokenBucket(
            item.speed_limit_kbps * 1024 if (item.speed_limiter_enabled and item.speed_limit_kbps > 0) else 0.0
        )
        self.on_progress = on_progress
        self.pause_event = asyncio.Event()
        self.cancel_event = asyncio.Event()
        self._stop_event = asyncio.Event()
        self._recent_bytes: list[tuple[float, int]] = []
        self._fatal_error = ""

    def request_pause(self) -> None:
        self.pause_event.set()
        self._stop_event.set()

    def request_cancel(self) -> None:
        self.cancel_event.set()
        self._stop_event.set()

    def update_speed_limit(self, enabled: bool, kbps: int) -> None:
        self.item.speed_limiter_enabled = enabled
        self.item.speed_limit_kbps = max(0, int(kbps))
        self.item_limiter.set_rate((kbps * 1024.0) if (enabled and kbps > 0) else 0.0)

    def _temp_dir(self) -> Path:
        if not self.item.temp_dir:
            self.item.temp_dir = str(Path(self.settings.temp_dir) / self.item.id)
        d = Path(self.item.temp_dir)
        d.mkdir(parents=True, exist_ok=True)
        return d

    async def _emit(self) -> None:
        now = time.monotonic()
        cutoff = now - 2.0
        self._recent_bytes = [(t, b) for (t, b) in self._recent_bytes if t >= cutoff]
        recent = sum(b for _, b in self._recent_bytes)
        span = max(0.25, now - self._recent_bytes[0][0]) if self._recent_bytes else 1.0
        self.item.speed_bps = recent / span if self._recent_bytes else 0.0
        if self.on_progress:
            res = self.on_progress(self.item)
            if asyncio.iscoroutine(res):
                await res

    async def run(self) -> DownloadItem:
        self.item.status = DownloadStatus.CONNECTING.value
        self.item.error_message = ""
        await self._emit()

        headers = _build_headers(self.settings, self.item.headers)
        proxy_kw = _proxy_kwargs(self.settings)
        timeout = aiohttp.ClientTimeout(total=self.settings.timeout_seconds)
        temp_dir = self._temp_dir()

        async with aiohttp.ClientSession(
            timeout=timeout, trust_env=(self.settings.proxy_mode == "system")
        ) as session:
            try:
                async with session.get(self.item.url, headers=headers, **proxy_kw) as resp:
                    if resp.status >= 400:
                        raise RuntimeError(f"DASH MPD HTTP {resp.status}")
                    mpd_url = str(resp.url)
                    xml_text = await resp.text()
                tracks = parse_mpd(xml_text, mpd_url)
            except Exception as exc:
                self.item.status = DownloadStatus.ERROR.value
                self.item.error_message = str(exc)
                await self._emit()
                return self.item

            video_tracks = [t for t in tracks if t.track_type == "video"]
            audio_tracks = [t for t in tracks if t.track_type == "audio"]
            chosen_video = video_tracks[0] if video_tracks else None
            if self.item.media_format_id and video_tracks:
                for vt in video_tracks:
                    if vt.rep_id == self.item.media_format_id:
                        chosen_video = vt
                        break
            chosen_audio = audio_tracks[0] if audio_tracks else None

            if not chosen_video and not chosen_audio:
                self.item.status = DownloadStatus.ERROR.value
                self.item.error_message = "No playable video/audio tracks found in MPD manifest."
                await self._emit()
                return self.item

            jobs: list[tuple[int, str, Path]] = []
            idx = 0
            if chosen_video:
                if chosen_video.init_url:
                    jobs.append((idx, chosen_video.init_url, temp_dir / f"v_{idx:05d}.bin"))
                    idx += 1
                for u in chosen_video.segment_urls:
                    jobs.append((idx, u, temp_dir / f"v_{idx:05d}.bin"))
                    idx += 1
            audio_start_idx = idx
            if chosen_audio:
                if chosen_audio.init_url:
                    jobs.append((idx, chosen_audio.init_url, temp_dir / f"a_{idx:05d}.bin"))
                    idx += 1
                for u in chosen_audio.segment_urls:
                    jobs.append((idx, u, temp_dir / f"a_{idx:05d}.bin"))
                    idx += 1

            if len(self.item.segments) != len(jobs):
                self.item.segments = [
                    SegmentState(index=j[0], start_byte=j[0], end_byte=j[0], downloaded_bytes=0, status="pending")
                    for j in jobs
                ]
            self.item.resumable = True
            self.item.total_size = len(jobs)
            self.item.status = DownloadStatus.DOWNLOADING.value

            sem = asyncio.Semaphore(max(1, min(self.item.connections, self.settings.max_connections_per_download)))

            async def fetch_job(job_idx: int, url: str, out_file: Path) -> None:
                st = self.item.segments[job_idx]
                if out_file.exists() and st.status == "completed":
                    return
                async with sem:
                    if self._stop_event.is_set() or self._fatal_error:
                        return
                    st.status = "downloading"
                    try:
                        async with session.get(url, headers=headers, **proxy_kw) as r:
                            if r.status >= 400:
                                raise RuntimeError(f"DASH segment HTTP {r.status}")
                            data = await r.read()
                        if not await self.global_limiter.acquire(len(data), self._stop_event):
                            st.status = "paused"
                            return
                        if not await self.item_limiter.acquire(len(data), self._stop_event):
                            st.status = "paused"
                            return
                        out_file.write_bytes(data)
                        st.downloaded_bytes = 1
                        st.status = "completed"
                        self._recent_bytes.append((time.monotonic(), len(data)))
                        self.item.downloaded_size = sum(1 for x in self.item.segments if x.status == "completed")
                    except Exception as exc:
                        st.status = "error"
                        st.error = str(exc)
                        self._fatal_error = str(exc)

            tasks = [asyncio.create_task(fetch_job(i, u, p)) for (i, u, p) in jobs]

            async def ticker() -> None:
                while not all(t.done() for t in tasks):
                    await asyncio.sleep(0.25)
                    await self._emit()

            tk = asyncio.create_task(ticker())
            try:
                await asyncio.gather(*tasks)
            finally:
                if not tk.done():
                    tk.cancel()
                    try:
                        await tk
                    except asyncio.CancelledError:
                        pass

        self.item.speed_bps = 0.0
        if self.cancel_event.is_set():
            self.item.status = DownloadStatus.CANCELLED.value
            shutil.rmtree(temp_dir, ignore_errors=True)
            await self._emit()
            return self.item
        if self.pause_event.is_set():
            self.item.status = DownloadStatus.PAUSED.value
            await self._emit()
            return self.item
        if self._fatal_error:
            self.item.status = DownloadStatus.ERROR.value
            self.item.error_message = self._fatal_error
            await self._emit()
            return self.item

        self.item.status = DownloadStatus.MERGING.value
        await self._emit()

        out_name = Path(self.item.filename or "video.mp4").stem + ".mp4"
        dest_path = resolve_target_path(self.item.save_dir, out_name, self.settings.duplicate_action)
        self.item.filename = dest_path.name

        video_raw = temp_dir / "video_raw.mp4"
        audio_raw = temp_dir / "audio_raw.mp4"
        if chosen_video:
            with open(video_raw, "wb") as vf:
                for i, _, p in jobs[:audio_start_idx]:
                    vf.write(p.read_bytes())
        if chosen_audio:
            with open(audio_raw, "wb") as af:
                for i, _, p in jobs[audio_start_idx:]:
                    af.write(p.read_bytes())

        if chosen_video and chosen_audio:
            code, err = await asyncio.to_thread(
                _run_ffmpeg_sync,
                ["-y", "-i", str(video_raw), "-i", str(audio_raw), "-c", "copy", str(dest_path)],
            )
            if code != 0 or not dest_path.exists():
                raise RuntimeError(f"FFmpeg DASH mux failed: {err}")
        elif chosen_video:
            shutil.copyfile(video_raw, dest_path)
        else:
            shutil.copyfile(audio_raw, dest_path)

        latest_dir = Path(self.item.save_dir)
        target_name = Path(self.item.filename or dest_path.name).stem + ".mp4"
        if (latest_dir != dest_path.parent or target_name != dest_path.name) and dest_path.exists():
            final_dest = resolve_target_path(latest_dir, target_name, self.settings.duplicate_action)
            if final_dest != dest_path:
                final_dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(dest_path), str(final_dest))
                dest_path = final_dest
                self.item.filename = dest_path.name
                self.item.save_dir = str(dest_path.parent)

        final_size = dest_path.stat().st_size
        shutil.rmtree(temp_dir, ignore_errors=True)
        self.item.total_size = final_size
        self.item.downloaded_size = final_size
        self.item.status = DownloadStatus.COMPLETED.value
        self.item.completed_at = time.time()
        await self._emit()
        return self.item


class _YtdlpStopSignal(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


async def probe_ytdlp(
    url: str,
    headers: dict[str, str] | None = None,
    cookie_data: str = "",
) -> dict[str, Any]:
    """Extracts video metadata and IDM-style quality presets using yt-dlp without downloading."""
    import yt_dlp

    effective_cookies = cookie_data or get_session_cookies(url)

    def _run() -> dict[str, Any]:
        sanitize_environment_path()
        js_runtimes = find_safe_js_runtimes()
        ydl_logger = _YtdlpCaptureLogger(f"probe:{url[:60]}")
        get_app_logger().info(
            "probe_ytdlp start url=%s js_runtimes=%s has_cookies=%s",
            url,
            list(js_runtimes.keys()) or ["NONE"],
            bool(effective_cookies),
        )
        base_opts: dict[str, Any] = {
            "quiet": True,
            "no_warnings": False,
            "skip_download": True,
            "noplaylist": True,
            "paths": {"temp": tempfile.gettempdir()},
            "js_runtimes": js_runtimes,
            "logger": ydl_logger,
        }
        attempts = _build_ytdlp_attempt_configs(
            url,
            base_opts,
            cookie_txt=effective_cookies,
            http_headers=headers,
            js_runtimes=js_runtimes,
            requested_fmt="",
        )
        ydl, info, _used_opts, _ = _extract_info_with_attempts(
            yt_dlp, url, attempts, allow_cache=False, ydl_logger=ydl_logger
        )
        try:
            if isinstance(info, dict) and isinstance(info.get("formats"), list):
                _store_cached_ytdlp_info(url, info)
            raw_formats = info.get("formats", []) or []
            duration = float(info.get("duration") or 0)

            # Find best audio stream to estimate combined video+audio size/bitrate
            best_audio = None
            for f in raw_formats:
                if (f.get("vcodec") or "none") == "none" and (f.get("acodec") or "none") != "none":
                    abr = float(f.get("abr") or f.get("tbr") or 0)
                    if best_audio is None or abr > float(best_audio.get("abr") or best_audio.get("tbr") or 0):
                        best_audio = f
            best_audio_kbps = float((best_audio or {}).get("abr") or (best_audio or {}).get("tbr") or 128)
            best_audio_bytes = int((best_audio or {}).get("filesize") or (best_audio or {}).get("filesize_approx") or 0)

            # Group video streams cleanly by resolution (e.g. 2160p, 1440p, 1080p, 720p, 480p, 360p, 240p, 144p)
            by_height: dict[int, dict[str, Any]] = {}
            for f in raw_formats:
                vcodec = f.get("vcodec") or "none"
                acodec = f.get("acodec") or "none"
                height = int(f.get("height") or 0)
                if vcodec == "none" or height <= 0:
                    continue
                ext = (f.get("ext") or "mp4").lower()
                proto = str(f.get("protocol") or "").lower()
                tbr = float(f.get("tbr") or f.get("vbr") or 0)
                fsize = int(f.get("filesize") or f.get("filesize_approx") or 0)
                is_mp4 = ext == "mp4"
                is_avc = "avc" in str(vcodec).lower() or "h264" in str(vcodec).lower()
                is_direct_http = proto in ("http", "https")

                # Prefer direct HTTPS or HLS m3u8 MP4/H.264 streams
                is_hls = proto in ("m3u8", "m3u8_native")
                score = (
                    (10 if is_direct_http else (8 if is_hls else 0))
                    + (3 if is_mp4 else 0)
                    + (2 if is_avc else 0)
                    + (tbr / 100000.0)
                )
                prev = by_height.get(height)
                if prev is None or score > prev["_score"]:
                    total_kbps = int(round(tbr + (0 if acodec != "none" else best_audio_kbps)))
                    v_bytes = fsize
                    if v_bytes <= 0 and tbr > 0 and duration > 0:
                        v_bytes = int((tbr * 1000 / 8) * duration)
                    a_bytes = 0 if acodec != "none" else best_audio_bytes
                    est_bytes = v_bytes + a_bytes
                    hd_tag = " HD" if height >= 720 else ""
                    kbps_txt = f", {total_kbps} kbps" if total_kbps > 0 else ""
                    label = f"MP4 file, quality {height}p{hd_tag}{kbps_txt}"
                    fmt_id = str(f.get("format_id", ""))
                    if acodec == "none" and best_audio and best_audio.get("format_id"):
                        fmt_id = f"{fmt_id}+{best_audio['format_id']}"
                    by_height[height] = {
                        "format_id": fmt_id,
                        "ext": "mp4",
                        "height": height,
                        "tbr": total_kbps,
                        "filesize": est_bytes,
                        "vcodec": vcodec,
                        "acodec": acodec if acodec != "none" else (best_audio or {}).get("acodec", "aac"),
                        "label": label,
                        "_score": score,
                    }

            formats_out: list[dict[str, Any]] = []
            for h in sorted(by_height.keys(), reverse=True):
                entry = by_height[h]
                entry.pop("_score", None)
                formats_out.append(entry)

            if best_audio:
                a_kbps = int(round(best_audio_kbps))
                a_bytes = best_audio_bytes or (int((a_kbps * 1000 / 8) * duration) if duration > 0 else 0)
                formats_out.append(
                    {
                        "format_id": str(best_audio.get("format_id", "bestaudio")),
                        "ext": str(best_audio.get("ext") or "m4a"),
                        "height": 0,
                        "tbr": a_kbps,
                        "filesize": a_bytes,
                        "vcodec": "none",
                        "acodec": best_audio.get("acodec") or "aac",
                        "label": f"Audio Only ({str(best_audio.get('ext') or 'm4a').upper()}, {a_kbps} kbps)",
                    }
                )

            return {
                "title": info.get("title") or "video",
                "duration": duration,
                "extractor": info.get("extractor_key") or "",
                "formats": formats_out,
            }
        finally:
            try:
                ydl.close()
            except Exception:
                pass

    return await asyncio.to_thread(_run)


class YtdlpDownloadTask:
    """
    Downloads complex streaming URLs at maximum bandwidth:
    - Resolves target format(s) via yt-dlp
    - Accelerates direct HTTP/HTTPS video & audio streams with multi-connection
      DynamicDownloadTask + work stealing and muxes via FFmpeg
    - Falls back seamlessly to concurrent yt-dlp fragment downloader for HLS/special protocols
    """

    def __init__(
        self,
        item: DownloadItem,
        settings: AppSettings,
        on_progress: ProgressCallback | None = None,
    ) -> None:
        self.item = item
        self.settings = settings
        self.on_progress = on_progress
        self._pause_requested = False
        self._cancel_requested = False
        self._sub_tasks: list[DynamicDownloadTask] = []

    def request_pause(self) -> None:
        self._pause_requested = True
        for st in self._sub_tasks:
            st.request_pause()

    def request_cancel(self) -> None:
        self._cancel_requested = True
        for st in self._sub_tasks:
            st.request_cancel()

    def update_speed_limit(self, enabled: bool, kbps: int) -> None:
        self.item.speed_limiter_enabled = enabled
        self.item.speed_limit_kbps = max(0, int(kbps))
        for st in self._sub_tasks:
            st.update_speed_limit(enabled, kbps)

    async def _download_via_dynamic_streams(
        self,
        stream_specs: list[dict[str, Any]],
        dest_path: Path,
        ffmpeg_bin: str | None,
    ) -> bool:
        """Downloads 1 (muxed) or 2 (video + audio) direct HTTPS streams using parallel DynamicDownloadTask."""
        temp_dir = Path(self.settings.temp_dir) / self.item.id
        temp_dir.mkdir(parents=True, exist_ok=True)
        self.item.temp_dir = str(temp_dir)

        limiter_rate = (
            self.item.speed_limit_kbps * 1024.0
            if (self.item.speed_limiter_enabled and self.item.speed_limit_kbps > 0)
            else (
                self.settings.global_speed_limit_kbps * 1024.0
                if (self.settings.global_speed_limit_enabled and self.settings.global_speed_limit_kbps > 0)
                else 0.0
            )
        )
        shared_limiter = AsyncTokenBucket(limiter_rate)

        sub_items: list[DownloadItem] = []
        sub_tasks: list[DynamicDownloadTask] = []
        total_conns = max(4, min(16, self.settings.max_connections_per_download))

        for idx, spec in enumerate(stream_specs):
            ext = spec.get("ext") or "mp4"
            sub_dir = temp_dir / f"stream_{idx}"
            sub_dir.mkdir(parents=True, exist_ok=True)
            conns = total_conns if len(stream_specs) == 1 else (total_conns if idx == 0 else max(2, total_conns // 4))
            sub_item = DownloadItem(
                id=f"{self.item.id}_s{idx}",
                url=spec["url"],
                filename=f"part_{idx}.{ext}",
                save_dir=str(sub_dir),
                temp_dir=str(sub_dir / "parts"),
                headers=dict(spec.get("http_headers") or self.item.headers or {}),
                connections=conns,
            )
            sub_items.append(sub_item)

        async def aggregate_progress(_updated: DownloadItem) -> None:
            combined_segs: list[SegmentState] = []
            offset_idx = 0
            byte_offset = 0
            tot_bytes = 0
            dl_bytes = 0
            spd = 0.0
            unknown_tot = False
            for si in sub_items:
                if si.total_size <= 0:
                    unknown_tot = True
                else:
                    tot_bytes += si.total_size
                dl_bytes += si.downloaded_size
                spd += si.speed_bps
                for s in si.segments:
                    sb = s.start_byte + byte_offset
                    eb = (s.end_byte + byte_offset) if s.end_byte >= 0 else -1
                    combined_segs.append(
                        SegmentState(
                            index=offset_idx,
                            start_byte=sb,
                            end_byte=eb,
                            downloaded_bytes=s.downloaded_bytes,
                            status=s.status,
                            speed_bps=s.speed_bps,
                            error=s.error,
                        )
                    )
                    offset_idx += 1
                if si.total_size > 0:
                    byte_offset += si.total_size

            self.item.total_size = -1 if unknown_tot else tot_bytes
            self.item.downloaded_size = dl_bytes
            self.item.speed_bps = spd
            self.item.resumable = all(si.resumable for si in sub_items)
            self.item.segments = combined_segs
            if self.item.total_size > 0 and spd > 1.0:
                self.item.eta_seconds = max(0.0, (self.item.total_size - dl_bytes) / spd)
            else:
                self.item.eta_seconds = -1.0
            if self.on_progress:
                res = self.on_progress(self.item)
                if asyncio.iscoroutine(res):
                    await res

        for si in sub_items:
            t = DynamicDownloadTask(si, self.settings, shared_limiter, on_progress=aggregate_progress)
            sub_tasks.append(t)

        self._sub_tasks = sub_tasks
        self.item.status = DownloadStatus.DOWNLOADING.value
        results = await asyncio.gather(*(t.run() for t in sub_tasks))
        self._sub_tasks = []

        if self._cancel_requested:
            self.item.status = DownloadStatus.CANCELLED.value
            shutil.rmtree(temp_dir, ignore_errors=True)
            return True
        if self._pause_requested:
            self.item.status = DownloadStatus.PAUSED.value
            return True
        if any(r.status != DownloadStatus.COMPLETED.value for r in results):
            return False

        self.item.status = DownloadStatus.MERGING.value
        if self.on_progress:
            res = self.on_progress(self.item)
            if asyncio.iscoroutine(res):
                await res

        part_files = [r.target_path for r in results]
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        if len(part_files) == 1:
            if ffmpeg_bin and part_files[0].suffix.lower() != dest_path.suffix.lower():
                code, _err = await asyncio.to_thread(
                    _run_ffmpeg_sync,
                    ["-y", "-i", str(part_files[0]), "-c", "copy", str(dest_path)],
                )
                if code != 0 or not dest_path.exists():
                    shutil.move(str(part_files[0]), str(dest_path))
            else:
                shutil.move(str(part_files[0]), str(dest_path))
        else:
            if not ffmpeg_bin:
                return False
            code, _err = await asyncio.to_thread(
                _run_ffmpeg_sync,
                ["-y", "-i", str(part_files[0]), "-i", str(part_files[1]), "-c", "copy", str(dest_path)],
            )
            if code != 0 or not dest_path.exists():
                return False

        shutil.rmtree(temp_dir, ignore_errors=True)
        final_size = dest_path.stat().st_size
        self.item.filename = dest_path.name
        self.item.total_size = final_size
        self.item.downloaded_size = final_size
        self.item.speed_bps = 0.0
        self.item.eta_seconds = -1.0
        self.item.status = DownloadStatus.COMPLETED.value
        self.item.completed_at = time.time()
        return True

    async def run(self) -> DownloadItem:
        import yt_dlp

        self.item.status = DownloadStatus.CONNECTING.value
        self.item.error_message = ""
        loop = asyncio.get_running_loop()

        last_emit_ts = [0.0]
        task_finished = [False]

        def emit_from_thread(force: bool = False) -> None:
            if task_finished[0]:
                return
            now = time.monotonic()
            if not force and (now - last_emit_ts[0]) < 0.06:
                return
            last_emit_ts[0] = now
            if self.on_progress:
                snap = replace(self.item, segments=[replace(s) for s in self.item.segments])
                res = self.on_progress(snap)
                if asyncio.iscoroutine(res):
                    asyncio.run_coroutine_threadsafe(res, loop)

        emit_from_thread(force=True)

        save_dir = Path(self.item.save_dir or self.settings.default_download_dir)
        save_dir.mkdir(parents=True, exist_ok=True)
        safe_stem = Path(sanitize_filename(self.item.filename or "video")).stem
        resolved_target = resolve_target_path(save_dir, f"{safe_stem}.mp4", self.settings.duplicate_action)
        out_tmpl = str(save_dir / f"{resolved_target.stem}.%(ext)s")

        ffmpeg_bin = find_ffmpeg()
        fmt = self.item.media_format_id or "bestvideo*+bestaudio/best"
        if self.item.media_format_id:
            if "+" in fmt:
                fmt = f"{fmt}/bestvideo*+bestaudio/best"
            else:
                fmt = f"{fmt}+bestaudio/{fmt}/bestvideo*+bestaudio/best"

        sanitize_environment_path()
        js_runtimes = find_safe_js_runtimes()

        final_filepath: dict[str, str] = {"path": ""}
        stream_state: dict[str, Any] = {
            "completed_bytes": 0,
            "cur_max_bytes": 0,
            "known_total": -1,
            "num_streams": 1,
            "finished_streams": 0,
        }

        def progress_hook(d: dict[str, Any]) -> None:
            if self._cancel_requested:
                raise _YtdlpStopSignal("cancelled")
            if self._pause_requested:
                raise _YtdlpStopSignal("paused")
            st = d.get("status")
            if st == "downloading":
                self.item.status = DownloadStatus.DOWNLOADING.value
                dl_raw = int(d.get("downloaded_bytes") or 0)
                stream_state["cur_max_bytes"] = max(stream_state["cur_max_bytes"], dl_raw)
                dl = stream_state["completed_bytes"] + dl_raw
                tot_raw = int(d.get("total_bytes") or d.get("total_bytes_estimate") or -1)
                tot = (
                    stream_state["known_total"]
                    if stream_state["known_total"] > 0
                    else (stream_state["completed_bytes"] + tot_raw if tot_raw > 0 else -1)
                )
                if tot > 0 and dl > tot:
                    tot = dl
                raw_spd = d.get("speed")
                if "korpus_segments" in d and raw_spd is not None:
                    spd = max(0.0, float(raw_spd))
                    stream_state["ema_speed"] = spd
                elif raw_spd is None:
                    # Preserve prior smoothed speed across chunk/fragment handoffs instead of dropping to 0
                    spd = float(stream_state.get("ema_speed") or 0.0)
                else:
                    inst_spd = max(0.0, float(raw_spd))
                    prev_ema = float(stream_state.get("ema_speed") or 0.0)
                    spd = inst_spd if prev_ema <= 0.0 else (0.35 * inst_spd + 0.65 * prev_ema)
                    stream_state["ema_speed"] = spd
                eta = float(d.get("eta") or -1.0)
                if eta < 0 and tot > 0 and spd > 100.0:
                    eta = max(0.0, (tot - dl) / spd)
                self.item.downloaded_size = dl
                self.item.total_size = tot
                self.item.speed_bps = spd
                self.item.eta_seconds = eta
                self.item.resumable = True

                parallel_segs = d.get("korpus_segments")
                if isinstance(parallel_segs, list) and parallel_segs:
                    self.item.segments = parallel_segs
                elif tot > 0:
                    num_workers = max(1, min(8, self.settings.max_connections_per_download))
                    part_sz = max(1, tot // num_workers)
                    segs: list[SegmentState] = []
                    frag_count = int(d.get("fragment_count") or 0)
                    for i in range(num_workers):
                        sb = i * part_sz
                        eb = (tot - 1) if i == num_workers - 1 else (sb + part_sz - 1)
                        seg_len = eb - sb + 1
                        if frag_count > 1:
                            seg_dl = min(seg_len, dl // num_workers if i < num_workers - 1 else dl - (dl // num_workers) * (num_workers - 1))
                            seg_st = "completed" if seg_dl >= seg_len else "downloading"
                        else:
                            seg_dl = max(0, min(seg_len, dl - sb))
                            seg_st = "completed" if seg_dl >= seg_len else ("downloading" if seg_dl > 0 or i == 0 else "pending")
                        segs.append(
                            SegmentState(
                                index=i,
                                start_byte=sb,
                                end_byte=eb,
                                downloaded_bytes=seg_dl,
                                status=seg_st,
                                speed_bps=(spd / num_workers) if seg_st == "downloading" else 0.0,
                            )
                        )
                    self.item.segments = segs
                else:
                    self.item.segments = [
                        SegmentState(index=0, start_byte=0, end_byte=-1, downloaded_bytes=dl, status="downloading", speed_bps=spd)
                    ]
                emit_from_thread(force=False)
            elif st == "finished":
                fn = d.get("filename")
                if fn:
                    final_filepath["path"] = fn
                done_b = int(d.get("total_bytes") or d.get("downloaded_bytes") or stream_state["cur_max_bytes"] or 0)
                stream_state["completed_bytes"] += done_b
                stream_state["cur_max_bytes"] = 0
                stream_state["ema_speed"] = 0.0
                stream_state["finished_streams"] += 1
                if stream_state["finished_streams"] >= stream_state["num_streams"]:
                    self.item.status = DownloadStatus.MERGING.value
                emit_from_thread(force=True)

        target_ext = Path(sanitize_filename(self.item.filename or "video.mp4")).suffix.lower().lstrip(".")
        if target_ext not in ("mp4", "mkv", "webm", "m4a", "mp3"):
            target_ext = "mp4"
        merge_fmt = "mkv" if target_ext == "mkv" else ("webm" if target_ext == "webm" else "mp4")

        log = get_app_logger()
        ydl_logger = _YtdlpCaptureLogger(self.item.id[:8])
        cookie_txt = get_session_cookies(self.item.url) or get_session_cookies(self.item.referer_page)

        log.info(
            "ytdlp_task start id=%s url=%s media_format_id=%r resolved_fmt=%r js_runtimes=%s has_cookies=%s ffmpeg=%s",
            self.item.id,
            self.item.url,
            self.item.media_format_id,
            fmt,
            list(js_runtimes.keys()) or ["NONE"],
            bool(cookie_txt),
            ffmpeg_bin or "NONE",
        )

        base_opts: dict[str, Any] = {
            "format": fmt,
            "outtmpl": out_tmpl,
            "quiet": True,
            "no_warnings": False,
            "noplaylist": True,
            "continuedl": True,
            "concurrent_fragment_downloads": max(12, min(16, self.settings.max_connections_per_download * 2)),
            "http_chunk_size": 10 * 1024 * 1024,
            "buffersize": 131072,
            "merge_output_format": merge_fmt,
            "js_runtimes": js_runtimes,
            "logger": ydl_logger,
            "progress_hooks": [progress_hook],
        }
        if ffmpeg_bin:
            base_opts["ffmpeg_location"] = str(Path(ffmpeg_bin).parent)
        if self.item.speed_limiter_enabled and self.item.speed_limit_kbps > 0:
            base_opts["ratelimit"] = self.item.speed_limit_kbps * 1024
        elif self.settings.global_speed_limit_enabled and self.settings.global_speed_limit_kbps > 0:
            base_opts["ratelimit"] = self.settings.global_speed_limit_kbps * 1024

        attempts = _build_ytdlp_attempt_configs(
            self.item.url,
            base_opts,
            cookie_txt=cookie_txt,
            http_headers=self.item.headers or None,
            js_runtimes=js_runtimes,
            requested_fmt=fmt,
        )

        korpus_ydl_cls = _make_korpus_ydl_class(
            yt_dlp,
            max_workers=max(4, min(8, self.settings.max_connections_per_download)),
            stop_reason_fn=lambda: ("cancelled" if self._cancel_requested else ("paused" if self._pause_requested else "")),
            speed_limit_fn=lambda: (
                self.item.speed_limit_kbps * 1024
                if (self.item.speed_limiter_enabled and self.item.speed_limit_kbps > 0)
                else (
                    self.settings.global_speed_limit_kbps * 1024
                    if (self.settings.global_speed_limit_enabled and self.settings.global_speed_limit_kbps > 0)
                    else 0
                )
            ),
        )

        # Single extract_info pass (reusing cached probe_ytdlp info_dict when fresh to eliminate 2-4s startup delay)
        try:
            def _extract_once() -> tuple[Any, dict[str, Any], list[dict[str, Any]], bool]:
                ydl, info, _used_opts, from_cache = _extract_info_with_attempts(
                    yt_dlp,
                    self.item.url,
                    attempts,
                    allow_cache=not self.item.headers,
                    ydl_logger=ydl_logger,
                    ydl_cls=korpus_ydl_cls,
                )
                extractor_key = str(info.get("extractor_key") or "")
                req = info.get("requested_formats") or info.get("requested_downloads") or [info]
                streams: list[dict[str, Any]] = []
                if extractor_key.lower() != "youtube":
                    for r in req:
                        proto = str(r.get("protocol") or "").lower()
                        u = r.get("url") or ""
                        if proto in ("http", "https") and u.startswith(("http://", "https://")):
                            streams.append(
                                {
                                    "url": u,
                                    "ext": r.get("ext") or "mp4",
                                    "http_headers": r.get("http_headers") or {},
                                }
                            )
                    if len(streams) != len(req) or len(streams) not in (1, 2):
                        streams = []
                return ydl, info, streams, from_cache

            ydl_inst, info_dict, direct_streams, used_cache = await asyncio.to_thread(_extract_once)
            req_fmts = info_dict.get("requested_formats") or info_dict.get("requested_downloads") or [info_dict]
            stream_state["num_streams"] = max(1, len(req_fmts))
            known_sizes = [int(r.get("filesize") or r.get("filesize_approx") or 0) for r in req_fmts]
            if known_sizes and all(sz > 0 for sz in known_sizes):
                stream_state["known_total"] = sum(known_sizes)
            if direct_streams and not self._cancel_requested and not self._pause_requested:
                title = info_dict.get("title") or safe_stem
                ext_out = direct_streams[0]["ext"] if len(direct_streams) == 1 else "mp4"
                target_out = resolve_target_path(
                    save_dir,
                    f"{sanitize_filename(title)}.{ext_out}",
                    self.settings.duplicate_action,
                )
                self.item.filename = target_out.name
                handled = await self._download_via_dynamic_streams(direct_streams, target_out, ffmpeg_bin)
                if handled:
                    await asyncio.to_thread(ydl_inst.close)
                    if self.on_progress:
                        r = self.on_progress(self.item)
                        if asyncio.iscoroutine(r):
                            await r
                    return self.item

            def _finish_with_ydl() -> str:
                processed = None
                try:
                    with ydl_inst:
                        processed = ydl_inst.process_ie_result(info_dict, download=True)
                except Exception:
                    if not used_cache or self._cancel_requested or self._pause_requested:
                        raise
                    # Cached stream URL may have expired: fall back once cleanly to fresh extraction
                    with _YTDLP_INFO_LOCK:
                        _YTDLP_INFO_CACHE.pop(self.item.url, None)
                    ydl_fresh, fresh_info, _opts, _fc = _extract_info_with_attempts(
                        yt_dlp,
                        self.item.url,
                        attempts,
                        allow_cache=False,
                        ydl_logger=ydl_logger,
                        ydl_cls=korpus_ydl_cls,
                    )
                    with ydl_fresh:
                        processed = ydl_fresh.process_ie_result(fresh_info, download=True)

                real_title = str((processed or info_dict).get("title") or "").strip()
                out_file = ""
                if isinstance(processed, dict):
                    req_dls = processed.get("requested_downloads") or []
                    if req_dls and req_dls[0].get("filepath"):
                        out_file = req_dls[0]["filepath"]
                    else:
                        out_file = ydl_inst.prepare_filename(processed)
                else:
                    out_file = final_filepath["path"]

                if out_file:
                    op = Path(out_file)
                    if not op.exists() and op.with_suffix(".mp4").exists():
                        op = op.with_suffix(".mp4")
                    if op.exists():
                        latest_dir = Path(self.item.save_dir or save_dir)
                        latest_name = sanitize_filename(self.item.filename or "")
                        latest_stem = Path(latest_name).stem
                        ext = op.suffix or ".mp4"
                        desired_name: str | None = None
                        if latest_stem and latest_stem != safe_stem and latest_stem.lower() not in (
                            "watch", "video", "download", "index", "playlist"
                        ):
                            desired_name = latest_name if Path(latest_name).suffix else f"{latest_stem}{ext}"
                        elif real_title and safe_stem.lower() in ("watch", "video", "download", "index", "playlist"):
                            desired_name = f"{sanitize_filename(real_title)}{ext}"
                        elif latest_dir != save_dir:
                            desired_name = op.name

                        if desired_name or latest_dir != op.parent:
                            nice_target = resolve_target_path(
                                latest_dir,
                                desired_name or op.name,
                                self.settings.duplicate_action,
                            )
                            if nice_target != op:
                                nice_target.parent.mkdir(parents=True, exist_ok=True)
                                try:
                                    shutil.move(str(op), str(nice_target))
                                    return str(nice_target)
                                except OSError:
                                    pass
                return out_file

            produced = await asyncio.to_thread(_finish_with_ydl)
            task_finished[0] = True
            p = Path(produced) if produced else None
            if p and not p.exists() and p.with_suffix(".mp4").exists():
                p = p.with_suffix(".mp4")
            if p and p.exists():
                self.item.filename = p.name
                size = p.stat().st_size
                self.item.total_size = size
                self.item.downloaded_size = size
            self.item.speed_bps = 0.0
            self.item.eta_seconds = -1.0
            self.item.status = DownloadStatus.COMPLETED.value
            self.item.completed_at = time.time()
            self.item.segments = [
                SegmentState(index=0, start_byte=0, end_byte=max(0, self.item.total_size - 1), downloaded_bytes=self.item.downloaded_size, status="completed")
            ]
        except _YtdlpStopSignal as sig:
            self.item.speed_bps = 0.0
            self.item.status = (
                DownloadStatus.CANCELLED.value if sig.reason == "cancelled" else DownloadStatus.PAUSED.value
            )
        except Exception as exc:
            log.exception(
                "ytdlp_task error id=%s url=%s fmt=%r js=%s has_cookies=%s warnings=%s exc=%s",
                self.item.id,
                self.item.url,
                fmt,
                list(js_runtimes.keys()) or ["NONE"],
                bool(cookie_txt),
                ydl_logger.warnings[-5:],
                exc,
            )
            self.item.speed_bps = 0.0
            self.item.status = DownloadStatus.ERROR.value
            self.item.error_message = str(exc)

        if self.on_progress:
            res = self.on_progress(self.item)
            if asyncio.iscoroutine(res):
                await res
        return self.item
