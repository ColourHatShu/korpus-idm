"""Thread-safe bridge connecting the Qt GUI main thread to the background asyncio engine, scheduler, and IPC."""

from __future__ import annotations

import asyncio
from concurrent.futures import Future
from pathlib import Path
import threading
import time
from typing import Any

from PySide6.QtCore import QObject, Signal

from ..engine import ProbeResult, probe_url
from ..grabber import SiteGrabber
from ..ipc import IPCServer
from ..media_engine import probe_ytdlp, store_session_cookies
from ..models import AppSettings, DownloadItem, DownloadStatus, MediaType, QueueConfig
from ..scheduler import DownloadCoordinator
from ..storage import Database
from ..utils import get_app_logger, infer_filename, match_category


class AppController(QObject):
    """Owns the background asyncio loop and emits Qt signals for all state updates."""

    download_updated = Signal(object)  # DownloadItem
    download_added = Signal(object)  # DownloadItem
    download_removed = Signal(str)  # download_id
    download_completed = Signal(object)  # DownloadItem
    download_errored = Signal(object)  # DownloadItem
    queue_updated = Signal(object)  # QueueConfig
    settings_changed = Signal(object)  # AppSettings
    ipc_incoming_download = Signal(object)  # dict payload from browser extension
    ipc_incoming_batch = Signal(object)  # dict payload from browser extension
    probe_finished = Signal(str, object, str)  # request_id, ProbeResult | None, error_msg

    def __init__(
        self,
        db: Database | None = None,
        data_root: Path | None = None,
        enable_ipc: bool = True,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self.db = db or Database()
        self.data_root = data_root
        self.enable_ipc = enable_ipc
        self.db.reset_active_statuses_on_startup()

        self.coordinator = DownloadCoordinator(
            self.db,
            on_item_update=self._on_engine_item_update,
            on_queue_update=self._on_engine_queue_update,
        )
        self._ipc_server: IPCServer | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._video_probe_cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self.pre_downloading_ids: set[str] = set()
        self._ready_event = threading.Event()
        self._thread = threading.Thread(target=self._run_loop, name="NexusDM-AsyncEngine", daemon=True)
        self._thread.start()
        self._ready_event.wait(timeout=5.0)

    def _run_loop(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        loop.run_until_complete(self._async_startup())
        self._ready_event.set()
        try:
            loop.run_forever()
        finally:
            pending = asyncio.all_tasks(loop)
            for t in pending:
                t.cancel()
            if pending:
                loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            loop.close()

    async def _async_startup(self) -> None:
        await self.coordinator.start_scheduler_loop()
        if self.enable_ipc:
            self._ipc_server = IPCServer(
                on_add_download=self._handle_ipc_add,
                on_add_batch=self._handle_ipc_batch,
                on_get_status=self._handle_ipc_status,
                on_probe_video=self._handle_ipc_probe_video,
                port=self.coordinator.settings.ipc_port,
                data_root=self.data_root,
            )
            await self._ipc_server.start()

    def _run_coro(self, coro) -> Future:
        if not self._loop or self._loop.is_closed():
            raise RuntimeError("Background engine loop is not running.")
        return asyncio.run_coroutine_threadsafe(coro, self._loop)

    def _on_engine_item_update(self, item: DownloadItem) -> None:
        self.download_updated.emit(item)
        if item.status == DownloadStatus.COMPLETED.value:
            self.download_completed.emit(item)
        elif item.status == DownloadStatus.ERROR.value:
            self.download_errored.emit(item)

    def _on_engine_queue_update(self, queue: QueueConfig) -> None:
        self.queue_updated.emit(queue)

    async def _handle_ipc_add(self, payload: dict[str, Any]) -> dict[str, Any]:
        cookie_data = str(payload.get("cookieData") or "")
        url = str(payload.get("url") or "").strip()
        if cookie_data and url:
            store_session_cookies(url, cookie_data)

        if payload.get("checkReachable") and not payload.get("useYtdlp") and url:
            req_headers: dict[str, str] = {}
            if payload.get("referer"):
                req_headers["Referer"] = str(payload["referer"])
            if payload.get("userAgent"):
                req_headers["User-Agent"] = str(payload["userAgent"])
            if payload.get("cookies"):
                req_headers["Cookie"] = str(payload["cookies"])

            suggested_name = str(payload.get("filename") or "")
            ext = Path(suggested_name or url.split("?", 1)[0].split("#", 1)[0]).suffix.lower()
            is_binary_ext = bool(ext and ext not in (".html", ".htm", ".php", ".asp", ".aspx", ".jsp"))
            candidates = [url]
            orig = str(payload.get("originalUrl") or "").strip()
            if orig and orig != url:
                candidates.append(orig)

            accepted_url = ""
            last_status: int | str = 0
            last_ct = ""
            for cand in candidates:
                try:
                    probe = await asyncio.wait_for(
                        probe_url(cand, self.settings, extra_headers=req_headers, suggested_name=suggested_name or None),
                        timeout=5.0,
                    )
                    last_status = probe.status_code
                    last_ct = (probe.mime_type or "").lower()
                    if 200 <= probe.status_code < 400 and not (is_binary_ext and "text/html" in last_ct):
                        accepted_url = cand
                        break
                except Exception as exc:
                    last_status = str(exc)

            if not accepted_url:
                get_app_logger().info(
                    "ipc check_reachable fallback_to_browser url=%s status=%s ct=%s",
                    url[:120],
                    last_status,
                    last_ct,
                )
                return {
                    "received": False,
                    "accepted": False,
                    "fallbackToBrowser": True,
                    "reason": f"HTTP {last_status}",
                }
            if accepted_url != url:
                payload = {**payload, "url": accepted_url}

        self.ipc_incoming_download.emit(payload)
        return {"received": True, "accepted": True}

    async def _handle_ipc_batch(self, payload: dict[str, Any]) -> dict[str, Any]:
        self.ipc_incoming_batch.emit(payload)
        return {"received": True}

    async def _handle_ipc_probe_video(self, payload: dict[str, Any]) -> dict[str, Any]:
        url = str(payload.get("url", "")).strip()
        if not url:
            return {"title": "", "formats": []}
        cookie_data = str(payload.get("cookieData") or "")
        if cookie_data:
            store_session_cookies(url, cookie_data)
        cached = self._video_probe_cache.get(url)
        now = time.monotonic()
        if cached and (now - cached[0]) < 300.0 and cached[1].get("formats"):
            return cached[1]
        headers = dict(payload.get("headers") or {})
        info = await probe_ytdlp(url, headers=headers or None, cookie_data=cookie_data)
        if info.get("formats"):
            self._video_probe_cache[url] = (now, info)
        return info

    async def _handle_ipc_status(self) -> dict[str, Any]:
        items = self.db.list_downloads()
        total_speed = sum(d.speed_bps for d in items if d.status == DownloadStatus.DOWNLOADING.value)
        return {
            "activeCount": self.coordinator.active_count(),
            "totalDownloads": len(items),
            "totalSpeedBps": total_speed,
            "globalSpeedLimitEnabled": self.coordinator.settings.global_speed_limit_enabled,
            "globalSpeedLimitKbps": self.coordinator.settings.global_speed_limit_kbps,
        }

    @property
    def settings(self) -> AppSettings:
        return self.coordinator.settings

    def ipc_port(self) -> int | None:
        return self._ipc_server.actual_port if self._ipc_server else None

    def save_settings(self, settings: AppSettings) -> None:
        self.coordinator.reload_settings(settings)
        self.settings_changed.emit(settings)

    def set_global_speed_limit(self, enabled: bool, kbps: int) -> None:
        if self._loop and not self._loop.is_closed():
            self._loop.call_soon_threadsafe(
                self.coordinator.set_global_speed_limit, enabled, kbps
            )
        self.settings_changed.emit(self.coordinator.settings)

    def set_item_speed_limit(self, download_id: str, enabled: bool, kbps: int) -> None:
        if self._loop and not self._loop.is_closed():
            self._loop.call_soon_threadsafe(
                self.coordinator.set_item_speed_limit, download_id, enabled, kbps
            )

    def build_download_item(
        self,
        url: str,
        filename: str = "",
        save_dir: str = "",
        category_id: str = "",
        queue_id: str = "main",
        headers: dict[str, str] | None = None,
        total_size: int = -1,
        resumable: bool = False,
        mime_type: str = "",
        media_type: str = MediaType.DIRECT.value,
        media_format_id: str = "",
        description: str = "",
        referer_page: str = "",
    ) -> DownloadItem:
        categories = self.db.list_categories()
        inferred = filename or infer_filename(url, content_type=mime_type)
        cat = None
        if category_id:
            for c in categories:
                if c.id == category_id:
                    cat = c
                    break
        if cat is None:
            cat = match_category(inferred, categories)

        chosen_cat_id = cat.id if cat else "general"
        chosen_dir = save_dir or (cat.save_dir if cat else self.settings.default_download_dir)

        item = DownloadItem(
            url=url,
            filename=inferred,
            save_dir=chosen_dir,
            category_id=chosen_cat_id,
            queue_id=queue_id or "main",
            headers=headers or {},
            total_size=total_size,
            resumable=resumable,
            connections=self.settings.max_connections_per_download,
            mime_type=mime_type,
            media_type=media_type,
            media_format_id=media_format_id,
            description=description,
            referer_page=referer_page,
        )
        return item

    def add_download(self, item: DownloadItem, start_now: bool = True) -> DownloadItem:
        self.db.upsert_download(item)
        self.download_added.emit(item)
        if start_now:
            self.start_download(item.id)
        return item

    def start_download(self, download_id: str) -> None:
        self._run_coro(self.coordinator.start_download(download_id))

    def update_item_destination(
        self,
        download_id: str,
        filename: str,
        save_dir: str,
        category_id: str,
        queue_id: str,
        description: str,
    ) -> DownloadItem | None:
        fut = self._run_coro(
            self.coordinator.update_item_destination(
                download_id,
                filename,
                save_dir,
                category_id,
                queue_id,
                description,
            )
        )
        try:
            return fut.result(timeout=3.0)
        except Exception:
            return self.db.get_download(download_id)

    def pause_download(self, download_id: str) -> None:
        self._run_coro(self.coordinator.pause_download(download_id))

    def cancel_download(self, download_id: str) -> None:
        self._run_coro(self.coordinator.cancel_download(download_id))

    def pause_all(self) -> None:
        self._run_coro(self.coordinator.pause_all())

    def delete_downloads(self, download_ids: list[str], delete_files: bool = False) -> None:
        for did in download_ids:
            if self.coordinator.is_active(did):
                try:
                    self._run_coro(self.coordinator.cancel_download(did)).result(timeout=2.5)
                except Exception:
                    pass
            item = self.db.get_download(did)
            if delete_files and item:
                target = item.target_path
                try:
                    if target.exists():
                        target.unlink()
                except OSError:
                    pass
            if item and item.temp_dir:
                import shutil
                shutil.rmtree(item.temp_dir, ignore_errors=True)
            self.db.delete_download(did)
            self.download_removed.emit(did)

    def delete_completed(self) -> list[str]:
        removed = self.db.delete_completed()
        for did in removed:
            self.download_removed.emit(did)
        return removed

    def start_queue(self, queue_id: str) -> None:
        self._run_coro(self.coordinator.start_queue(queue_id))

    def stop_queue(self, queue_id: str) -> None:
        self._run_coro(self.coordinator.stop_queue(queue_id))

    def probe_url_async(
        self,
        request_id: str,
        url: str,
        headers: dict[str, str] | None = None,
        suggested_name: str | None = None,
    ) -> None:
        async def _do() -> None:
            try:
                res = await probe_url(
                    url,
                    self.settings,
                    extra_headers=headers,
                    suggested_name=suggested_name,
                )
                self.probe_finished.emit(request_id, res, "")
            except Exception as exc:
                self.probe_finished.emit(request_id, None, str(exc))

        self._run_coro(_do())

    def probe_ytdlp_future(self, url: str, headers: dict[str, str] | None = None) -> Future:
        return self._run_coro(probe_ytdlp(url, headers=headers))

    def run_grabber_future(
        self,
        grabber: SiteGrabber,
        start_url: str,
        max_depth: int,
        domain_mode: str,
        include_extensions: list[str],
        exclude_patterns: list[str],
        on_update,
    ) -> Future:
        return self._run_coro(
            grabber.crawl(
                start_url=start_url,
                max_depth=max_depth,
                domain_mode=domain_mode,
                include_extensions=include_extensions,
                exclude_patterns=exclude_patterns,
                on_update=on_update,
            )
        )

    def shutdown(self) -> None:
        if self._loop and not self._loop.is_closed():
            async def _stop() -> None:
                if self._ipc_server:
                    await self._ipc_server.stop()
                await self.coordinator.shutdown()

            fut = self._run_coro(_stop())
            try:
                fut.result(timeout=5.0)
            except Exception:
                pass
            self._loop.call_soon_threadsafe(self._loop.stop)
            self._thread.join(timeout=3.0)
        self.db.close()
