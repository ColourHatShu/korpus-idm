"""Core Dynamic File Segmentation HTTP/HTTPS download engine."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import os
from pathlib import Path
import re
import shutil
import time
from typing import Awaitable, Callable

import aiohttp

from .models import (
    AppSettings,
    DownloadItem,
    DownloadStatus,
    MediaType,
    SegmentState,
)
from .speed_limiter import AsyncTokenBucket
from .utils import get_app_logger, infer_filename, resolve_target_path

_CONTENT_RANGE_RE = re.compile(r"bytes\s+(\d+)-(\d+)/(\d+|\*)", re.IGNORECASE)
_MIN_STEAL_BYTES = 256 * 1024  # 256 KB minimum remaining before another connection steals half


@dataclass
class ProbeResult:
    url: str
    final_url: str
    filename: str
    total_size: int
    resumable: bool
    mime_type: str
    status_code: int
    media_type: str = MediaType.DIRECT.value


def detect_media_type(url: str, mime_type: str | None) -> str:
    lower_url = url.split("?", 1)[0].lower()
    mime = (mime_type or "").split(";")[0].strip().lower()
    if lower_url.endswith(".m3u8") or mime in {
        "application/vnd.apple.mpegurl",
        "application/x-mpegurl",
        "audio/mpegurl",
    }:
        return MediaType.HLS.value
    if lower_url.endswith(".mpd") or mime == "application/dash+xml":
        return MediaType.DASH.value
    return MediaType.DIRECT.value


def _build_headers(settings: AppSettings, extra_headers: dict[str, str] | None = None) -> dict[str, str]:
    headers = {
        "User-Agent": settings.user_agent,
        "Accept": "*/*",
    }
    if extra_headers:
        for k, v in extra_headers.items():
            if v:
                headers[k] = v
    return headers


def _proxy_kwargs(settings: AppSettings) -> dict:
    if settings.proxy_mode == "manual" and settings.proxy_url:
        kwargs: dict = {"proxy": settings.proxy_url}
        if settings.proxy_username:
            kwargs["proxy_auth"] = aiohttp.BasicAuth(
                settings.proxy_username, settings.proxy_password
            )
        return kwargs
    return {}


async def probe_url(
    url: str,
    settings: AppSettings,
    extra_headers: dict[str, str] | None = None,
    suggested_name: str | None = None,
    session: aiohttp.ClientSession | None = None,
) -> ProbeResult:
    """
    Probes a URL using HEAD (with GET Range: bytes=0-0 fallback) to determine
    final URL, filename, total byte size, MIME type, and HTTP Range resume capability.
    """
    headers = _build_headers(settings, extra_headers)
    proxy_kw = _proxy_kwargs(settings)
    timeout = aiohttp.ClientTimeout(total=settings.timeout_seconds)
    own_session = session is None
    if own_session:
        connector = aiohttp.TCPConnector(limit=16, force_close=False)
        session = aiohttp.ClientSession(
            connector=connector,
            timeout=timeout,
            trust_env=(settings.proxy_mode == "system"),
        )

    assert session is not None
    try:
        final_url = url
        total_size = -1
        resumable = False
        mime_type = ""
        cd_header = None
        status_code = 0

        try:
            async with session.head(
                url, headers=headers, allow_redirects=True, **proxy_kw
            ) as resp:
                status_code = resp.status
                final_url = str(resp.url)
                if 200 <= resp.status < 400:
                    mime_type = resp.headers.get("Content-Type", "")
                    cd_header = resp.headers.get("Content-Disposition")
                    cl = resp.headers.get("Content-Length")
                    if cl and cl.isdigit():
                        total_size = int(cl)
                    accept_ranges = resp.headers.get("Accept-Ranges", "").lower()
                    if accept_ranges == "bytes":
                        resumable = True
        except aiohttp.ClientError:
            status_code = 0

        # Many servers/CDNs block HEAD (403/405/501) or omit Accept-Ranges on HEAD.
        # Verify Range capability with a single-byte GET probe.
        need_range_probe = (
            status_code == 0
            or status_code >= 400
            or total_size < 0
            or not resumable
        )
        if need_range_probe:
            probe_headers = dict(headers)
            probe_headers["Range"] = "bytes=0-0"
            try:
                async with session.get(
                    url, headers=probe_headers, allow_redirects=True, **proxy_kw
                ) as resp:
                    status_code = resp.status
                    final_url = str(resp.url)
                    if 200 <= resp.status < 400:
                        mime_type = resp.headers.get("Content-Type", mime_type)
                        cd_header = resp.headers.get("Content-Disposition", cd_header)
                        cr = resp.headers.get("Content-Range", "")
                        m = _CONTENT_RANGE_RE.search(cr)
                        if resp.status == 206 and m:
                            resumable = True
                            total_size = int(m.group(3)) if m.group(3) != "*" else -1
                        elif resp.status == 200:
                            # Server ignored Range=0-0 -> not resumable by byte ranges
                            cl = resp.headers.get("Content-Length")
                            total_size = int(cl) if (cl and cl.isdigit()) else -1
                            resumable = resp.headers.get("Accept-Ranges", "").lower() == "bytes"
            except aiohttp.ClientError:
                pass

        # Fallback plain GET headers-only probe if server blocked HEAD AND Range (e.g. 403/405/416)
        if status_code == 0 or status_code >= 400:
            try:
                async with session.get(
                    url, headers=headers, allow_redirects=True, **proxy_kw
                ) as resp:
                    status_code = resp.status
                    final_url = str(resp.url)
                    if 200 <= resp.status < 400:
                        mime_type = resp.headers.get("Content-Type", mime_type)
                        cd_header = resp.headers.get("Content-Disposition", cd_header)
                        cl = resp.headers.get("Content-Length")
                        if cl and cl.isdigit():
                            total_size = int(cl)
                        resumable = resp.headers.get("Accept-Ranges", "").lower() == "bytes"
            except aiohttp.ClientError:
                pass

        filename = infer_filename(
            final_url,
            content_disposition=cd_header,
            content_type=mime_type,
            suggested_name=suggested_name,
        )
        media_type = detect_media_type(final_url, mime_type)
        return ProbeResult(
            url=url,
            final_url=final_url,
            filename=filename,
            total_size=total_size,
            resumable=resumable,
            mime_type=mime_type,
            status_code=status_code,
            media_type=media_type,
        )
    finally:
        if own_session:
            await session.close()


def build_initial_segments(
    total_size: int,
    connections: int,
    resumable: bool,
    min_split_bytes: int = 128 * 1024,
) -> list[SegmentState]:
    """Partitions total_size into initial contiguous dynamic segments."""
    if not resumable or total_size <= 0:
        end = total_size - 1 if total_size > 0 else -1
        return [SegmentState(index=0, start_byte=0, end_byte=end, downloaded_bytes=0, status="pending")]

    max_parts = max(1, min(connections, total_size // max(1, min_split_bytes)))
    if max_parts <= 1:
        return [SegmentState(index=0, start_byte=0, end_byte=total_size - 1, downloaded_bytes=0, status="pending")]

    chunk_size = total_size // max_parts
    segments: list[SegmentState] = []
    offset = 0
    for idx in range(max_parts):
        end = (total_size - 1) if idx == max_parts - 1 else (offset + chunk_size - 1)
        segments.append(
            SegmentState(index=idx, start_byte=offset, end_byte=end, downloaded_bytes=0, status="pending")
        )
        offset = end + 1
    return segments


def verify_segments_contiguous(segments: list[SegmentState], total_size: int) -> bool:
    """Verifies segments sorted by start_byte cover [0, total_size - 1] with zero gaps/overlaps."""
    if total_size < 0:
        return len(segments) == 1 and segments[0].status == "completed"
    if total_size == 0:
        return True
    ordered = sorted(segments, key=lambda s: s.start_byte)
    expected = 0
    for seg in ordered:
        if seg.start_byte != expected:
            return False
        if seg.end_byte < seg.start_byte:
            return False
        if seg.downloaded_bytes != seg.total_bytes:
            return False
        expected = seg.end_byte + 1
    return expected == total_size


ProgressCallback = Callable[[DownloadItem], Awaitable[None] | None]


class DynamicDownloadTask:
    """
    Executes a single multi-connection dynamic-segmentation HTTP/HTTPS download.
    Supports dynamic work-stealing, real-time speed limiting, pause/resume, and merge verification.
    """

    def __init__(
        self,
        item: DownloadItem,
        settings: AppSettings,
        global_limiter: AsyncTokenBucket,
        on_progress: ProgressCallback | None = None,
        min_steal_bytes: int = _MIN_STEAL_BYTES,
    ) -> None:
        self.item = item
        self.settings = settings
        self.global_limiter = global_limiter
        self.item_limiter = AsyncTokenBucket(
            item.speed_limit_kbps * 1024 if (item.speed_limiter_enabled and item.speed_limit_kbps > 0) else 0.0
        )
        self.on_progress = on_progress
        self.min_steal_bytes = max(32 * 1024, min_steal_bytes)

        self.pause_event = asyncio.Event()
        self.cancel_event = asyncio.Event()
        self._stop_event = asyncio.Event()  # set when either pause or cancel is requested
        self._seg_lock = asyncio.Lock()
        self._next_seg_index = 0
        self._recent_bytes: list[tuple[float, int]] = []
        self._start_time = 0.0
        self._start_bytes = 0
        self._fatal_error: str = ""

    def request_pause(self) -> None:
        self.pause_event.set()
        self._stop_event.set()

    def request_cancel(self) -> None:
        self.cancel_event.set()
        self._stop_event.set()

    def update_speed_limit(self, enabled: bool, kbps: int) -> None:
        self.item.speed_limiter_enabled = enabled
        self.item.speed_limit_kbps = max(0, int(kbps))
        rate = (kbps * 1024.0) if (enabled and kbps > 0) else 0.0
        self.item_limiter.set_rate(rate)

    def _temp_dir(self) -> Path:
        if self.item.temp_dir:
            d = Path(self.item.temp_dir)
        else:
            d = Path(self.settings.temp_dir) / self.item.id
            self.item.temp_dir = str(d)
        d.mkdir(parents=True, exist_ok=True)
        return d

    def _part_path(self, seg_index: int) -> Path:
        return self._temp_dir() / f"seg_{seg_index:04d}.part"

    def _reconcile_segments_with_disk(self) -> None:
        temp_dir = self._temp_dir()
        for seg in self.item.segments:
            p = temp_dir / f"seg_{seg.index:04d}.part"
            if not p.exists():
                seg.downloaded_bytes = 0
                if seg.status == "downloading":
                    seg.status = "pending"
                continue
            size = p.stat().st_size
            if seg.end_byte >= 0 and size > seg.total_bytes:
                with open(p, "r+b") as fh:
                    fh.truncate(seg.total_bytes)
                size = seg.total_bytes
            seg.downloaded_bytes = size
            if seg.end_byte >= 0 and seg.is_complete:
                seg.status = "completed"
            elif seg.status == "downloading":
                seg.status = "paused"

        if self.item.segments:
            self._next_seg_index = max(s.index for s in self.item.segments) + 1
        else:
            self._next_seg_index = 0
        self.item.downloaded_size = sum(s.downloaded_bytes for s in self.item.segments)

    async def _emit_progress(self, force: bool = False) -> None:
        now = time.monotonic()
        cutoff = now - 2.0
        self._recent_bytes = [(t, b) for (t, b) in self._recent_bytes if t >= cutoff]
        recent_sum = sum(b for _, b in self._recent_bytes)
        span = max(0.25, now - self._recent_bytes[0][0]) if self._recent_bytes else 1.0
        speed = recent_sum / span if self._recent_bytes else 0.0

        self.item.downloaded_size = sum(s.downloaded_bytes for s in self.item.segments)
        self.item.speed_bps = speed
        elapsed_total = max(0.1, now - self._start_time) if self._start_time else 1.0
        self.item.avg_speed_bps = max(0.0, (self.item.downloaded_size - self._start_bytes) / elapsed_total)
        if self.item.total_size > 0 and speed > 1.0:
            rem = max(0, self.item.total_size - self.item.downloaded_size)
            self.item.eta_seconds = rem / speed
        else:
            self.item.eta_seconds = -1.0

        if self.on_progress:
            res = self.on_progress(self.item)
            if asyncio.iscoroutine(res):
                await res

    async def _acquire_next_segment(self) -> SegmentState | None:
        async with self._seg_lock:
            if self._stop_event.is_set():
                return None

            # 1. Pick any incomplete non-active segment
            for seg in self.item.segments:
                if seg.status in ("pending", "paused", "error") and not seg.is_complete:
                    seg.status = "downloading"
                    seg.error = ""
                    return seg

            # 2. Dynamic work-stealing: split largest active segment
            if not self.item.resumable or self.item.total_size <= 0:
                return None

            best_seg: SegmentState | None = None
            best_rem = 0
            for seg in self.item.segments:
                if seg.status == "downloading" and seg.end_byte >= 0:
                    rem = seg.end_byte - seg.current_offset + 1
                    if rem > best_rem:
                        best_rem = rem
                        best_seg = seg

            if best_seg is not None and best_rem >= self.min_steal_bytes:
                cur_pos = best_seg.current_offset
                split_byte = cur_pos + (best_rem // 2)
                if cur_pos < split_byte <= best_seg.end_byte:
                    old_end = best_seg.end_byte
                    best_seg.end_byte = split_byte - 1
                    new_seg = SegmentState(
                        index=self._next_seg_index,
                        start_byte=split_byte,
                        end_byte=old_end,
                        downloaded_bytes=0,
                        status="downloading",
                    )
                    self._next_seg_index += 1
                    self.item.segments.append(new_seg)
                    return new_seg

            return None

    async def _download_segment(
        self,
        session: aiohttp.ClientSession,
        seg: SegmentState,
    ) -> None:
        part_path = self._part_path(seg.index)
        max_retries = max(0, self.settings.max_retries)
        attempt = 0

        while not self._stop_event.is_set():
            async with self._seg_lock:
                if seg.end_byte >= 0 and seg.is_complete:
                    seg.status = "completed"
                    return
                offset = seg.current_offset
                end_byte = seg.end_byte

            req_headers = _build_headers(self.settings, self.item.headers)
            use_range = self.item.resumable and self.item.total_size > 0 and end_byte >= 0
            if use_range:
                req_headers["Range"] = f"bytes={offset}-{end_byte}"

            target_url = self.item.final_url or self.item.url
            proxy_kw = _proxy_kwargs(self.settings)

            try:
                async with session.get(
                    target_url, headers=req_headers, allow_redirects=True, **proxy_kw
                ) as resp:
                    if resp.status >= 400:
                        # If a redirected CDN URL (e.g. Dropbox /cd/0/get/ token) expired/403'd, retry base URL once
                        if resp.status in (401, 403, 410) and self.item.final_url and self.item.final_url != self.item.url:
                            get_app_logger().warning(
                                "direct_dl retry_original_url status=%s final=%s url=%s",
                                resp.status,
                                self.item.final_url[:80],
                                self.item.url[:80],
                            )
                            self.item.final_url = ""
                            attempt += 1
                            if attempt <= max_retries:
                                continue
                        # If cross-origin Referer triggered hotlink 403, retry once without Referer
                        if resp.status in (401, 403) and any(k.lower() == "referer" for k in (self.item.headers or {})):
                            self.item.headers = {k: v for k, v in self.item.headers.items() if k.lower() != "referer"}
                            attempt += 1
                            if attempt <= max_retries:
                                continue
                        if resp.status in (400, 401, 403, 404, 405, 410, 416):
                            self._fatal_error = f"HTTP {resp.status} ({resp.reason or 'Error'})"
                            get_app_logger().error(
                                "direct_dl error id=%s url=%s status=%s err=%s",
                                self.item.id,
                                target_url[:120],
                                resp.status,
                                self._fatal_error,
                            )
                            async with self._seg_lock:
                                seg.status = "error"
                                seg.error = self._fatal_error
                            return
                        raise aiohttp.ClientResponseError(
                            resp.request_info,
                            resp.history,
                            status=resp.status,
                            message=f"HTTP {resp.status}",
                        )

                    resp_ct = str(resp.headers.get("Content-Type") or "").lower()
                    fn_ext = Path(self.item.filename or "").suffix.lower()
                    if (
                        "text/html" in resp_ct
                        and fn_ext
                        and fn_ext not in (".html", ".htm", ".php", ".asp", ".aspx", ".jsp")
                    ):
                        self._fatal_error = (
                            f"Server returned an HTML page instead of '{fn_ext}' "
                            "(session cookie or link token may have expired). Reload page and retry."
                        )
                        seg.status = "error"
                        seg.error = self._fatal_error
                        return

                    if use_range and resp.status == 200:
                        if offset == 0 and len(self.item.segments) == 1:
                            # Fallback cleanly to single-stream download
                            self.item.resumable = False
                            cl = resp.headers.get("Content-Length")
                            if cl and cl.isdigit():
                                self.item.total_size = int(cl)
                                seg.end_byte = self.item.total_size - 1
                            else:
                                self.item.total_size = -1
                                seg.end_byte = -1
                        else:
                            # Server rejected Range during segmented/resumed fetch -> abort cleanly without corrupting file
                            self._fatal_error = (
                                f"Server ignored Range header (HTTP 200) at byte offset {offset}."
                            )
                            seg.status = "error"
                            seg.error = self._fatal_error
                            return

                    mode = "r+b" if (part_path.exists() and offset > seg.start_byte) else "wb"
                    with open(part_path, mode) as fh:
                        if mode == "r+b":
                            fh.seek(seg.downloaded_bytes)

                        last_sample = time.monotonic()
                        seg_bytes_window = 0
                        read_size = 131072 if (
                            self.global_limiter.rate_bps <= 0 and self.item_limiter.rate_bps <= 0
                        ) else 32768

                        async for chunk in resp.content.iter_chunked(read_size):
                            if self._stop_event.is_set():
                                break
                            if not chunk:
                                continue

                            # Throttle cleanly in small chunks
                            ok = await self.global_limiter.acquire(len(chunk), self._stop_event)
                            if not ok:
                                break
                            ok = await self.item_limiter.acquire(len(chunk), self._stop_event)
                            if not ok:
                                break

                            reached_end = False
                            async with self._seg_lock:
                                if seg.end_byte >= 0:
                                    allowed = seg.end_byte - seg.current_offset + 1
                                    if allowed <= 0:
                                        seg.status = "completed"
                                        reached_end = True
                                        to_write = b""
                                    else:
                                        to_write = chunk[:allowed]
                                else:
                                    to_write = chunk

                                if to_write:
                                    fh.write(to_write)
                                    seg.downloaded_bytes += len(to_write)
                                    now = time.monotonic()
                                    self._recent_bytes.append((now, len(to_write)))
                                    seg_bytes_window += len(to_write)
                                    if now - last_sample >= 0.2:
                                        seg.speed_bps = seg_bytes_window / max(0.05, now - last_sample)
                                        seg_bytes_window = 0
                                        last_sample = now

                                if seg.end_byte >= 0 and seg.is_complete:
                                    seg.status = "completed"
                                    reached_end = True

                            if reached_end:
                                break

                        fh.flush()

                # Sync exact size on disk
                if part_path.exists():
                    async with self._seg_lock:
                        seg.downloaded_bytes = part_path.stat().st_size

                if self._stop_event.is_set():
                    async with self._seg_lock:
                        if not seg.is_complete:
                            seg.status = "paused" if self.pause_event.is_set() else "cancelled"
                    return

                async with self._seg_lock:
                    if seg.end_byte < 0:
                        seg.status = "completed"
                        self.item.total_size = seg.downloaded_bytes
                        if seg.downloaded_bytes > 0:
                            seg.end_byte = seg.start_byte + seg.downloaded_bytes - 1
                        return
                    if seg.is_complete:
                        seg.status = "completed"
                        return

                # Premature EOF before segment completed -> retry
                raise aiohttp.ClientPayloadError("Premature stream termination before segment end")

            except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
                if self._stop_event.is_set():
                    async with self._seg_lock:
                        if not seg.is_complete:
                            seg.status = "paused" if self.pause_event.is_set() else "cancelled"
                    return

                attempt += 1
                self.item.retry_count += 1
                if attempt > max_retries:
                    async with self._seg_lock:
                        seg.status = "error"
                        seg.error = str(exc)
                    self._fatal_error = str(exc)
                    return

                delay = self.settings.retry_delay_seconds * (2 ** (attempt - 1))
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=delay)
                    async with self._seg_lock:
                        if not seg.is_complete:
                            seg.status = "paused" if self.pause_event.is_set() else "cancelled"
                    return
                except asyncio.TimeoutError:
                    pass

    async def _worker_loop(self, session: aiohttp.ClientSession) -> None:
        while not self._stop_event.is_set():
            seg = await self._acquire_next_segment()
            if seg is None:
                return
            await self._download_segment(session, seg)
            if self._fatal_error:
                return

    def _merge_parts_sync(self, dest_path: Path) -> int:
        temp_dir = self._temp_dir()
        ordered = sorted(self.item.segments, key=lambda s: s.start_byte)
        tmp_out = dest_path.with_name(f".{dest_path.name}.{self.item.id[:8]}.idm_tmp")
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        total_written = 0
        with open(tmp_out, "wb") as out_fh:
            for seg in ordered:
                part_path = temp_dir / f"seg_{seg.index:04d}.part"
                if not part_path.exists():
                    if seg.downloaded_bytes == 0 and seg.total_bytes == 0:
                        continue
                    raise FileNotFoundError(f"Missing segment part file: {part_path}")
                with open(part_path, "rb") as in_fh:
                    while True:
                        buf = in_fh.read(1024 * 1024)
                        if not buf:
                            break
                        out_fh.write(buf)
                        total_written += len(buf)
            out_fh.flush()
            os.fsync(out_fh.fileno())
        os.replace(tmp_out, dest_path)
        shutil.rmtree(temp_dir, ignore_errors=True)
        return total_written

    async def run(self) -> DownloadItem:
        """Runs or resumes the download task until completion, pause, cancel, or error."""
        self.item.status = DownloadStatus.CONNECTING.value
        self.item.error_message = ""
        await self._emit_progress(force=True)

        timeout = aiohttp.ClientTimeout(
            total=None,
            connect=self.settings.timeout_seconds,
            sock_read=self.settings.timeout_seconds,
        )
        connector = aiohttp.TCPConnector(
            limit=max(64, self.item.connections * 4),
            ttl_dns_cache=300,
        )
        async with aiohttp.ClientSession(
            connector=connector,
            timeout=timeout,
            read_bufsize=262144,
            trust_env=(self.settings.proxy_mode == "system"),
        ) as session:
            # Probe URL if we don't yet have segment layout or final URL
            if not self.item.segments or not self.item.final_url:
                probe = await probe_url(
                    self.item.url,
                    self.settings,
                    extra_headers=self.item.headers,
                    suggested_name=self.item.filename or None,
                    session=session,
                )
                self.item.final_url = probe.final_url
                if not self.item.filename:
                    self.item.filename = probe.filename
                if not self.item.mime_type:
                    self.item.mime_type = probe.mime_type

                if (
                    self.item.segments
                    and self.item.total_size > 0
                    and probe.total_size > 0
                    and probe.total_size != self.item.total_size
                ):
                    self.item.status = DownloadStatus.ERROR.value
                    self.item.error_message = (
                        f"Refreshed URL file size ({probe.total_size}) differs from partial download ({self.item.total_size})."
                    )
                    await self._emit_progress(force=True)
                    return self.item

                self.item.total_size = probe.total_size
                self.item.resumable = probe.resumable
                if not self.item.segments:
                    conns = min(self.item.connections, self.settings.max_connections_per_download)
                    self.item.connections = max(1, conns)
                    self.item.segments = build_initial_segments(
                        self.item.total_size,
                        self.item.connections,
                        self.item.resumable,
                        min_split_bytes=self.settings.min_split_size_kb * 1024,
                    )

            self._reconcile_segments_with_disk()
            self._start_time = time.monotonic()
            self._start_bytes = self.item.downloaded_size
            self.item.status = DownloadStatus.DOWNLOADING.value
            await self._emit_progress(force=True)

            worker_count = (
                max(1, min(self.item.connections, self.settings.max_connections_per_download))
                if (self.item.resumable and self.item.total_size > 0)
                else 1
            )

            workers = [asyncio.create_task(self._worker_loop(session)) for _ in range(worker_count)]

            async def ticker() -> None:
                while not all(w.done() for w in workers):
                    await asyncio.sleep(0.08)
                    await self._emit_progress()

            ticker_task = asyncio.create_task(ticker())
            try:
                await asyncio.gather(*workers)
            finally:
                if not ticker_task.done():
                    ticker_task.cancel()
                    try:
                        await ticker_task
                    except asyncio.CancelledError:
                        pass

        # Post-run resolution
        self.item.downloaded_size = sum(s.downloaded_bytes for s in self.item.segments)
        self.item.speed_bps = 0.0
        self.item.eta_seconds = -1.0

        if self.cancel_event.is_set():
            self.item.status = DownloadStatus.CANCELLED.value
            shutil.rmtree(self._temp_dir(), ignore_errors=True)
            await self._emit_progress(force=True)
            return self.item

        if self.pause_event.is_set():
            self.item.status = DownloadStatus.PAUSED.value
            for seg in self.item.segments:
                if seg.status == "downloading":
                    seg.status = "paused"
            await self._emit_progress(force=True)
            return self.item

        if self._fatal_error:
            self.item.status = DownloadStatus.ERROR.value
            self.item.error_message = self._fatal_error
            await self._emit_progress(force=True)
            return self.item

        if not verify_segments_contiguous(self.item.segments, self.item.total_size):
            self.item.status = DownloadStatus.ERROR.value
            self.item.error_message = "Segment integrity check failed (incomplete or non-contiguous byte ranges)."
            await self._emit_progress(force=True)
            return self.item

        # Merge segments atomically
        if self.settings.duplicate_action == "skip":
            existing_target = Path(self.item.save_dir) / self.item.filename
            if existing_target.exists():
                shutil.rmtree(self._temp_dir(), ignore_errors=True)
                self.item.status = DownloadStatus.COMPLETED.value
                self.item.description = (
                    (self.item.description + " | " if self.item.description else "")
                    + "Skipped (already exists)"
                )
                self.item.completed_at = time.time()
                await self._emit_progress(force=True)
                return self.item

        self.item.status = DownloadStatus.MERGING.value
        await self._emit_progress(force=True)
        dest_path = resolve_target_path(
            self.item.save_dir,
            self.item.filename,
            duplicate_action=self.settings.duplicate_action,
        )
        self.item.filename = dest_path.name
        written = await asyncio.to_thread(self._merge_parts_sync, dest_path)
        latest_dir = Path(self.item.save_dir)
        if (latest_dir != dest_path.parent or self.item.filename != dest_path.name) and dest_path.exists():
            final_dest = resolve_target_path(
                latest_dir,
                self.item.filename,
                duplicate_action=self.settings.duplicate_action,
            )
            if final_dest != dest_path:
                final_dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(dest_path), str(final_dest))
                dest_path = final_dest
                self.item.filename = dest_path.name
                self.item.save_dir = str(dest_path.parent)
        self.item.downloaded_size = written
        if self.item.total_size < 0:
            self.item.total_size = written
        self.item.status = DownloadStatus.COMPLETED.value
        self.item.completed_at = time.time()
        await self._emit_progress(force=True)
        return self.item
