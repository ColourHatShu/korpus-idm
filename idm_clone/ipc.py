"""Authenticated local loopback IPC bridge between Native Messaging host and desktop app."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import secrets
from typing import Any, Awaitable, Callable

import aiohttp
from aiohttp import web

from . import __version__
from .models import default_data_root

IPC_STATE_FILENAME = "ipc_state.json"


def ipc_state_path(data_root: Path | None = None) -> Path:
    root = data_root or default_data_root()
    root.mkdir(parents=True, exist_ok=True)
    return root / IPC_STATE_FILENAME


def write_ipc_state(port: int, token: str, data_root: Path | None = None) -> Path:
    p = ipc_state_path(data_root)
    payload = {"host": "127.0.0.1", "port": int(port), "token": token}
    p.write_text(json.dumps(payload), encoding="utf-8")
    return p


def read_ipc_state(data_root: Path | None = None) -> dict[str, Any] | None:
    p = ipc_state_path(data_root)
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None


def remove_ipc_state(data_root: Path | None = None) -> None:
    p = ipc_state_path(data_root)
    try:
        if p.exists():
            p.unlink()
    except OSError:
        pass


class IPCServer:
    """Loopback HTTP/JSON server handling extension/native-host download commands."""

    def __init__(
        self,
        on_add_download: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]],
        on_add_batch: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]],
        on_get_status: Callable[[], Awaitable[dict[str, Any]]],
        on_probe_video: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]] | None = None,
        port: int = 17432,
        data_root: Path | None = None,
        token: str | None = None,
    ) -> None:
        self.on_add_download = on_add_download
        self.on_add_batch = on_add_batch
        self.on_get_status = on_get_status
        self.on_probe_video = on_probe_video
        self.requested_port = port
        self.actual_port = port
        self.data_root = data_root
        self.token = token or secrets.token_urlsafe(32)
        self._runner: web.AppRunner | None = None
        self._site: web.TCPSite | None = None

    def _authorized(self, request: web.Request) -> bool:
        hdr = request.headers.get("X-NexusDM-Token", "")
        return bool(hdr) and secrets.compare_digest(hdr, self.token)

    async def _handle_ping(self, request: web.Request) -> web.Response:
        if not self._authorized(request):
            return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)
        return web.json_response({"ok": True, "app": "Korpus IDM", "version": __version__})

    async def _handle_status(self, request: web.Request) -> web.Response:
        if not self._authorized(request):
            return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)
        data = await self.on_get_status()
        return web.json_response({"ok": True, **data})

    async def _handle_add(self, request: web.Request) -> web.Response:
        if not self._authorized(request):
            return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)
        try:
            payload = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "Invalid JSON"}, status=400)
        res = await self.on_add_download(payload)
        return web.json_response({"ok": True, **res})

    async def _handle_batch(self, request: web.Request) -> web.Response:
        if not self._authorized(request):
            return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)
        try:
            payload = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "Invalid JSON"}, status=400)
        res = await self.on_add_batch(payload)
        return web.json_response({"ok": True, **res})

    async def _handle_probe_video(self, request: web.Request) -> web.Response:
        if not self._authorized(request):
            return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)
        if not self.on_probe_video:
            return web.json_response({"ok": False, "error": "Video probe not configured"}, status=501)
        try:
            payload = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "Invalid JSON"}, status=400)
        res = await self.on_probe_video(payload)
        return web.json_response({"ok": True, **res})

    async def start(self) -> int:
        app = web.Application()
        app.router.add_get("/ping", self._handle_ping)
        app.router.add_get("/status", self._handle_status)
        app.router.add_post("/add", self._handle_add)
        app.router.add_post("/batch", self._handle_batch)
        app.router.add_post("/probe_video", self._handle_probe_video)

        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()

        try:
            self._site = web.TCPSite(self._runner, "127.0.0.1", self.requested_port)
            await self._site.start()
        except OSError:
            # Port busy -> bind ephemeral loopback port
            self._site = web.TCPSite(self._runner, "127.0.0.1", 0)
            await self._site.start()

        sockets = self._site._server.sockets  # type: ignore[union-attr]
        self.actual_port = int(sockets[0].getsockname()[1])

        write_ipc_state(self.actual_port, self.token, self.data_root)
        return self.actual_port

    async def stop(self) -> None:
        remove_ipc_state(self.data_root)
        if self._runner:
            await self._runner.cleanup()
            self._runner = None
            self._site = None


async def send_ipc_request(
    method: str,
    path: str,
    payload: dict[str, Any] | None = None,
    data_root: Path | None = None,
    timeout_seconds: float = 4.0,
) -> dict[str, Any]:
    """Sends an authenticated JSON request to the running NexusDM desktop IPC server."""
    state = read_ipc_state(data_root)
    if not state:
        raise ConnectionError("NexusDM desktop app is not running (no IPC state file).")

    url = f"http://{state['host']}:{state['port']}{path}"
    headers = {"X-NexusDM-Token": state["token"]}
    timeout = aiohttp.ClientTimeout(total=timeout_seconds)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        if method.upper() == "GET":
            async with session.get(url, headers=headers) as resp:
                data = await resp.json()
                if resp.status >= 400:
                    raise RuntimeError(data.get("error", f"HTTP {resp.status}"))
                return data
        else:
            async with session.post(url, headers=headers, json=payload or {}) as resp:
                data = await resp.json()
                if resp.status >= 400:
                    raise RuntimeError(data.get("error", f"HTTP {resp.status}"))
                return data
