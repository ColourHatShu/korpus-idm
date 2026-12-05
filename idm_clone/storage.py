"""SQLite persistence layer for downloads, categories, queues, grabber projects, and settings."""

from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import threading
from typing import Iterable

from .models import (
    AppSettings,
    Category,
    DownloadItem,
    DownloadStatus,
    GrabberProject,
    QueueConfig,
    default_categories,
    default_data_root,
)


class Database:
    """Thread-safe SQLite store for NexusDM state."""

    def __init__(
        self,
        db_path: str | Path | None = None,
        default_dl_dir: str | Path | None = None,
    ) -> None:
        if db_path is None:
            data_root = default_data_root()
            data_root.mkdir(parents=True, exist_ok=True)
            self.db_path = data_root / "nexusdm.db"
        else:
            self.db_path = Path(db_path)
            self.db_path.parent.mkdir(parents=True, exist_ok=True)

        self._default_dl_dir = Path(default_dl_dir) if default_dl_dir else None
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._create_tables()
            self._seed_defaults()

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except sqlite3.Error:
                pass

    def _create_tables(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS downloads (
                id TEXT PRIMARY KEY,
                created_at REAL NOT NULL,
                status TEXT NOT NULL,
                category_id TEXT NOT NULL,
                queue_id TEXT NOT NULL,
                data_json TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_downloads_created ON downloads(created_at DESC);
            CREATE INDEX IF NOT EXISTS idx_downloads_queue ON downloads(queue_id);

            CREATE TABLE IF NOT EXISTS categories (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                data_json TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS queues (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                data_json TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS grabber_projects (
                id TEXT PRIMARY KEY,
                created_at REAL NOT NULL,
                data_json TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value_json TEXT NOT NULL
            );
            """
        )
        self._conn.commit()

    def _seed_defaults(self) -> None:
        cur = self._conn.execute("SELECT COUNT(*) FROM categories")
        if cur.fetchone()[0] == 0:
            for cat in default_categories(self._default_dl_dir):
                self.upsert_category(cat)

        cur = self._conn.execute("SELECT COUNT(*) FROM queues")
        if cur.fetchone()[0] == 0:
            self.upsert_queue(
                QueueConfig(
                    id="main",
                    name="Main Download Queue",
                    max_concurrent=4,
                    is_system=True,
                )
            )
            self.upsert_queue(
                QueueConfig(
                    id="sync",
                    name="Synchronization Queue",
                    max_concurrent=2,
                    is_system=True,
                )
            )

        cur = self._conn.execute("SELECT value_json FROM settings WHERE key='app'")
        if cur.fetchone() is None:
            defaults = AppSettings()
            if self._default_dl_dir is not None:
                defaults.default_download_dir = str(self._default_dl_dir)
                defaults.temp_dir = str(self.db_path.parent / "temp")
            self.save_settings(defaults)
        else:
            # One-time upgrade migration to Cyberpunk 2077 default style for existing installs
            mig = self._conn.execute(
                "SELECT value_json FROM settings WHERE key='cyberpunk_v1_migrated'"
            ).fetchone()
            if mig is None:
                s = self.get_settings()
                if s.theme == "dark":
                    s.theme = "cyberpunk"
                    self.save_settings(s)
                self._conn.execute(
                    "INSERT INTO settings (key, value_json) VALUES ('cyberpunk_v1_migrated', 'true')"
                )
                self._conn.commit()

    # ------------------------------------------------------------------ Downloads
    def upsert_download(self, item: DownloadItem) -> None:
        payload = json.dumps(item.to_dict(), ensure_ascii=False)
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO downloads (id, created_at, status, category_id, queue_id, data_json)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    status=excluded.status,
                    category_id=excluded.category_id,
                    queue_id=excluded.queue_id,
                    data_json=excluded.data_json
                """,
                (item.id, item.created_at, item.status, item.category_id, item.queue_id, payload),
            )
            self._conn.commit()

    def get_download(self, download_id: str) -> DownloadItem | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT data_json FROM downloads WHERE id = ?", (download_id,)
            ).fetchone()
        if not row:
            return None
        return DownloadItem.from_dict(json.loads(row["data_json"]))

    def list_downloads(self) -> list[DownloadItem]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT data_json FROM downloads ORDER BY created_at DESC"
            ).fetchall()
        return [DownloadItem.from_dict(json.loads(r["data_json"])) for r in rows]

    def delete_download(self, download_id: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM downloads WHERE id = ?", (download_id,))
            self._conn.commit()

    def delete_downloads(self, download_ids: Iterable[str]) -> None:
        ids = list(download_ids)
        if not ids:
            return
        placeholders = ",".join("?" for _ in ids)
        with self._lock:
            self._conn.execute(f"DELETE FROM downloads WHERE id IN ({placeholders})", ids)
            self._conn.commit()

    def delete_completed(self) -> list[str]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT id FROM downloads WHERE status = ?",
                (DownloadStatus.COMPLETED.value,),
            ).fetchall()
            ids = [r["id"] for r in rows]
            if ids:
                self._conn.execute(
                    "DELETE FROM downloads WHERE status = ?",
                    (DownloadStatus.COMPLETED.value,),
                )
                self._conn.commit()
            return ids

    def reset_active_statuses_on_startup(self) -> int:
        """Converts crashed/interrupted active downloads into Paused on startup."""
        active_states = {
            DownloadStatus.DOWNLOADING.value,
            DownloadStatus.CONNECTING.value,
            DownloadStatus.MERGING.value,
        }
        updated = 0
        with self._lock:
            items = self.list_downloads()
            for item in items:
                if item.status in active_states:
                    item.status = DownloadStatus.PAUSED.value
                    item.speed_bps = 0.0
                    item.eta_seconds = -1.0
                    for seg in item.segments:
                        if seg.status == "downloading":
                            seg.status = "paused"
                    self.upsert_download(item)
                    updated += 1
        return updated

    # ------------------------------------------------------------------ Categories
    def list_categories(self) -> list[Category]:
        with self._lock:
            rows = self._conn.execute("SELECT data_json FROM categories ORDER BY rowid ASC").fetchall()
        return [Category.from_dict(json.loads(r["data_json"])) for r in rows]

    def upsert_category(self, category: Category) -> None:
        payload = json.dumps(category.to_dict(), ensure_ascii=False)
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO categories (id, name, data_json)
                VALUES (?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    name=excluded.name,
                    data_json=excluded.data_json
                """,
                (category.id, category.name, payload),
            )
            self._conn.commit()

    def delete_category(self, category_id: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM categories WHERE id = ?", (category_id,))
            self._conn.commit()

    # ------------------------------------------------------------------ Queues
    def list_queues(self) -> list[QueueConfig]:
        with self._lock:
            rows = self._conn.execute("SELECT data_json FROM queues ORDER BY rowid ASC").fetchall()
        return [QueueConfig.from_dict(json.loads(r["data_json"])) for r in rows]

    def get_queue(self, queue_id: str) -> QueueConfig | None:
        with self._lock:
            row = self._conn.execute("SELECT data_json FROM queues WHERE id = ?", (queue_id,)).fetchone()
        if not row:
            return None
        return QueueConfig.from_dict(json.loads(row["data_json"]))

    def upsert_queue(self, queue: QueueConfig) -> None:
        payload = json.dumps(queue.to_dict(), ensure_ascii=False)
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO queues (id, name, data_json)
                VALUES (?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    name=excluded.name,
                    data_json=excluded.data_json
                """,
                (queue.id, queue.name, payload),
            )
            self._conn.commit()

    def delete_queue(self, queue_id: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM queues WHERE id = ?", (queue_id,))
            self._conn.commit()

    # ------------------------------------------------------------------ Grabber Projects
    def list_grabber_projects(self) -> list[GrabberProject]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT data_json FROM grabber_projects ORDER BY created_at DESC"
            ).fetchall()
        return [GrabberProject.from_dict(json.loads(r["data_json"])) for r in rows]

    def upsert_grabber_project(self, project: GrabberProject) -> None:
        payload = json.dumps(project.to_dict(), ensure_ascii=False)
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO grabber_projects (id, created_at, data_json)
                VALUES (?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    data_json=excluded.data_json
                """,
                (project.id, project.created_at, payload),
            )
            self._conn.commit()

    def delete_grabber_project(self, project_id: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM grabber_projects WHERE id = ?", (project_id,))
            self._conn.commit()

    # ------------------------------------------------------------------ Settings
    def get_settings(self) -> AppSettings:
        with self._lock:
            row = self._conn.execute("SELECT value_json FROM settings WHERE key='app'").fetchone()
        if not row:
            return AppSettings()
        return AppSettings.from_dict(json.loads(row["value_json"]))

    def save_settings(self, settings: AppSettings) -> None:
        payload = json.dumps(settings.to_dict(), ensure_ascii=False)
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO settings (key, value_json)
                VALUES ('app', ?)
                ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json
                """,
                (payload,),
            )
            self._conn.commit()
