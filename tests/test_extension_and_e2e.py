"""QA checks for MV3 extension integrity, JS syntax, and real Native Messaging subprocess E2E."""

import json
import os
from pathlib import Path
import re
import subprocess
import sys

from PIL import Image
import pytest

from idm_clone.ipc import IPCServer
from idm_clone.native_host import read_native_message, write_native_message


def test_mv3_extension_structure_and_rules():
    ext_dir = Path(__file__).resolve().parent.parent / "extension"
    manifest = json.loads((ext_dir / "manifest.json").read_text(encoding="utf-8"))

    assert manifest["manifest_version"] == 3
    assert "cookies" in manifest["permissions"]
    assert "tabs" in manifest["permissions"]
    assert "nativeMessaging" in manifest["permissions"]
    assert "downloads" in manifest["permissions"]
    assert "webRequest" in manifest["permissions"]
    assert manifest["background"]["service_worker"] == "background/service-worker.js"
    assert "action" in manifest

    # Verify icons exist and match declared sizes
    for sz_str, rel in manifest["icons"].items():
        p = ext_dir / rel
        assert p.exists(), f"Missing icon: {p}"
        with Image.open(p) as im:
            assert im.size == (int(sz_str), int(sz_str))

    # Verify JS files pass node --check and avoid .then() / eval()
    for js_file in ext_dir.rglob("*.js"):
        src = js_file.read_text(encoding="utf-8")
        assert ".then(" not in src, f"Found .then() chain in {js_file}"
        assert "eval(" not in src, f"Found eval() in {js_file}"
        assert "new Function(" not in src, f"Found new Function() in {js_file}"
        res = subprocess.run(["node", "--check", str(js_file)], capture_output=True, text=True)
        assert res.returncode == 0, f"Syntax error in {js_file}: {res.stderr}"

    # Verify HTML files have no inline script blocks or inline event handlers
    for html_file in ext_dir.rglob("*.html"):
        html = html_file.read_text(encoding="utf-8")
        assert not re.search(r"<script(?![^>]*\bsrc=)[^>]*>", html, re.IGNORECASE)
        assert not re.search(r"\son(click|change|input|load|submit)=", html, re.IGNORECASE)


@pytest.mark.asyncio
async def test_native_host_subprocess_e2e(tmp_path: Path, monkeypatch):
    received = []

    async def on_add(p):
        received.append(p)
        return {"accepted": p.get("url")}

    async def on_batch(p):
        return {"count": len(p.get("urls", []))}

    async def on_status():
        return {"activeCount": 0}

    # Point default data root via LOCALAPPDATA override so subprocess reads our test ipc_state.json
    nexus_dir = tmp_path / "NexusDM"
    nexus_dir.mkdir(parents=True, exist_ok=True)
    srv = IPCServer(on_add, on_batch, on_status, port=0, data_root=nexus_dir)
    await srv.start()

    try:
        env = os.environ.copy()
        env["LOCALAPPDATA"] = str(tmp_path)
        env["PYTHONPATH"] = str(Path(__file__).resolve().parent.parent)

        proc = subprocess.Popen(
            [sys.executable, "-m", "idm_clone.native_host"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        )
        assert proc.stdin and proc.stdout

        write_native_message(proc.stdin, {"action": "ping"})
        write_native_message(
            proc.stdin,
            {"action": "add_download", "url": "https://example.com/video.mp4", "filename": "video.mp4"},
        )
        proc.stdin.close()

        # Run stdout reads in thread while asyncio event loop continues serving IPCServer!
        import asyncio

        def _read_two():
            r1 = read_native_message(proc.stdout)
            r2 = read_native_message(proc.stdout)
            proc.wait(timeout=5)
            return r1, r2

        r1, r2 = await asyncio.to_thread(_read_two)
        assert proc.returncode == 0, proc.stderr.read().decode("utf-8", errors="replace")
        assert r1["ok"] is True and r1["appRunning"] is True
        assert r2["ok"] is True and r2["accepted"] == "https://example.com/video.mp4"
        assert len(received) == 1
    finally:
        await srv.stop()
