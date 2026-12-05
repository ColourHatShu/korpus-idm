"""Tests for Queue concurrency, Scheduler, IPC authentication, Native Messaging framing, and Installer."""

import asyncio
from datetime import datetime
import io
import json
from pathlib import Path
import pytest

from idm_clone.install_native_host import (
    extension_id_from_public_key_b64,
    install_native_messaging_host,
    read_extension_key_from_manifest,
)
from idm_clone.ipc import IPCServer, send_ipc_request
from idm_clone.models import CompletionAction, DownloadItem, DownloadStatus, QueueConfig
from idm_clone.native_host import handle_native_command, read_native_message, write_native_message
from idm_clone.scheduler import DownloadCoordinator
from idm_clone.storage import Database


@pytest.mark.asyncio
async def test_queue_concurrency_and_scheduler(test_server, tmp_path: Path):
    db = Database(tmp_path / "sched.db")
    try:
        s = db.get_settings()
        s.default_download_dir = str(tmp_path / "dl")
        s.temp_dir = str(tmp_path / "temp")
        db.save_settings(s)

        q = QueueConfig(
            id="night",
            name="Night Batch",
            max_concurrent=2,
            schedule_enabled=True,
            start_time="02:30",
            stop_enabled=True,
            stop_time="05:00",
            days_of_week=[0, 1, 2, 3, 4, 5, 6],
            completion_action=CompletionAction.OPEN_FOLDER.value,
        )
        db.upsert_queue(q)

        for i in range(3):
            db.upsert_download(
                DownloadItem(
                    url=f"{test_server.base_url}/no_head.bin",
                    filename=f"batch_{i}.bin",
                    save_dir=str(tmp_path / "dl"),
                    queue_id="night",
                    status=DownloadStatus.QUEUED.value,
                )
            )

        executed_actions: list[str] = []

        def fake_exec(action: str, item, _settings):
            if action != CompletionAction.NONE.value:
                executed_actions.append(action)

        coord = DownloadCoordinator(db, completion_executor=fake_exec)
        # Trigger via scheduler time match at 02:30
        await coord.evaluate_schedules(datetime(2026, 12, 4, 2, 30))

        # Wait until all 3 complete
        for _ in range(80):
            items = [d for d in db.list_downloads() if d.queue_id == "night"]
            if all(d.status == DownloadStatus.COMPLETED.value for d in items) and not coord.is_queue_running("night"):
                break
            await asyncio.sleep(0.1)

        items = [d for d in db.list_downloads() if d.queue_id == "night"]
        assert len(items) == 3
        assert all(d.status == DownloadStatus.COMPLETED.value for d in items)
        assert CompletionAction.OPEN_FOLDER.value in executed_actions
        await coord.shutdown()
    finally:
        db.close()


@pytest.mark.asyncio
async def test_ipc_auth_and_native_messaging_framing(tmp_path: Path):
    received_adds = []
    received_batches = []

    async def on_add(p):
        received_adds.append(p)
        return {"queued": p.get("url")}

    async def on_batch(p):
        received_batches.append(p)
        return {"count": len(p.get("urls", []))}

    async def on_status():
        return {"activeCount": 1}

    async def on_probe_video(p):
        return {"title": "Demo", "formats": [{"format_id": "137+140", "label": "MP4 file, quality 1080p HD, 6000 kbps"}]}

    srv = IPCServer(on_add, on_batch, on_status, on_probe_video=on_probe_video, port=0, data_root=tmp_path)
    port = await srv.start()
    try:
        assert port > 0
        ping = await send_ipc_request("GET", "/ping", data_root=tmp_path)
        assert ping["ok"] is True

        # Native command handling through handle_native_command
        res_add = await handle_native_command(
            {"action": "add_download", "url": "https://example.com/a.zip", "filename": "a.zip"},
            data_root=tmp_path,
        )
        assert res_add["ok"] is True
        assert received_adds[0]["url"] == "https://example.com/a.zip"

        res_batch = await handle_native_command(
            {"action": "add_batch", "urls": ["https://example.com/1.zip", "https://example.com/2.zip"]},
            data_root=tmp_path,
        )
        assert res_batch["count"] == 2

        res_probe = await handle_native_command(
            {"action": "probe_video", "url": "https://www.youtube.com/watch?v=demo"},
            data_root=tmp_path,
        )
        assert res_probe["ok"] is True
        assert res_probe["formats"][0]["format_id"] == "137+140"

        # Reject invalid token
        import aiohttp
        async with aiohttp.ClientSession() as session:
            async with session.get(f"http://127.0.0.1:{port}/ping", headers={"X-NexusDM-Token": "wrong"}) as r:
                assert r.status == 401
    finally:
        await srv.stop()

    # Test binary framing including length=10 ('\n') and length=26 (Ctrl-Z)
    for payload in ({"a": "1"}, {"k": "x" * 16}):
        buf = io.BytesIO()
        write_native_message(buf, payload)
        buf.seek(0)
        decoded = read_native_message(buf)
        assert decoded == payload


def test_native_host_installer_and_extension_id(tmp_path: Path):
    ext_dir = Path(__file__).resolve().parent.parent / "extension"
    key = read_extension_key_from_manifest(ext_dir)
    assert key is not None
    eid = extension_id_from_public_key_b64(key)
    assert len(eid) == 32
    assert all("a" <= c <= "p" for c in eid)

    res = install_native_messaging_host(
        extra_extension_ids=["abcdefghijklmnopabcdefghijklmnop"],
        data_root=tmp_path,
        register_windows_registry=False,
    )
    chrome_json = json.loads(Path(res["chrome_manifest"]).read_text(encoding="utf-8"))
    assert chrome_json["name"] == "com.idmclone.native"
    assert f"chrome-extension://{eid}/" in chrome_json["allowed_origins"]
    assert "chrome-extension://abcdefghijklmnopabcdefghijklmnop/" in chrome_json["allowed_origins"]
    assert Path(res["host_cmd"]).exists()
