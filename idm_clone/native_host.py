"""
Chrome/Edge Native Messaging host for NexusDM.
Reads 4-byte little-endian length-prefixed JSON from stdin and responds on stdout.
Automatically launches the NexusDM desktop app if it isn't running yet.
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import time
from typing import Any, BinaryIO

from .ipc import read_ipc_state, send_ipc_request


def read_native_message(stream: BinaryIO) -> dict[str, Any] | None:
    raw_len = stream.read(4)
    if not raw_len or len(raw_len) < 4:
        return None
    msg_len = struct.unpack("<I", raw_len)[0]
    if msg_len == 0 or msg_len > 16 * 1024 * 1024:
        return None
    payload = stream.read(msg_len)
    if len(payload) < msg_len:
        return None
    return json.loads(payload.decode("utf-8"))


def write_native_message(stream: BinaryIO, message: dict[str, Any]) -> None:
    encoded = json.dumps(message, ensure_ascii=False).encode("utf-8")
    stream.write(struct.pack("<I", len(encoded)))
    stream.write(encoded)
    stream.flush()


def _project_root() -> Path:
    return Path(__file__).resolve().parent.parent


def _launch_via_explorer(exe_path: Path, cwd: Path) -> bool:
    """
    Launches the desktop app through Windows Explorer ShellWindows COM automation so it
    does NOT inherit Chrome's ProcessRedirectionTrustPolicy (RedirectionGuard) mitigation.
    """
    if os.name != "nt":
        return False
    try:
        import pythoncom
        import win32com.client

        pythoncom.CoInitialize()
        try:
            shell_windows = win32com.client.Dispatch("Shell.Application").Windows()
            # SWC_DESKTOP = 8, SWFO_NEEDDISPATCH = 1
            desktop = shell_windows.FindWindowSW(0, 0, 8, 0, 1)
            if desktop is not None:
                desktop.Document.Application.ShellExecute(str(exe_path), "", str(cwd), "open", 1)
                return True
        finally:
            pythoncom.CoUninitialize()
    except Exception:
        pass
    return False


def _launch_desktop_app() -> None:
    creationflags = 0
    if os.name == "nt":
        creationflags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP

    if getattr(sys, "frozen", False):
        app_exe = Path(sys.executable).resolve().parent / "NexusDM.exe"
        if app_exe.exists():
            if _launch_via_explorer(app_exe, app_exe.parent):
                return
            subprocess.Popen(
                [str(app_exe)],
                cwd=str(app_exe.parent),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL,
                creationflags=creationflags,
            )
            return

    root = _project_root()
    entry = root / "run_idm.py"
    if not entry.exists():
        return

    py_exe = Path(sys.executable)
    pyw = py_exe.with_name("pythonw.exe")
    runner = str(pyw if pyw.exists() else py_exe)

    subprocess.Popen(
        [runner, str(entry)],
        cwd=str(root),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        stdin=subprocess.DEVNULL,
        creationflags=creationflags,
    )


async def ensure_app_running(data_root: Path | None = None, wait_seconds: float = 8.0) -> bool:
    try:
        res = await send_ipc_request("GET", "/ping", data_root=data_root, timeout_seconds=1.0)
        if res.get("ok"):
            return True
    except Exception:
        pass

    _launch_desktop_app()
    deadline = time.monotonic() + wait_seconds
    while time.monotonic() < deadline:
        await asyncio.sleep(0.25)
        if read_ipc_state(data_root) is None:
            continue
        try:
            res = await send_ipc_request("GET", "/ping", data_root=data_root, timeout_seconds=1.0)
            if res.get("ok"):
                return True
        except Exception:
            pass
    return False


async def handle_native_command(msg: dict[str, Any], data_root: Path | None = None) -> dict[str, Any]:
    action = str(msg.get("action", "")).lower()

    if action == "ping":
        try:
            res = await send_ipc_request("GET", "/ping", data_root=data_root, timeout_seconds=1.5)
            return {"ok": True, "appRunning": True, **res}
        except Exception:
            return {"ok": True, "appRunning": False, "host": "NexusDM Native Host"}

    if action == "launch_app":
        started = await ensure_app_running(data_root=data_root)
        return {"ok": started, "appRunning": started}

    if action == "get_status":
        try:
            res = await send_ipc_request("GET", "/status", data_root=data_root, timeout_seconds=2.0)
            return {"ok": True, "appRunning": True, **res}
        except Exception as exc:
            return {"ok": False, "appRunning": False, "error": str(exc)}

    if action == "add_download":
        if not await ensure_app_running(data_root=data_root):
            return {"ok": False, "error": "Could not launch NexusDM desktop application."}
        return await send_ipc_request("POST", "/add", payload=msg, data_root=data_root, timeout_seconds=10.0)

    if action == "add_batch":
        if not await ensure_app_running(data_root=data_root):
            return {"ok": False, "error": "Could not launch NexusDM desktop application."}
        return await send_ipc_request("POST", "/batch", payload=msg, data_root=data_root, timeout_seconds=10.0)

    if action == "probe_video":
        url = str(msg.get("url", "")).strip()
        if not url:
            return {"ok": False, "error": "Missing url"}
        try:
            res = await send_ipc_request("POST", "/probe_video", payload=msg, data_root=data_root, timeout_seconds=20.0)
            return res
        except Exception:
            # App closed: run probe directly without forcing GUI window open prematurely
            from .media_engine import probe_ytdlp

            headers = dict(msg.get("headers") or {})
            cookie_data = str(msg.get("cookieData") or "")
            info = await probe_ytdlp(url, headers=headers or None, cookie_data=cookie_data)
            return {"ok": True, **info}

    return {"ok": False, "error": f"Unknown action: {action}"}


def main() -> int:
    if "--install-host" in sys.argv:
        from .install_native_host import install_native_messaging_host

        install_native_messaging_host()
        return 0
    if "--uninstall-host" in sys.argv:
        from .install_native_host import uninstall_native_messaging_host

        uninstall_native_messaging_host()
        return 0

    if os.name == "nt":
        import msvcrt

        msvcrt.setmode(sys.stdin.fileno(), os.O_BINARY)
        msvcrt.setmode(sys.stdout.fileno(), os.O_BINARY)

    stdin = sys.stdin.buffer
    stdout = sys.stdout.buffer
    while True:
        try:
            msg = read_native_message(stdin)
        except Exception as exc:
            write_native_message(stdout, {"ok": False, "error": str(exc)})
            break
        if msg is None:
            break
        try:
            resp = asyncio.run(handle_native_command(msg))
        except Exception as exc:
            resp = {"ok": False, "error": str(exc)}
        write_native_message(stdout, resp)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
