"""Core data models, enums, and default settings for NexusDM (IDM Clone)."""

from __future__ import annotations

from dataclasses import dataclass, field, asdict
from enum import Enum
from pathlib import Path
import time
import uuid
from typing import Any


class DownloadStatus(str, Enum):
    QUEUED = "Queued"
    CONNECTING = "Connecting"
    DOWNLOADING = "Downloading"
    PAUSED = "Paused"
    MERGING = "Merging"
    COMPLETED = "Complete"
    ERROR = "Error"
    CANCELLED = "Cancelled"


class CompletionAction(str, Enum):
    NONE = "Do nothing"
    OPEN_FILE = "Open file"
    OPEN_FOLDER = "Open folder"
    RUN_AV_SCAN = "Run antivirus scan"
    SLEEP = "Sleep PC"
    SHUTDOWN = "Shut down PC"


class MediaType(str, Enum):
    DIRECT = "direct"
    HLS = "hls"
    DASH = "dash"
    YTDLP = "ytdlp"


class DuplicateAction(str, Enum):
    RENAME = "rename"
    OVERWRITE = "overwrite"
    SKIP = "skip"


@dataclass
class SegmentState:
    """Represents a single dynamic byte-range segment of a download."""

    index: int
    start_byte: int
    end_byte: int  # Inclusive; -1 indicates unknown total length (single stream)
    downloaded_bytes: int = 0
    status: str = "pending"  # pending | downloading | completed | paused | error
    speed_bps: float = 0.0
    error: str = ""

    @property
    def total_bytes(self) -> int:
        if self.end_byte < 0:
            return -1
        return max(0, self.end_byte - self.start_byte + 1)

    @property
    def remaining_bytes(self) -> int:
        if self.end_byte < 0:
            return -1
        return max(0, self.total_bytes - self.downloaded_bytes)

    @property
    def current_offset(self) -> int:
        return self.start_byte + self.downloaded_bytes

    @property
    def is_complete(self) -> bool:
        if self.end_byte < 0:
            return self.status == "completed"
        return self.downloaded_bytes >= self.total_bytes and self.total_bytes > 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SegmentState:
        return cls(
            index=int(data["index"]),
            start_byte=int(data["start_byte"]),
            end_byte=int(data["end_byte"]),
            downloaded_bytes=int(data.get("downloaded_bytes", 0)),
            status=str(data.get("status", "pending")),
            speed_bps=float(data.get("speed_bps", 0.0)),
            error=str(data.get("error", "")),
        )


@dataclass
class Category:
    """IDM download category mapped to file extensions and default save folder."""

    id: str
    name: str
    extensions: list[str]
    save_dir: str
    is_system: bool = True

    def matches_extension(self, ext: str) -> bool:
        clean = ext.lower().lstrip(".")
        return clean in {e.lower().lstrip(".") for e in self.extensions}

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Category:
        return cls(
            id=str(data["id"]),
            name=str(data["name"]),
            extensions=list(data.get("extensions", [])),
            save_dir=str(data.get("save_dir", "")),
            is_system=bool(data.get("is_system", False)),
        )


@dataclass
class QueueConfig:
    """Download queue configuration with concurrency limit and scheduler settings."""

    id: str
    name: str
    max_concurrent: int = 4
    is_running: bool = False
    schedule_enabled: bool = False
    start_time: str = "02:00"  # HH:MM 24h
    stop_enabled: bool = False
    stop_time: str = "06:00"
    days_of_week: list[int] = field(default_factory=lambda: [0, 1, 2, 3, 4, 5, 6])  # 0=Mon..6=Sun
    completion_action: str = CompletionAction.NONE.value
    is_system: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> QueueConfig:
        return cls(
            id=str(data["id"]),
            name=str(data["name"]),
            max_concurrent=max(1, int(data.get("max_concurrent", 4))),
            is_running=bool(data.get("is_running", False)),
            schedule_enabled=bool(data.get("schedule_enabled", False)),
            start_time=str(data.get("start_time", "02:00")),
            stop_enabled=bool(data.get("stop_enabled", False)),
            stop_time=str(data.get("stop_time", "06:00")),
            days_of_week=list(data.get("days_of_week", [0, 1, 2, 3, 4, 5, 6])),
            completion_action=str(data.get("completion_action", CompletionAction.NONE.value)),
            is_system=bool(data.get("is_system", False)),
        )


@dataclass
class GrabberProject:
    """Saved Site Grabber crawl configuration and discovered URLs."""

    id: str
    name: str
    start_url: str
    template: str = "custom"
    max_depth: int = 2
    same_domain_only: bool = True
    include_extensions: list[str] = field(default_factory=list)
    exclude_patterns: list[str] = field(default_factory=list)
    save_dir: str = ""
    discovered_urls: list[str] = field(default_factory=list)
    created_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> GrabberProject:
        return cls(
            id=str(data["id"]),
            name=str(data["name"]),
            start_url=str(data["start_url"]),
            template=str(data.get("template", "custom")),
            max_depth=int(data.get("max_depth", 2)),
            same_domain_only=bool(data.get("same_domain_only", True)),
            include_extensions=list(data.get("include_extensions", [])),
            exclude_patterns=list(data.get("exclude_patterns", [])),
            save_dir=str(data.get("save_dir", "")),
            discovered_urls=list(data.get("discovered_urls", [])),
            created_at=float(data.get("created_at", time.time())),
        )


@dataclass
class DownloadItem:
    """Complete persistent model for a single download task."""

    id: str = field(default_factory=lambda: str(uuid.uuid4()))
    url: str = ""
    final_url: str = ""
    filename: str = ""
    save_dir: str = ""
    category_id: str = "general"
    queue_id: str = "main"
    status: str = DownloadStatus.QUEUED.value
    total_size: int = -1
    downloaded_size: int = 0
    resumable: bool = False
    connections: int = 8
    segments: list[SegmentState] = field(default_factory=list)
    headers: dict[str, str] = field(default_factory=dict)
    mime_type: str = ""
    media_type: str = MediaType.DIRECT.value
    media_format_id: str = ""
    media_info: dict[str, Any] = field(default_factory=dict)
    speed_bps: float = 0.0
    avg_speed_bps: float = 0.0
    eta_seconds: float = -1.0
    speed_limit_kbps: int = 0  # 0 = inherit global limit (or unlimited)
    speed_limiter_enabled: bool = False
    completion_action: str = CompletionAction.NONE.value
    description: str = ""
    error_message: str = ""
    created_at: float = field(default_factory=time.time)
    completed_at: float | None = None
    retry_count: int = 0
    temp_dir: str = ""
    referer_page: str = ""

    @property
    def target_path(self) -> Path:
        return Path(self.save_dir) / self.filename

    @property
    def progress_percent(self) -> float:
        if self.status == DownloadStatus.COMPLETED.value:
            return 100.0
        if self.total_size <= 0:
            return 0.0
        pct = min(99.5, max(0.0, (self.downloaded_size / self.total_size) * 100.0))
        if self.status == DownloadStatus.MERGING.value:
            return min(99.0, pct)
        return pct

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["segments"] = [s.to_dict() for s in self.segments]
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> DownloadItem:
        segments = [SegmentState.from_dict(s) for s in data.get("segments", [])]
        return cls(
            id=str(data.get("id", str(uuid.uuid4()))),
            url=str(data.get("url", "")),
            final_url=str(data.get("final_url", "")),
            filename=str(data.get("filename", "")),
            save_dir=str(data.get("save_dir", "")),
            category_id=str(data.get("category_id", "general")),
            queue_id=str(data.get("queue_id", "main")),
            status=str(data.get("status", DownloadStatus.QUEUED.value)),
            total_size=int(data.get("total_size", -1)),
            downloaded_size=int(data.get("downloaded_size", 0)),
            resumable=bool(data.get("resumable", False)),
            connections=max(1, int(data.get("connections", 8))),
            segments=segments,
            headers=dict(data.get("headers", {})),
            mime_type=str(data.get("mime_type", "")),
            media_type=str(data.get("media_type", MediaType.DIRECT.value)),
            media_format_id=str(data.get("media_format_id", "")),
            media_info=dict(data.get("media_info", {})),
            speed_bps=float(data.get("speed_bps", 0.0)),
            avg_speed_bps=float(data.get("avg_speed_bps", 0.0)),
            eta_seconds=float(data.get("eta_seconds", -1.0)),
            speed_limit_kbps=int(data.get("speed_limit_kbps", 0)),
            speed_limiter_enabled=bool(data.get("speed_limiter_enabled", False)),
            completion_action=str(data.get("completion_action", CompletionAction.NONE.value)),
            description=str(data.get("description", "")),
            error_message=str(data.get("error_message", "")),
            created_at=float(data.get("created_at", time.time())),
            completed_at=data.get("completed_at"),
            retry_count=int(data.get("retry_count", 0)),
            temp_dir=str(data.get("temp_dir", "")),
            referer_page=str(data.get("referer_page", "")),
        )


DEFAULT_CAPTURE_EXTENSIONS = [
    "3gp", "7z", "aac", "ace", "apk", "appimage", "arj", "avi", "bin", "bz2",
    "dmg", "doc", "docx", "epub", "exe", "flac", "flv", "gz", "iso", "lzh",
    "m4a", "m4v", "mkv", "mov", "mp3", "mp4", "mpa", "mpeg", "mpg", "msi",
    "msix", "ogg", "opus", "pdf", "ppt", "pptx", "qt", "r0*", "r1*", "ra",
    "rar", "rm", "rmvb", "rpm", "sea", "sit", "sitx", "tar", "tif", "tiff",
    "torrent", "wav", "webm", "wma", "wmv", "xls", "xlsx", "xz", "z", "zip",
]


def default_download_root() -> Path:
    return Path.home() / "Downloads" / "NexusDM"


def default_data_root() -> Path:
    import os
    local_app = os.environ.get("LOCALAPPDATA")
    if local_app:
        return Path(local_app) / "NexusDM"
    return Path.home() / ".nexusdm"


def default_categories(base_dir: Path | None = None) -> list[Category]:
    root = base_dir or default_download_root()
    return [
        Category(
            id="compressed",
            name="Compressed",
            extensions=["zip", "rar", "7z", "tar", "gz", "bz2", "xz", "iso", "cab", "z"],
            save_dir=str(root / "Compressed"),
            is_system=True,
        ),
        Category(
            id="documents",
            name="Documents",
            extensions=["pdf", "doc", "docx", "xls", "xlsx", "ppt", "pptx", "txt", "csv", "epub", "rtf"],
            save_dir=str(root / "Documents"),
            is_system=True,
        ),
        Category(
            id="music",
            name="Music",
            extensions=["mp3", "flac", "wav", "aac", "ogg", "m4a", "opus", "wma"],
            save_dir=str(root / "Music"),
            is_system=True,
        ),
        Category(
            id="programs",
            name="Programs",
            extensions=["exe", "msi", "msix", "bat", "cmd", "ps1", "apk", "dmg", "deb", "rpm"],
            save_dir=str(root / "Programs"),
            is_system=True,
        ),
        Category(
            id="video",
            name="Video",
            extensions=["mp4", "mkv", "webm", "avi", "mov", "flv", "wmv", "m4v", "ts", "m3u8", "mpd", "3gp"],
            save_dir=str(root / "Video"),
            is_system=True,
        ),
        Category(
            id="general",
            name="General",
            extensions=[],
            save_dir=str(root),
            is_system=True,
        ),
    ]


@dataclass
class AppSettings:
    """Application-wide settings mirroring IDM Options tabs."""

    # General & Integration
    start_with_windows: bool = False
    minimize_to_tray: bool = True
    show_drop_target: bool = False
    theme: str = "cyberpunk"  # cyberpunk | dark | light
    extension_ids: list[str] = field(default_factory=list)

    # Connection & Segmentation
    max_connections_per_download: int = 8
    min_split_size_kb: int = 128
    global_speed_limit_enabled: bool = False
    global_speed_limit_kbps: int = 2048
    max_retries: int = 4
    retry_delay_seconds: float = 2.0
    timeout_seconds: float = 30.0
    user_agent: str = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36"
    )

    # File Types & Browser Capture
    capture_extensions: list[str] = field(default_factory=lambda: list(DEFAULT_CAPTURE_EXTENSIONS))
    excluded_sites: list[str] = field(default_factory=list)
    min_auto_capture_kb: int = 0
    ytdlp_fallback_enabled: bool = True

    # Save To & Dialogs
    default_download_dir: str = field(default_factory=lambda: str(default_download_root()))
    temp_dir: str = field(default_factory=lambda: str(default_data_root() / "Temp"))
    show_download_info_dialog: bool = True
    show_progress_dialog: bool = True
    show_download_complete_dialog: bool = True
    close_progress_on_complete: bool = False
    duplicate_action: str = DuplicateAction.RENAME.value

    # Proxy
    proxy_mode: str = "none"  # none | system | manual
    proxy_url: str = ""
    proxy_username: str = ""
    proxy_password: str = ""

    # Antivirus
    av_scan_enabled: bool = False
    av_scanner_path: str = r"C:\Program Files\Windows Defender\MpCmdRun.exe"
    av_scanner_args: str = "-Scan -ScanType 3 -File {file}"

    # IPC
    ipc_port: int = 17432

    # UI Layout
    table_column_widths: list[int] = field(default_factory=list)
    tree_panel_width: int = 225

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> AppSettings:
        defaults = cls()
        kwargs: dict[str, Any] = {}
        for fld in defaults.__dataclass_fields__:
            if fld in data:
                kwargs[fld] = data[fld]
        return cls(**kwargs)
