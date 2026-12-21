"""Tests for Dynamic File Segmentation Download Engine."""

import asyncio
import hashlib
from pathlib import Path
import pytest

from idm_clone.engine import DynamicDownloadTask, probe_url, verify_segments_contiguous
from idm_clone.models import AppSettings, DownloadItem, DownloadStatus
from idm_clone.speed_limiter import AsyncTokenBucket


def _make_settings(tmp_path: Path, conns: int = 8) -> AppSettings:
    s = AppSettings()
    s.default_download_dir = str(tmp_path / "dl")
    s.temp_dir = str(tmp_path / "temp")
    s.max_connections_per_download = conns
    s.min_split_size_kb = 64
    s.max_retries = 3
    s.retry_delay_seconds = 0.05
    return s


@pytest.mark.asyncio
async def test_probe_variants(test_server, tmp_path: Path):
    s = _make_settings(tmp_path)
    p1 = await probe_url(f"{test_server.base_url}/file.bin", s)
    assert p1.filename == "sample archive.bin"
    assert p1.total_size == len(test_server.payload_main)
    assert p1.resumable is True

    p2 = await probe_url(f"{test_server.base_url}/no_head.bin", s)
    assert p2.total_size == len(test_server.payload_small)
    assert p2.resumable is True

    p3 = await probe_url(f"{test_server.base_url}/no_range.bin", s)
    assert p3.total_size == len(test_server.payload_small)
    assert p3.resumable is False


@pytest.mark.asyncio
async def test_multisegment_download_and_sha256(test_server, tmp_path: Path):
    s = _make_settings(tmp_path, conns=8)
    item = DownloadItem(
        url=f"{test_server.base_url}/file.bin",
        save_dir=str(tmp_path / "dl"),
        connections=8,
    )
    task = DynamicDownloadTask(item, s, AsyncTokenBucket(0.0))
    res = await task.run()
    assert res.status == DownloadStatus.COMPLETED.value
    assert res.filename == "sample archive.bin"
    out_file = Path(res.save_dir) / res.filename
    assert out_file.exists()
    assert hashlib.sha256(out_file.read_bytes()).hexdigest() == test_server.payload_main_sha256
    assert verify_segments_contiguous(res.segments, res.total_size)


@pytest.mark.asyncio
async def test_dynamic_work_stealing(test_server, tmp_path: Path):
    s = _make_settings(tmp_path, conns=4)
    item = DownloadItem(
        url=f"{test_server.base_url}/slow_steal.bin",
        filename="stolen.bin",
        save_dir=str(tmp_path / "dl"),
        connections=4,
    )
    # Use smaller steal threshold so stealing triggers visibly on 2 MB test payload
    task = DynamicDownloadTask(item, s, AsyncTokenBucket(0.0), min_steal_bytes=64 * 1024)
    res = await task.run()
    assert res.status == DownloadStatus.COMPLETED.value
    assert len(res.segments) > 4  # Proves faster workers dynamically stole ranges from slow worker 0!
    assert hashlib.sha256((Path(res.save_dir) / res.filename).read_bytes()).hexdigest() == test_server.payload_main_sha256


@pytest.mark.asyncio
async def test_pause_resume_and_refresh_address(test_server, tmp_path: Path):
    s = _make_settings(tmp_path, conns=4)
    # Throttle so we cleanly pause mid-transfer
    limiter = AsyncTokenBucket(rate_bps=250_000)
    item = DownloadItem(
        url=f"{test_server.base_url}/file.bin",
        filename="resumed.bin",
        save_dir=str(tmp_path / "dl"),
        connections=4,
    )
    task1 = DynamicDownloadTask(item, s, limiter)

    async def pause_soon():
        while item.downloaded_size < 150_000 and item.status != DownloadStatus.COMPLETED.value:
            await asyncio.sleep(0.05)
        task1.request_pause()

    asyncio.create_task(pause_soon())
    paused_item = await task1.run()
    assert paused_item.status == DownloadStatus.PAUSED.value
    assert 0 < paused_item.downloaded_size < len(test_server.payload_main)

    # Simulate "Refresh Download Address" (swap URL + clear final_url) and resume unlimited
    snapshot = DownloadItem.from_dict(paused_item.to_dict())
    snapshot.url = f"{test_server.base_url}/file_alias.bin"
    snapshot.final_url = ""
    task2 = DynamicDownloadTask(snapshot, s, AsyncTokenBucket(0.0))
    done_item = await task2.run()
    assert done_item.status == DownloadStatus.COMPLETED.value
    out_file = Path(done_item.save_dir) / done_item.filename
    assert hashlib.sha256(out_file.read_bytes()).hexdigest() == test_server.payload_main_sha256


@pytest.mark.asyncio
async def test_non_resumable_and_flaky_recovery_and_404(test_server, tmp_path: Path):
    s = _make_settings(tmp_path, conns=4)

    # 1. Non-resumable fallback
    it1 = DownloadItem(url=f"{test_server.base_url}/no_range.bin", filename="nr.bin", save_dir=str(tmp_path / "dl"))
    r1 = await DynamicDownloadTask(it1, s, AsyncTokenBucket(0.0)).run()
    assert r1.status == DownloadStatus.COMPLETED.value
    assert r1.resumable is False
    assert hashlib.sha256((Path(r1.save_dir) / r1.filename).read_bytes()).hexdigest() == test_server.payload_small_sha256

    # 2. Flaky drop mid-stream recovers via retry
    test_server.flaky_hits = 0
    it2 = DownloadItem(url=f"{test_server.base_url}/flaky.bin", filename="flaky.bin", save_dir=str(tmp_path / "dl"), connections=1)
    r2 = await DynamicDownloadTask(it2, s, AsyncTokenBucket(0.0)).run()
    assert r2.status == DownloadStatus.COMPLETED.value
    assert r2.retry_count >= 1
    assert hashlib.sha256((Path(r2.save_dir) / r2.filename).read_bytes()).hexdigest() == test_server.payload_small_sha256

    # 3. HTTP 404 fast-fail
    it3 = DownloadItem(url=f"{test_server.base_url}/err404", filename="err.bin", save_dir=str(tmp_path / "dl"))
    r3 = await DynamicDownloadTask(it3, s, AsyncTokenBucket(0.0)).run()
    assert r3.status == DownloadStatus.ERROR.value
    assert "404" in r3.error_message

    # 4. Empty 0-byte file
    it4 = DownloadItem(url=f"{test_server.base_url}/empty.bin", filename="empty.bin", save_dir=str(tmp_path / "dl"))
    r4 = await DynamicDownloadTask(it4, s, AsyncTokenBucket(0.0)).run()
    assert r4.status == DownloadStatus.COMPLETED.value
    assert (Path(r4.save_dir) / r4.filename).read_bytes() == b""

    # 5. Unknown-length chunked transfer encoding
    it5 = DownloadItem(url=f"{test_server.base_url}/chunked.bin", filename="chunked.bin", save_dir=str(tmp_path / "dl"))
    r5 = await DynamicDownloadTask(it5, s, AsyncTokenBucket(0.0)).run()
    assert r5.status == DownloadStatus.COMPLETED.value
    assert (Path(r5.save_dir) / r5.filename).read_bytes() == test_server.payload_small[:250_000]


@pytest.mark.asyncio
async def test_binary_filename_rejects_html_guard_response(tmp_path: Path):
    """Archive/binary downloads receiving text/html error pages must fail cleanly instead of saving HTML as .rar."""
    from aiohttp import web

    async def handle_html(_request):
        return web.Response(text="<html><body>Blocked</body></html>", content_type="text/html")

    app = web.Application()
    app.router.add_get("/game.part1.rar", handle_html)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]

    try:
        s = AppSettings(
            default_download_dir=str(tmp_path / "dl"),
            temp_dir=str(tmp_path / "tmp"),
            max_retries=0,
        )
        it = DownloadItem(
            url=f"http://127.0.0.1:{port}/game.part1.rar",
            filename="game.part1.rar",
            save_dir=str(tmp_path / "dl"),
        )
        res = await DynamicDownloadTask(it, s, AsyncTokenBucket(0.0)).run()
        assert res.status == DownloadStatus.ERROR.value
        assert "HTML page" in res.error_message
        assert not (Path(res.save_dir) / "game.part1.rar").exists()
    finally:
        await runner.cleanup()


@pytest.mark.asyncio
async def test_final_url_403_falls_back_to_base_url_and_strips_hotlink_referer(tmp_path: Path):
    """If a one-time redirected final_url returns 403, retry base url and drop cross-origin Referer."""
    from aiohttp import web
    from idm_clone.models import SegmentState

    payload = b"PK\x03\x04ZIPPAYLOAD" * 100

    async def handle_stale_cdn(_request):
        return web.Response(status=403, text="Forbidden")

    async def handle_base(request):
        if request.headers.get("Referer"):
            return web.Response(status=403, text="Hotlink Forbidden")
        return web.Response(body=payload, content_type="application/zip")

    app = web.Application()
    app.router.add_get("/cd/0/get/stale/file", handle_stale_cdn)
    app.router.add_get("/scl/fi/share/sketch.zip", handle_base)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]

    try:
        s = AppSettings(
            default_download_dir=str(tmp_path / "dl"),
            temp_dir=str(tmp_path / "tmp"),
            max_retries=3,
        )
        it = DownloadItem(
            url=f"http://127.0.0.1:{port}/scl/fi/share/sketch.zip",
            final_url=f"http://127.0.0.1:{port}/cd/0/get/stale/file",
            filename="sketch.zip",
            save_dir=str(tmp_path / "dl"),
            headers={"Referer": "https://sites.google.com/view/test"},
            total_size=len(payload),
            resumable=False,
        )
        it.segments = [SegmentState(index=0, start_byte=0, end_byte=len(payload) - 1)]
        res = await DynamicDownloadTask(it, s, AsyncTokenBucket(0.0)).run()
        assert res.status == DownloadStatus.COMPLETED.value
        assert (Path(res.save_dir) / "sketch.zip").read_bytes() == payload
    finally:
        await runner.cleanup()
