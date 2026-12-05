"""Shared pytest fixtures: local HTTP/Range/HLS/DASH/Site test server using real FFmpeg media."""

from __future__ import annotations

import asyncio
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time

from aiohttp import web
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from idm_clone.media_engine import find_ffmpeg


def _encrypt_aes128_cbc(plaintext: bytes, key: bytes, iv: bytes) -> bytes:
    pad_len = 16 - (len(plaintext) % 16)
    padded = plaintext + bytes([pad_len]) * pad_len
    cipher = Cipher(algorithms.AES(key), modes.CBC(iv))
    enc = cipher.encryptor()
    return enc.update(padded) + enc.finalize()


def _generate_test_media(media_dir: Path) -> dict:
    """Uses FFmpeg to synthesize real playable TS/HLS and fragmented MP4/DASH assets."""
    ffmpeg = find_ffmpeg()
    assert ffmpeg, "FFmpeg is required for media tests"
    creationflags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0

    media_dir.mkdir(parents=True, exist_ok=True)
    # 1. Generate 2-second test video+audio MP4
    src_mp4 = media_dir / "source.mp4"
    subprocess.run(
        [
            ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", "testsrc=duration=2:size=320x240:rate=15",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "64k",
            str(src_mp4),
        ],
        check=True,
        creationflags=creationflags,
    )

    # 2. Split into TS segments for HLS + AES-128 encryption
    hls_dir = media_dir / "hls"
    hls_dir.mkdir(exist_ok=True)
    subprocess.run(
        [
            ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
            "-i", str(src_mp4),
            "-c", "copy", "-f", "segment", "-segment_time", "1",
            "-segment_list", str(hls_dir / "plain.m3u8"),
            str(hls_dir / "plain_%03d.ts"),
        ],
        check=True,
        creationflags=creationflags,
    )
    aes_key = b"0123456789abcdef"
    (hls_dir / "key.bin").write_bytes(aes_key)
    ts_files = sorted(hls_dir.glob("plain_*.ts"))
    enc_lines = ["#EXTM3U", "#EXT-X-VERSION:3", "#EXT-X-TARGETDURATION:2", "#EXT-X-MEDIA-SEQUENCE:0"]
    enc_lines.append('#EXT-X-KEY:METHOD=AES-128,URI="/hls/key.bin"')
    for idx, ts in enumerate(ts_files):
        iv = idx.to_bytes(16, "big")
        enc_data = _encrypt_aes128_cbc(ts.read_bytes(), aes_key, iv)
        (hls_dir / f"seg_{idx}.ts").write_bytes(enc_data)
        enc_lines.append("#EXTINF:1.0,")
        enc_lines.append(f"/hls/seg_{idx}.ts")
    enc_lines.append("#EXT-X-ENDLIST")
    (hls_dir / "720p.m3u8").write_text("\n".join(enc_lines), encoding="utf-8")
    (hls_dir / "master.m3u8").write_text(
        "#EXTM3U\n"
        '#EXT-X-STREAM-INF:BANDWIDTH=1200000,RESOLUTION=320x240\n'
        "/hls/720p.m3u8\n",
        encoding="utf-8",
    )

    # 3. Create single-track fragmented MP4 files for DASH video + audio muxing
    dash_dir = media_dir / "dash"
    dash_dir.mkdir(exist_ok=True)
    v_mp4 = dash_dir / "video_only.mp4"
    a_mp4 = dash_dir / "audio_only.mp4"
    subprocess.run(
        [ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-i", str(src_mp4), "-an", "-c:v", "copy", str(v_mp4)],
        check=True,
        creationflags=creationflags,
    )
    subprocess.run(
        [ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-i", str(src_mp4), "-vn", "-c:a", "copy", str(a_mp4)],
        check=True,
        creationflags=creationflags,
    )
    mpd_xml = """<?xml version="1.0" encoding="utf-8"?>
<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static" mediaPresentationDuration="PT2S">
  <Period>
    <AdaptationSet mimeType="video/mp4" contentType="video">
      <Representation id="v1" bandwidth="800000" width="320" height="240">
        <BaseURL>/dash/video_only.mp4</BaseURL>
      </Representation>
    </AdaptationSet>
    <AdaptationSet mimeType="audio/mp4" contentType="audio">
      <Representation id="a1" bandwidth="64000">
        <BaseURL>/dash/audio_only.mp4</BaseURL>
      </Representation>
    </AdaptationSet>
  </Period>
</MPD>
"""
    (dash_dir / "manifest.mpd").write_text(mpd_xml, encoding="utf-8")
    return {"hls_dir": hls_dir, "dash_dir": dash_dir}


class LocalTestServer:
    """Background aiohttp test server with Range, throttling, flaky drop, HLS, DASH, and crawl pages."""

    def __init__(self, tmp_media_dir: Path) -> None:
        self.payload_main = os.urandom(2_000_000)  # 2 MB
        self.payload_main_sha256 = hashlib.sha256(self.payload_main).hexdigest()
        self.payload_small = os.urandom(400_000)
        self.payload_small_sha256 = hashlib.sha256(self.payload_small).hexdigest()
        self.media_dirs = _generate_test_media(tmp_media_dir)
        self.flaky_hits = 0
        self.range_requests_log: list[str] = []

        self._loop: asyncio.AbstractEventLoop | None = None
        self._runner: web.AppRunner | None = None
        self.port: int = 0
        self._ready = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def start(self) -> None:
        self._thread.start()
        self._ready.wait(timeout=10.0)

    def stop(self) -> None:
        if self._loop and not self._loop.is_closed():
            fut = asyncio.run_coroutine_threadsafe(self._shutdown(), self._loop)
            try:
                fut.result(timeout=5.0)
            except Exception:
                pass
            self._loop.call_soon_threadsafe(self._loop.stop)
            self._thread.join(timeout=3.0)

    async def _shutdown(self) -> None:
        if self._runner:
            await self._runner.cleanup()

    def _run(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        loop.run_until_complete(self._startup())
        self._ready.set()
        loop.run_forever()
        loop.close()

    async def _startup(self) -> None:
        app = web.Application()
        app.router.add_route("HEAD", "/file.bin", self._handle_main_head)
        app.router.add_route("GET", "/file.bin", self._handle_main_get)
        app.router.add_route("HEAD", "/file_alias.bin", self._handle_main_head)
        app.router.add_route("GET", "/file_alias.bin", self._handle_main_get)
        async def _ret_405(_r):
            return web.Response(status=405)

        async def _ret_404(_r):
            return web.Response(status=404, text="Not Found")

        async def _ret_img(_r):
            return web.Response(body=b"IMG", content_type="image/jpeg")

        async def _ret_img1(_r):
            return web.Response(body=b"IMG1", content_type="image/jpeg")

        async def _ret_img2(_r):
            return web.Response(body=b"IMG2", content_type="image/png")

        async def _ret_pdf1(_r):
            return web.Response(body=b"PDF1", content_type="application/pdf")

        async def _ret_mp3(_r):
            return web.Response(body=b"MP3", content_type="audio/mpeg")

        app.router.add_route("HEAD", "/no_head.bin", _ret_405)
        app.router.add_route("GET", "/no_head.bin", self._handle_small_range)
        app.router.add_route("GET", "/no_range.bin", self._handle_no_range)
        app.router.add_route("GET", "/flaky.bin", self._handle_flaky)
        app.router.add_route("HEAD", "/slow_steal.bin", self._handle_main_head)
        app.router.add_route("GET", "/slow_steal.bin", self._handle_slow_steal)
        app.router.add_route("GET", "/empty.bin", self._handle_empty)
        app.router.add_route("GET", "/chunked.bin", self._handle_chunked)
        app.router.add_route("GET", "/err404", _ret_404)

        # HLS & DASH static routes
        app.router.add_static("/hls/", self.media_dirs["hls_dir"])
        app.router.add_static("/dash/", self.media_dirs["dash_dir"])

        # Site Grabber crawl routes
        app.router.add_get("/site/", self._handle_site_root)
        app.router.add_get("/site/page1.html", self._handle_site_p1)
        app.router.add_get("/site/deep/page2.html", self._handle_site_p2)
        app.router.add_get("/site/private/secret.jpg", _ret_img)
        app.router.add_get("/site/img1.jpg", _ret_img1)
        app.router.add_get("/site/img2.png", _ret_img2)
        app.router.add_get("/site/doc1.pdf", _ret_pdf1)
        app.router.add_get("/site/song.mp3", _ret_mp3)

        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        self.port = int(site._server.sockets[0].getsockname()[1])

    async def _handle_main_head(self, request: web.Request) -> web.Response:
        return web.Response(
            status=200,
            headers={
                "Content-Length": str(len(self.payload_main)),
                "Accept-Ranges": "bytes",
                "Content-Type": "application/octet-stream",
                "Content-Disposition": "attachment; filename*=UTF-8''sample%20archive.bin",
            },
        )

    async def _serve_range(self, request: web.Request, data: bytes, slow_first: bool = False) -> web.StreamResponse:
        total = len(data)
        rng = request.headers.get("Range")
        if not rng:
            return web.Response(
                body=data,
                headers={
                    "Content-Length": str(total),
                    "Accept-Ranges": "bytes",
                    "Content-Type": "application/octet-stream",
                    "Content-Disposition": "attachment; filename*=UTF-8''sample%20archive.bin",
                },
            )
        self.range_requests_log.append(rng)
        spec = rng.replace("bytes=", "")
        start_s, end_s = spec.split("-", 1)
        start = int(start_s)
        end = int(end_s) if end_s else total - 1
        end = min(end, total - 1)
        if start > end or start >= total:
            return web.Response(status=416, headers={"Content-Range": f"bytes */{total}"})

        slice_data = data[start : end + 1]
        resp = web.StreamResponse(
            status=206,
            headers={
                "Content-Length": str(len(slice_data)),
                "Content-Range": f"bytes {start}-{end}/{total}",
                "Accept-Ranges": "bytes",
                "Content-Type": "application/octet-stream",
            },
        )
        await resp.prepare(request)
        pos = 0
        chunk_sz = 32768
        while pos < len(slice_data):
            await resp.write(slice_data[pos : pos + chunk_sz])
            pos += chunk_sz
            if slow_first and start == 0:
                await asyncio.sleep(0.08)
        await resp.write_eof()
        return resp

    async def _handle_main_get(self, request: web.Request) -> web.StreamResponse:
        return await self._serve_range(request, self.payload_main)

    async def _handle_small_range(self, request: web.Request) -> web.StreamResponse:
        return await self._serve_range(request, self.payload_small)

    async def _handle_no_range(self, request: web.Request) -> web.Response:
        return web.Response(
            body=self.payload_small,
            headers={"Content-Length": str(len(self.payload_small)), "Content-Type": "application/octet-stream"},
        )

    async def _handle_empty(self, _request: web.Request) -> web.Response:
        return web.Response(
            body=b"",
            headers={"Content-Length": "0", "Accept-Ranges": "bytes", "Content-Type": "application/octet-stream"},
        )

    async def _handle_chunked(self, request: web.Request) -> web.StreamResponse:
        resp = web.StreamResponse(status=200, headers={"Content-Type": "application/octet-stream"})
        await resp.prepare(request)
        await resp.write(self.payload_small[:100_000])
        await resp.write(self.payload_small[100_000:250_000])
        await resp.write_eof()
        return resp

    async def _handle_slow_steal(self, request: web.Request) -> web.StreamResponse:
        return await self._serve_range(request, self.payload_main, slow_first=True)

    async def _handle_flaky(self, request: web.Request) -> web.StreamResponse:
        if request.method == "HEAD":
            return web.Response(
                headers={"Content-Length": str(len(self.payload_small)), "Accept-Ranges": "bytes"}
            )
        rng = request.headers.get("Range")
        if rng == "bytes=0-0":
            return await self._serve_range(request, self.payload_small)

        self.flaky_hits += 1
        if self.flaky_hits == 1:
            # Drop mid-transfer on first real segment request
            total = len(self.payload_small)
            resp = web.StreamResponse(
                status=206,
                headers={
                    "Content-Length": str(total),
                    "Content-Range": f"bytes 0-{total - 1}/{total}",
                    "Accept-Ranges": "bytes",
                },
            )
            await resp.prepare(request)
            await resp.write(self.payload_small[:4096])
            # Force connection transport close without EOF to trigger ClientPayloadError
            if resp._payload_writer and resp._payload_writer.transport:
                resp._payload_writer.transport.abort()
            return resp
        return await self._serve_range(request, self.payload_small)

    async def _handle_site_root(self, _req: web.Request) -> web.Response:
        html = """
        <html><body>
          <img src="/site/img1.jpg">
          <a href="/site/page1.html">Page 1</a>
          <a href="/site/private/secret.jpg">Secret</a>
          <a href="https://external-other.example/img9.jpg">External</a>
        </body></html>
        """
        return web.Response(text=html, content_type="text/html")

    async def _handle_site_p1(self, _req: web.Request) -> web.Response:
        html = """
        <html><body>
          <img src="/site/img2.png">
          <a href="/site/doc1.pdf">Doc</a>
          <a href="/site/deep/page2.html">Page 2</a>
        </body></html>
        """
        return web.Response(text=html, content_type="text/html")

    async def _handle_site_p2(self, _req: web.Request) -> web.Response:
        html = """
        <html><body>
          <audio src="/site/song.mp3"></audio>
        </body></html>
        """
        return web.Response(text=html, content_type="text/html")


@pytest.fixture(scope="session")
def test_server(tmp_path_factory):
    media_dir = tmp_path_factory.mktemp("test_media")
    srv = LocalTestServer(media_dir)
    srv.start()
    try:
        yield srv
    finally:
        srv.stop()
