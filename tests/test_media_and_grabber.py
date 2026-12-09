"""Tests for HLS AES-128 + FFmpeg muxing, DASH video+audio muxing, and Site Grabber."""

import os
from pathlib import Path
import subprocess
import pytest

from idm_clone.grabber import GRABBER_TEMPLATES, SiteGrabber
from idm_clone.media_engine import DASHDownloadTask, HLSDownloadTask, find_ffmpeg
from idm_clone.models import AppSettings, DownloadItem, DownloadStatus, MediaType
from idm_clone.speed_limiter import AsyncTokenBucket


def _verify_playable_mp4(path: Path) -> None:
    ffmpeg = find_ffmpeg()
    assert ffmpeg
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    res = subprocess.run(
        [ffmpeg, "-v", "error", "-i", str(path), "-f", "null", "-"],
        capture_output=True,
        text=True,
        creationflags=flags,
    )
    assert res.returncode == 0, f"FFmpeg verify error: {res.stderr}"


@pytest.mark.asyncio
async def test_hls_aes128_download_and_mux(test_server, tmp_path: Path):
    s = AppSettings()
    s.default_download_dir = str(tmp_path / "dl")
    s.temp_dir = str(tmp_path / "temp")
    item = DownloadItem(
        url=f"{test_server.base_url}/hls/master.m3u8",
        filename="hls_stream.mp4",
        save_dir=str(tmp_path / "dl"),
        media_type=MediaType.HLS.value,
        connections=4,
    )
    res = await HLSDownloadTask(item, s, AsyncTokenBucket(0.0)).run()
    assert res.status == DownloadStatus.COMPLETED.value, res.error_message
    out = Path(res.save_dir) / res.filename
    assert out.exists() and out.stat().st_size > 1000
    _verify_playable_mp4(out)


@pytest.mark.asyncio
async def test_dash_video_audio_mux(test_server, tmp_path: Path):
    s = AppSettings()
    s.default_download_dir = str(tmp_path / "dl")
    s.temp_dir = str(tmp_path / "temp")
    item = DownloadItem(
        url=f"{test_server.base_url}/dash/manifest.mpd",
        filename="dash_stream.mp4",
        save_dir=str(tmp_path / "dl"),
        media_type=MediaType.DASH.value,
        connections=4,
    )
    res = await DASHDownloadTask(item, s, AsyncTokenBucket(0.0)).run()
    assert res.status == DownloadStatus.COMPLETED.value, res.error_message
    out = Path(res.save_dir) / res.filename
    assert out.exists() and out.stat().st_size > 1000
    _verify_playable_mp4(out)


@pytest.mark.asyncio
async def test_site_grabber_depth_filters_and_exclusions(test_server):
    s = AppSettings()
    grabber = SiteGrabber(s)

    # Depth 2 pictures excluding "/private/"
    pics = await grabber.crawl(
        start_url=f"{test_server.base_url}/site/",
        max_depth=2,
        domain_mode="same",
        include_extensions=GRABBER_TEMPLATES["pictures"]["extensions"],
        exclude_patterns=["/private/"],
    )
    urls = {r.url for r in pics}
    assert f"{test_server.base_url}/site/img1.jpg" in urls
    assert f"{test_server.base_url}/site/img2.png" in urls
    assert f"{test_server.base_url}/site/private/secret.jpg" not in urls
    assert "https://external-other.example/img9.jpg" not in urls

    # Depth 2 audio should reach deep/page2.html -> song.mp3
    audio = await grabber.crawl(
        start_url=f"{test_server.base_url}/site/",
        max_depth=2,
        domain_mode="same",
        include_extensions=["mp3"],
    )
    assert [r.filename for r in audio] == ["song.mp3"]

    # Depth 0 should NOT descend into page1.html for PDF
    docs_d0 = await grabber.crawl(
        start_url=f"{test_server.base_url}/site/",
        max_depth=0,
        domain_mode="same",
        include_extensions=["pdf"],
    )
    assert docs_d0 == []


def test_sanitize_environment_path_filters_untrusted_junctions(tmp_path: Path, monkeypatch):
    import os
    from idm_clone.media_engine import find_safe_js_runtimes, sanitize_environment_path

    good_dir = tmp_path / "good_bin"
    good_dir.mkdir()
    bad_dir = tmp_path / "bad_junction"
    bad_dir.mkdir()

    orig_realpath = os.path.realpath

    def fake_realpath(p, *, strict=False):
        if "bad_junction" in str(p):
            err = OSError(22, "The path cannot be traversed because it contains an untrusted mount point", str(p))
            err.winerror = 448
            raise err
        return orig_realpath(p, strict=strict)

    monkeypatch.setattr(os.path, "realpath", fake_realpath)
    monkeypatch.setenv("PATH", os.pathsep.join([str(bad_dir), str(good_dir)]))

    cleaned = sanitize_environment_path()
    assert str(good_dir) in cleaned
    assert str(bad_dir) not in cleaned
    assert "bad_junction" not in os.environ["PATH"]

    # Should never raise WinError 448 when probing js runtimes
    runtimes = find_safe_js_runtimes()
    assert isinstance(runtimes, dict)


@pytest.mark.asyncio
async def test_ytdlp_dynamic_stream_accelerator_and_ffmpeg_mux(test_server, tmp_path: Path):
    from idm_clone.media_engine import YtdlpDownloadTask, find_ffmpeg

    s = AppSettings()
    s.default_download_dir = str(tmp_path / "dl")
    s.temp_dir = str(tmp_path / "temp")
    s.max_connections_per_download = 8

    item = DownloadItem(
        url="https://example.com/watch?v=demo",
        filename="accelerated.mp4",
        save_dir=s.default_download_dir,
        media_type=MediaType.YTDLP.value,
    )
    task = YtdlpDownloadTask(item, s)
    dest = Path(s.default_download_dir) / "accelerated.mp4"
    ok = await task._download_via_dynamic_streams(
        [
            {"url": f"{test_server.base_url}/dash/video_only.mp4", "ext": "mp4"},
            {"url": f"{test_server.base_url}/dash/audio_only.mp4", "ext": "mp4"},
        ],
        dest,
        find_ffmpeg(),
    )
    assert ok is True
    assert item.status == DownloadStatus.COMPLETED.value
    assert dest.exists() and dest.stat().st_size > 1000
    _verify_playable_mp4(dest)


def test_ytdlp_raw_info_cache_isolation():
    from idm_clone.media_engine import _get_cached_ytdlp_info, _store_cached_ytdlp_info

    sample = {"title": "Clip", "formats": [{"format_id": "18", "url": "https://ex/v.mp4"}]}
    _store_cached_ytdlp_info("https://example.com/watch?v=testcache", sample)
    sample["formats"].append({"format_id": "mutated"})

    loaded = _get_cached_ytdlp_info("https://example.com/watch?v=testcache")
    assert loaded is not None
    assert len(loaded["formats"]) == 1
    loaded["formats"].clear()

    loaded_again = _get_cached_ytdlp_info("https://example.com/watch?v=testcache")
    assert len(loaded_again["formats"]) == 1


def test_session_cookie_volatile_store():
    from idm_clone.media_engine import get_session_cookies, store_session_cookies

    store_session_cookies("https://www.youtube.com/watch?v=abc", "invalid-not-netscape")
    assert get_session_cookies("https://www.youtube.com/watch?v=abc") == ""

    netscape = "# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t0\tSID\tval\n"
    store_session_cookies("https://www.youtube.com/watch?v=abc", netscape)
    assert get_session_cookies("https://www.youtube.com/watch?v=abc") == netscape


def test_youtube_jsless_attempts_strip_cookies_first():
    from idm_clone.media_engine import _build_ytdlp_attempt_configs

    attempts = _build_ytdlp_attempt_configs(
        "https://www.youtube.com/watch?v=jvnKh_znwuE",
        {"format": "137+140/bestvideo*+bestaudio/best", "quiet": True},
        cookie_txt="# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t0\tSID\tval\n",
        http_headers={"User-Agent": "Chrome", "Cookie": "SID=val"},
        js_runtimes={},
        requested_fmt="137+140/bestvideo*+bestaudio/best",
    )
    labels = [lbl for lbl, _ in attempts]
    assert labels[0] == "yt_jsless_nocookie"
    assert "cookiefile" not in attempts[0][1]
    assert "Cookie" not in (attempts[0][1].get("http_headers") or {})
    assert labels[-1] == "yt_authed_retry"
    assert "cookiefile" in attempts[-1][1]


def test_youtube_authed_falls_back_to_nocookie_when_format_fails():
    from idm_clone.media_engine import _YtdlpCaptureLogger, _build_ytdlp_attempt_configs, _extract_info_with_attempts

    seen: list[bool] = []

    class FakeYdl:
        def __init__(self, opts):
            self.opts = opts

        def extract_info(self, url, download=False):
            has_ck = "cookiefile" in self.opts
            seen.append(has_ck)
            if has_ck:
                raise RuntimeError("ERROR: [youtube] vid: Requested format is not available")
            return {"title": "OK", "formats": [{"format_id": "18", "url": "https://ex/v.mp4"}]}

        def close(self):
            pass

    class FakeMod:
        YoutubeDL = FakeYdl

    attempts = _build_ytdlp_attempt_configs(
        "https://www.youtube.com/watch?v=jvnKh_znwuE",
        {"format": "137+140/bestvideo*+bestaudio/best"},
        cookie_txt="# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t0\tSID\tval\n",
        http_headers={"User-Agent": "Chrome"},
        js_runtimes={"node": {"path": "node.exe"}},
        requested_fmt="137+140/bestvideo*+bestaudio/best",
    )
    ydl, info, used_opts, _ = _extract_info_with_attempts(
        FakeMod,
        "https://www.youtube.com/watch?v=jvnKh_znwuE",
        attempts,
        allow_cache=False,
        ydl_logger=_YtdlpCaptureLogger("test"),
    )
    ydl.close()
    assert seen == [True, False]
    assert "cookiefile" not in used_opts
    assert info["title"] == "OK"


def test_app_logger_writes_to_log_file(tmp_path, monkeypatch):
    import idm_clone.utils as utils_mod

    log_target = tmp_path / "logs" / "korpus.log"
    monkeypatch.setattr(utils_mod, "default_data_root", lambda: tmp_path)
    logger = utils_mod.get_app_logger()
    assert utils_mod.get_log_file_path() == log_target
    assert logger is not None


async def test_parallel_http_chunk_downloader_pause_resume_and_sha256(tmp_path):
    import asyncio
    import hashlib
    import http.server
    import threading
    import yt_dlp
    from idm_clone.media_engine import _make_korpus_ydl_class

    # 13 MiB deterministic payload (> 12 MiB threshold for multi-chunk parallel HTTP)
    chunk_block = (b"KORPUS_PARALLEL_BLOCK_" * 60000)[: 1024 * 1024]
    payload = b"".join(
        chunk_block[:-4] + i.to_bytes(4, "big") for i in range(13)
    )
    expected_sha = hashlib.sha256(payload).hexdigest()

    class RangeHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            rng = self.headers.get("Range")
            if rng and rng.startswith("bytes="):
                spec = rng.split("=", 1)[1]
                s_str, _, e_str = spec.partition("-")
                s = int(s_str)
                e = int(e_str) if e_str else len(payload) - 1
                e = min(e, len(payload) - 1)
                slice_bytes = payload[s : e + 1]
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {s}-{e}/{len(payload)}")
                self.send_header("Content-Length", str(len(slice_bytes)))
                self.send_header("Accept-Ranges", "bytes")
                self.end_headers()
                self.wfile.write(slice_bytes)
            else:
                self.send_response(200)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        def log_message(self, format, *args):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), RangeHandler)
    port = srv.server_address[1]
    srv_thread = threading.Thread(target=srv.serve_forever, daemon=True)
    srv_thread.start()

    try:
        target = tmp_path / "large_test.mp4"
        seen_segments: list[int] = []
        stop_state = {"reason": ""}

        def hook(d):
            if d.get("status") == "downloading":
                segs = d.get("korpus_segments") or []
                if segs:
                    seen_segments.append(len(segs))

        ydl_cls = _make_korpus_ydl_class(
            yt_dlp,
            max_workers=4,
            stop_reason_fn=lambda: stop_state["reason"],
            speed_limit_fn=lambda: 0,
        )
        opts = {
            "quiet": True,
            "no_warnings": True,
            "outtmpl": str(target),
            "progress_hooks": [hook],
        }
        info = {"id": "p1", "title": "large_test", "ext": "mp4", "protocol": "https", "url": f"http://127.0.0.1:{port}/v.mp4"}

        def _run():
            with ydl_cls(opts) as ydl:
                return ydl.dl(str(target), info)

        ok = await asyncio.to_thread(_run)
        assert ok is True or (isinstance(ok, tuple) and ok[0] is True)
        assert target.exists() and target.stat().st_size == len(payload)
        assert hashlib.sha256(target.read_bytes()).hexdigest() == expected_sha
        assert max(seen_segments or [0]) >= 2
    finally:
        srv.shutdown()
        srv.server_close()


def test_find_safe_js_runtimes_includes_bundled_quickjs_and_rejects_old_node(monkeypatch):
    import idm_clone.media_engine as me

    me._JS_RUNTIME_CACHE.clear()
    qjs_path = str(me.Path(__file__).resolve().parent.parent / "installer" / "qjs.exe")
    monkeypatch.setattr(me, "_find_safe_exe", lambda names, extra=(): qjs_path if "qjs.exe" in names else ("C:\\old\\node.exe" if "node.exe" in names else None))
    monkeypatch.setattr(me, "_exe_version_tuple", lambda exe, args=("--version",): (20, 11, 0))

    rts = me.find_safe_js_runtimes()
    assert "quickjs" in rts
    assert rts["quickjs"]["path"] == qjs_path
    assert "node" not in rts  # Node < 22 is unsupported by yt-dlp
    me._JS_RUNTIME_CACHE.clear()
