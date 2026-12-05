"""Queue manager, task orchestrator, scheduler, and completion action handler."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime
import os
from pathlib import Path
import shutil
import subprocess
import time
from typing import Callable

from .engine import DynamicDownloadTask, ProgressCallback
from .media_engine import DASHDownloadTask, HLSDownloadTask, YtdlpDownloadTask
from .models import (
    AppSettings,
    CompletionAction,
    DownloadItem,
    DownloadStatus,
    MediaType,
    QueueConfig,
)
from .speed_limiter import AsyncTokenBucket
from .storage import Database
from .utils import clean_subprocess_env, resolve_target_path

ActiveTaskType = DynamicDownloadTask | HLSDownloadTask | DASHDownloadTask | YtdlpDownloadTask
CompletionExecutor = Callable[[str, DownloadItem | None, AppSettings], None]


def default_completion_executor(action: str, item: DownloadItem | None, settings: AppSettings) -> None:
    """Executes post-download or post-queue actions safely on Windows."""
    if action == CompletionAction.NONE.value:
        return
    if action == CompletionAction.OPEN_FILE.value and item is not None:
        target = item.target_path
        if target.exists() and os.name == "nt":
            os.startfile(str(target))  # type: ignore[attr-defined]
        return
    if action == CompletionAction.OPEN_FOLDER.value and item is not None:
        target = item.target_path
        if os.name == "nt":
            if target.exists():
                subprocess.Popen(["explorer", "/select,", str(target)], env=clean_subprocess_env())
            elif Path(item.save_dir).exists():
                os.startfile(item.save_dir)  # type: ignore[attr-defined]
        return
    if action == CompletionAction.RUN_AV_SCAN.value and item is not None:
        scanner = Path(settings.av_scanner_path)
        target = item.target_path
        if scanner.exists() and target.exists():
            args = [
                a.replace("{file}", str(target))
                for a in settings.av_scanner_args.split()
            ]
            creationflags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
            subprocess.Popen(
                [str(scanner), *args],
                creationflags=creationflags,
                env=clean_subprocess_env(),
            )
        return
    if action == CompletionAction.SLEEP.value and os.name == "nt":
        subprocess.Popen(["rundll32.exe", "powrprof.dll,SetSuspendState", "0,1,0"])
        return
    if action == CompletionAction.SHUTDOWN.value and os.name == "nt":
        subprocess.Popen(["shutdown", "/s", "/t", "30"])


class DownloadCoordinator:
    """
    Coordinates all active downloads, queue concurrency limits, global speed limiter,
    and periodic scheduled queue start/stop checks.
    """

    def __init__(
        self,
        db: Database,
        on_item_update: ProgressCallback | None = None,
        on_queue_update: Callable[[QueueConfig], None] | None = None,
        completion_executor: CompletionExecutor = default_completion_executor,
    ) -> None:
        self.db = db
        self.settings: AppSettings = db.get_settings()
        self.on_item_update = on_item_update
        self.on_queue_update = on_queue_update
        self.completion_executor = completion_executor

        rate = (
            self.settings.global_speed_limit_kbps * 1024.0
            if (self.settings.global_speed_limit_enabled and self.settings.global_speed_limit_kbps > 0)
            else 0.0
        )
        self.global_limiter = AsyncTokenBucket(rate)

        self._active_tasks: dict[str, ActiveTaskType] = {}
        self._asyncio_tasks: dict[str, asyncio.Task] = {}
        self._running_queues: set[str] = set()
        self._last_schedule_trigger: dict[str, str] = {}
        self._scheduler_task: asyncio.Task | None = None
        self._closed = False

    def reload_settings(self, settings: AppSettings) -> None:
        self.settings = settings
        self.db.save_settings(settings)
        self.set_global_speed_limit(
            settings.global_speed_limit_enabled,
            settings.global_speed_limit_kbps,
        )

    def set_global_speed_limit(self, enabled: bool, kbps: int) -> None:
        self.settings.global_speed_limit_enabled = enabled
        self.settings.global_speed_limit_kbps = max(0, int(kbps))
        self.db.save_settings(self.settings)
        self.global_limiter.set_rate((kbps * 1024.0) if (enabled and kbps > 0) else 0.0)

    def set_item_speed_limit(self, download_id: str, enabled: bool, kbps: int) -> None:
        task = self._active_tasks.get(download_id)
        if task:
            task.update_speed_limit(enabled, kbps)
        item = self.db.get_download(download_id)
        if item:
            item.speed_limiter_enabled = enabled
            item.speed_limit_kbps = max(0, int(kbps))
            self.db.upsert_download(item)

    def active_count(self) -> int:
        return len(self._asyncio_tasks)

    def is_active(self, download_id: str) -> bool:
        t = self._asyncio_tasks.get(download_id)
        return t is not None and not t.done()

    def is_queue_running(self, queue_id: str) -> bool:
        return queue_id in self._running_queues

    async def start_scheduler_loop(self) -> None:
        if self._scheduler_task and not self._scheduler_task.done():
            return
        self._scheduler_task = asyncio.create_task(self._scheduler_loop())

    async def shutdown(self) -> None:
        self._closed = True
        if self._scheduler_task and not self._scheduler_task.done():
            self._scheduler_task.cancel()
            try:
                await self._scheduler_task
            except asyncio.CancelledError:
                pass
        await self.pause_all()

    async def _scheduler_loop(self) -> None:
        while not self._closed:
            try:
                await self.evaluate_schedules(datetime.now())
            except Exception:
                pass
            await asyncio.sleep(10.0)

    async def evaluate_schedules(self, now: datetime) -> None:
        """Checks all queues for scheduled start/stop windows."""
        hm = now.strftime("%H:%M")
        day_key = now.strftime("%Y-%m-%d %H:%M")
        weekday = now.weekday()

        for q in self.db.list_queues():
            if not q.schedule_enabled:
                continue
            if weekday not in q.days_of_week:
                continue

            if hm == q.start_time and self._last_schedule_trigger.get(f"start:{q.id}") != day_key:
                self._last_schedule_trigger[f"start:{q.id}"] = day_key
                await self.start_queue(q.id)

            if q.stop_enabled and hm == q.stop_time and self._last_schedule_trigger.get(f"stop:{q.id}") != day_key:
                self._last_schedule_trigger[f"stop:{q.id}"] = day_key
                await self.stop_queue(q.id)

    def _create_task_runner(self, item: DownloadItem) -> ActiveTaskType:
        state = {"last_db": 0.0, "last_ui": 0.0, "status": item.status}

        async def handle_progress(updated: DownloadItem) -> None:
            if state["status"] == DownloadStatus.COMPLETED.value and updated.status != DownloadStatus.COMPLETED.value:
                return
            now = time.monotonic()
            status_changed = updated.status != state["status"]
            if status_changed:
                state["status"] = updated.status

            # Throttle synchronous SQLite commits to <= 1/sec (always flush on status changes)
            if status_changed or (now - state["last_db"]) >= 1.0:
                state["last_db"] = now
                self.db.upsert_download(updated)

            # Throttle UI emissions to ~20 Hz max and deliver a clean snapshot across threads
            if status_changed or (now - state["last_ui"]) >= 0.05:
                state["last_ui"] = now
                if self.on_item_update:
                    snap = replace(updated, segments=[replace(s) for s in updated.segments])
                    res = self.on_item_update(snap)
                    if asyncio.iscoroutine(res):
                        await res

        if item.media_type == MediaType.HLS.value:
            return HLSDownloadTask(item, self.settings, self.global_limiter, on_progress=handle_progress)
        if item.media_type == MediaType.DASH.value:
            return DASHDownloadTask(item, self.settings, self.global_limiter, on_progress=handle_progress)
        if item.media_type == MediaType.YTDLP.value:
            return YtdlpDownloadTask(item, self.settings, on_progress=handle_progress)
        return DynamicDownloadTask(item, self.settings, self.global_limiter, on_progress=handle_progress)

    async def update_item_destination(
        self,
        download_id: str,
        filename: str,
        save_dir: str,
        category_id: str,
        queue_id: str,
        description: str,
    ) -> DownloadItem | None:
        """Update target filename/folder/category/queue for an active, paused, or completed pre-download."""
        runner = self._active_tasks.get(download_id)
        item = runner.item if runner else self.db.get_download(download_id)
        if not item:
            return None

        old_path = item.target_path
        item.filename = filename
        item.save_dir = save_dir
        item.category_id = category_id
        item.queue_id = queue_id
        item.description = description

        if item.status == DownloadStatus.COMPLETED.value and old_path.exists():
            new_target = resolve_target_path(save_dir, filename, self.settings.duplicate_action)
            if new_target != old_path:
                new_target.parent.mkdir(parents=True, exist_ok=True)
                try:
                    shutil.move(str(old_path), str(new_target))
                    item.filename = new_target.name
                    item.save_dir = str(new_target.parent)
                except OSError:
                    pass

        self.db.upsert_download(item)
        if self.on_item_update:
            res = self.on_item_update(item)
            if asyncio.iscoroutine(res):
                await res
        return item

    async def start_download(self, download_id: str) -> bool:
        if self.is_active(download_id):
            return False
        item = self.db.get_download(download_id)
        if not item:
            return False
        if item.status == DownloadStatus.COMPLETED.value:
            return False

        runner = self._create_task_runner(item)
        self._active_tasks[download_id] = runner

        async def _run_and_cleanup() -> None:
            queue_id = item.queue_id
            try:
                finished = await runner.run()
                self.db.upsert_download(finished)
                if finished.status == DownloadStatus.COMPLETED.value:
                    self.completion_executor(finished.completion_action, finished, self.settings)
                    if self.settings.av_scan_enabled and finished.completion_action != CompletionAction.RUN_AV_SCAN.value:
                        self.completion_executor(CompletionAction.RUN_AV_SCAN.value, finished, self.settings)
            finally:
                self._active_tasks.pop(download_id, None)
                self._asyncio_tasks.pop(download_id, None)
                if queue_id in self._running_queues:
                    await self._fill_queue_slots(queue_id)

        self._asyncio_tasks[download_id] = asyncio.create_task(_run_and_cleanup())
        return True

    async def pause_download(self, download_id: str) -> None:
        runner = self._active_tasks.get(download_id)
        t = self._asyncio_tasks.get(download_id)
        if runner:
            runner.request_pause()
        if t:
            try:
                await t
            except Exception:
                pass
        else:
            item = self.db.get_download(download_id)
            if item and item.status in (DownloadStatus.QUEUED.value, DownloadStatus.DOWNLOADING.value):
                item.status = DownloadStatus.PAUSED.value
                self.db.upsert_download(item)
                if self.on_item_update:
                    res = self.on_item_update(item)
                    if asyncio.iscoroutine(res):
                        await res

    async def cancel_download(self, download_id: str) -> None:
        runner = self._active_tasks.get(download_id)
        t = self._asyncio_tasks.get(download_id)
        if runner:
            runner.request_cancel()
        if t:
            try:
                await t
            except Exception:
                pass

    async def pause_all(self) -> None:
        self._running_queues.clear()
        for qid in list(self._active_tasks.keys()):
            runner = self._active_tasks.get(qid)
            if runner:
                runner.request_pause()
        tasks = list(self._asyncio_tasks.values())
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def start_queue(self, queue_id: str) -> None:
        q = self.db.get_queue(queue_id)
        if not q:
            return
        self._running_queues.add(queue_id)
        q.is_running = True
        self.db.upsert_queue(q)
        if self.on_queue_update:
            self.on_queue_update(q)
        await self._fill_queue_slots(queue_id)

    async def stop_queue(self, queue_id: str) -> None:
        self._running_queues.discard(queue_id)
        q = self.db.get_queue(queue_id)
        if q:
            q.is_running = False
            self.db.upsert_queue(q)
            if self.on_queue_update:
                self.on_queue_update(q)

        to_pause = [
            d.id for d in self.db.list_downloads()
            if d.queue_id == queue_id and self.is_active(d.id)
        ]
        await asyncio.gather(*(self.pause_download(did) for did in to_pause))

    async def _fill_queue_slots(self, queue_id: str) -> None:
        if queue_id not in self._running_queues:
            return
        q = self.db.get_queue(queue_id)
        if not q:
            return

        downloads = [d for d in self.db.list_downloads() if d.queue_id == queue_id]
        active_in_queue = sum(1 for d in downloads if self.is_active(d.id))
        slots = max(0, q.max_concurrent - active_in_queue)

        candidates = [
            d for d in reversed(downloads)  # FIFO order (oldest first)
            if d.status in (DownloadStatus.QUEUED.value, DownloadStatus.PAUSED.value)
            and not self.is_active(d.id)
        ]

        started_any = False
        for d in candidates[:slots]:
            if await self.start_download(d.id):
                started_any = True

        # Check if queue finished completely
        still_active = any(self.is_active(d.id) for d in downloads) or started_any
        remaining_pending = any(
            d.status in (DownloadStatus.QUEUED.value, DownloadStatus.PAUSED.value)
            for d in downloads
        )
        if not still_active and not remaining_pending:
            self._running_queues.discard(queue_id)
            q.is_running = False
            self.db.upsert_queue(q)
            if self.on_queue_update:
                self.on_queue_update(q)
            if q.completion_action != CompletionAction.NONE.value:
                self.completion_executor(q.completion_action, None, self.settings)
