"""IDM Site Grabber (Website Spider) for crawling and batch-filtering files from a site."""

from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass
from pathlib import Path
import re
from typing import Awaitable, Callable
from urllib.parse import urljoin, urlparse

import aiohttp
from bs4 import BeautifulSoup

from .engine import _build_headers, _proxy_kwargs
from .models import AppSettings
from .utils import sanitize_filename

GRABBER_TEMPLATES: dict[str, dict] = {
    "pictures": {
        "label": "All pictures from the site",
        "extensions": ["jpg", "jpeg", "png", "gif", "webp", "svg", "bmp", "avif"],
    },
    "audio": {
        "label": "All audio files from the site",
        "extensions": ["mp3", "flac", "wav", "aac", "ogg", "m4a", "opus", "wma"],
    },
    "video": {
        "label": "All video files from the site",
        "extensions": ["mp4", "mkv", "webm", "avi", "mov", "flv", "m4v"],
    },
    "documents": {
        "label": "All documents (PDF, Office, eBooks)",
        "extensions": ["pdf", "doc", "docx", "xls", "xlsx", "ppt", "pptx", "epub", "txt"],
    },
    "archives": {
        "label": "All compressed archives",
        "extensions": ["zip", "rar", "7z", "tar", "gz", "iso"],
    },
    "website": {
        "label": "Complete web pages & assets",
        "extensions": ["html", "htm", "css", "js", "png", "jpg", "jpeg", "gif", "svg", "webp"],
    },
    "custom": {
        "label": "Custom file filter",
        "extensions": [],
    },
}


@dataclass
class DiscoveredResource:
    url: str
    filename: str
    extension: str
    source_page: str
    depth: int


@dataclass
class GrabberProgress:
    pages_crawled: int
    queued_pages: int
    discovered_count: int
    current_url: str
    finished: bool = False


GrabberCallback = Callable[[GrabberProgress, DiscoveredResource | None], Awaitable[None] | None]


class SiteGrabber:
    """Async BFS site spider mirroring IDM's 4-step Site Grabber."""

    def __init__(self, settings: AppSettings) -> None:
        self.settings = settings
        self._cancel_event = asyncio.Event()

    def cancel(self) -> None:
        self._cancel_event.set()

    @staticmethod
    def _matches_domain(start_host: str, candidate_host: str, mode: str) -> bool:
        if mode == "any":
            return True
        if mode == "subdomains":
            return candidate_host == start_host or candidate_host.endswith("." + start_host)
        return candidate_host == start_host

    @staticmethod
    def _is_excluded(url: str, exclude_patterns: list[str]) -> bool:
        for pat in exclude_patterns:
            pat = pat.strip()
            if not pat:
                continue
            try:
                if re.search(pat, url, flags=re.IGNORECASE):
                    return True
            except re.error:
                if pat.lower() in url.lower():
                    return True
        return False

    async def crawl(
        self,
        start_url: str,
        max_depth: int = 2,
        max_pages: int = 200,
        domain_mode: str = "same",  # same | subdomains | any
        include_extensions: list[str] | None = None,
        exclude_patterns: list[str] | None = None,
        on_update: GrabberCallback | None = None,
    ) -> list[DiscoveredResource]:
        self._cancel_event.clear()
        parsed_start = urlparse(start_url)
        start_host = (parsed_start.hostname or "").lower()
        allowed_exts = {e.lower().lstrip(".") for e in (include_extensions or []) if e.strip()}
        excludes = exclude_patterns or []

        visited_pages: set[str] = set()
        seen_files: set[str] = set()
        discovered: list[DiscoveredResource] = []
        queue: deque[tuple[str, int]] = deque([(start_url.split("#", 1)[0], 0)])

        headers = _build_headers(self.settings)
        proxy_kw = _proxy_kwargs(self.settings)
        timeout = aiohttp.ClientTimeout(total=self.settings.timeout_seconds)

        async def emit(prog: GrabberProgress, res: DiscoveredResource | None = None) -> None:
            if on_update:
                r = on_update(prog, res)
                if asyncio.iscoroutine(r):
                    await r

        async with aiohttp.ClientSession(
            timeout=timeout, trust_env=(self.settings.proxy_mode == "system")
        ) as session:
            while queue and len(visited_pages) < max_pages and not self._cancel_event.is_set():
                page_url, depth = queue.popleft()
                if page_url in visited_pages:
                    continue
                visited_pages.add(page_url)

                await emit(
                    GrabberProgress(
                        pages_crawled=len(visited_pages),
                        queued_pages=len(queue),
                        discovered_count=len(discovered),
                        current_url=page_url,
                    )
                )

                try:
                    async with session.get(page_url, headers=headers, allow_redirects=True, **proxy_kw) as resp:
                        if resp.status >= 400:
                            continue
                        ctype = resp.headers.get("Content-Type", "").lower()
                        if "html" not in ctype and "xhtml" not in ctype:
                            # Direct file URL encountered at root or link
                            ext = Path(urlparse(str(resp.url)).path).suffix.lower().lstrip(".")
                            if (not allowed_exts or ext in allowed_exts) and str(resp.url) not in seen_files:
                                seen_files.add(str(resp.url))
                                res = DiscoveredResource(
                                    url=str(resp.url),
                                    filename=sanitize_filename(Path(urlparse(str(resp.url)).path).name or "file"),
                                    extension=ext,
                                    source_page=page_url,
                                    depth=depth,
                                )
                                discovered.append(res)
                                await emit(
                                    GrabberProgress(len(visited_pages), len(queue), len(discovered), page_url),
                                    res,
                                )
                            continue
                        html = await resp.text(errors="replace")
                        base_url = str(resp.url)
                except (aiohttp.ClientError, asyncio.TimeoutError):
                    continue

                soup = BeautifulSoup(html, "html.parser")
                raw_links: list[tuple[str, bool]] = []  # (url, is_nav_candidate)

                for a in soup.find_all("a", href=True):
                    raw_links.append((a["href"], True))
                for img in soup.find_all("img"):
                    if img.get("src"):
                        raw_links.append((img["src"], False))
                for media in soup.find_all(["video", "audio", "source"]):
                    if media.get("src"):
                        raw_links.append((media["src"], False))
                for lnk in soup.find_all("link", href=True):
                    raw_links.append((lnk["href"], False))
                for sc in soup.find_all("script", src=True):
                    raw_links.append((sc["src"], False))

                for raw_href, is_nav in raw_links:
                    raw_href = (raw_href or "").strip()
                    if not raw_href or raw_href.startswith(("javascript:", "mailto:", "tel:", "data:", "#")):
                        continue
                    abs_url = urljoin(base_url, raw_href).split("#", 1)[0]
                    p = urlparse(abs_url)
                    if p.scheme not in ("http", "https"):
                        continue
                    if self._is_excluded(abs_url, excludes):
                        continue

                    host = (p.hostname or "").lower()
                    ext = Path(p.path).suffix.lower().lstrip(".")

                    # Enqueue HTML pages for further crawl if within depth & domain
                    is_page_like = is_nav and (ext in ("", "html", "htm", "php", "asp", "aspx", "jsp"))
                    if (
                        is_page_like
                        and depth < max_depth
                        and abs_url not in visited_pages
                        and self._matches_domain(start_host, host, domain_mode)
                    ):
                        queue.append((abs_url, depth + 1))

                    # Respect domain scope for all discovered resources
                    if not self._matches_domain(start_host, host, domain_mode):
                        continue

                    matches = (ext in allowed_exts) if allowed_exts else bool(ext)
                    if matches and abs_url not in seen_files:
                        seen_files.add(abs_url)
                        fname = sanitize_filename(Path(p.path).name or f"resource.{ext or 'bin'}")
                        res = DiscoveredResource(
                            url=abs_url,
                            filename=fname,
                            extension=ext,
                            source_page=base_url,
                            depth=depth,
                        )
                        discovered.append(res)
                        await emit(
                            GrabberProgress(len(visited_pages), len(queue), len(discovered), base_url),
                            res,
                        )

        await emit(
            GrabberProgress(
                pages_crawled=len(visited_pages),
                queued_pages=len(queue),
                discovered_count=len(discovered),
                current_url="",
                finished=True,
            )
        )
        return discovered
