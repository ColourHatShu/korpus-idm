"""Unit tests for SQLite storage layer."""

from pathlib import Path

from idm_clone.models import AppSettings, DownloadItem, DownloadStatus, QueueConfig, SegmentState
from idm_clone.storage import Database


def test_database_crud_and_startup_recovery(tmp_path: Path):
    db = Database(tmp_path / "test.db")
    try:
        cats = db.list_categories()
        assert len(cats) >= 6
        queues = db.list_queues()
        assert any(q.id == "main" for q in queues)

        item = DownloadItem(
            url="https://example.com/test.zip",
            filename="test.zip",
            save_dir=str(tmp_path),
            status=DownloadStatus.DOWNLOADING.value,
            total_size=1000,
            segments=[SegmentState(index=0, start_byte=0, end_byte=999, downloaded_bytes=400, status="downloading")],
        )
        db.upsert_download(item)

        loaded = db.get_download(item.id)
        assert loaded is not None
        assert loaded.filename == "test.zip"
        assert loaded.segments[0].downloaded_bytes == 400

        recovered = db.reset_active_statuses_on_startup()
        assert recovered == 1
        after = db.get_download(item.id)
        assert after.status == DownloadStatus.PAUSED.value
        assert after.segments[0].status == "paused"

        # Settings round-trip
        s = db.get_settings()
        assert s.theme == "cyberpunk"
        s.max_connections_per_download = 16
        s.theme = "light"
        db.save_settings(s)
        assert db.get_settings().max_connections_per_download == 16
        assert db.get_settings().theme == "light"

        # Simulated legacy upgrade migrates existing "dark" theme once to "cyberpunk"
        legacy_path = tmp_path / "legacy.db"
        ldb = Database(legacy_path)
        try:
            ls = ldb.get_settings()
            ls.theme = "dark"
            ldb.save_settings(ls)
            ldb._conn.execute("DELETE FROM settings WHERE key = 'cyberpunk_v1_migrated'")
            ldb._conn.commit()
        finally:
            ldb.close()

        migrated_db = Database(legacy_path)
        try:
            assert migrated_db.get_settings().theme == "cyberpunk"
            ms = migrated_db.get_settings()
            ms.theme = "light"
            migrated_db.save_settings(ms)
        finally:
            migrated_db.close()

        reopened_db = Database(legacy_path)
        try:
            assert reopened_db.get_settings().theme == "light"
        finally:
            reopened_db.close()

        # Custom queue CRUD
        cq = QueueConfig(id="night", name="Night Queue", max_concurrent=2)
        db.upsert_queue(cq)
        assert db.get_queue("night").name == "Night Queue"
        db.delete_queue("night")
        assert db.get_queue("night") is None

        # Delete completed
        done = DownloadItem(url="https://ex.com/a.bin", filename="a.bin", status=DownloadStatus.COMPLETED.value)
        db.upsert_download(done)
        removed = db.delete_completed()
        assert done.id in removed
    finally:
        db.close()
