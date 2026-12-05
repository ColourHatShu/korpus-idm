"""Utility helpers: filename parsing, sanitization, batch URL expansion, formatting."""

from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
import mimetypes
import os
from pathlib import Path
import re
import string
import sys
from urllib.parse import unquote, urlparse

from .models import Category, DuplicateAction, default_data_root

_INVALID_WIN_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_WINDOWS_RESERVED = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}

_EXT_FALLBACK_MAP = {
    "application/x-mpegurl": ".m3u8",
    "application/vnd.apple.mpegurl": ".m3u8",
    "application/dash+xml": ".mpd",
    "video/mp4": ".mp4",
    "video/webm": ".webm",
    "video/x-matroska": ".mkv",
    "audio/mpeg": ".mp3",
    "audio/mp4": ".m4a",
    "audio/flac": ".flac",
    "application/zip": ".zip",
    "application/x-7z-compressed": ".7z",
    "application/x-rar-compressed": ".rar",
    "application/pdf": ".pdf",
    "application/octet-stream": ".bin",
}

_BATCH_TOKEN_RE = re.compile(r"\[([0-9]+|[a-zA-Z])\.\.([0-9]+|[a-zA-Z])(?::([0-9]+))?\]")


def sanitize_filename(name: str, fallback: str = "download") -> str:
    """Sanitizes a filename safely for Windows and POSIX filesystems."""
    if not name:
        return fallback
    # Strip any directory components
    base = Path(name.replace("\\", "/")).name
    base = unquote(base).strip()
    base = _INVALID_WIN_CHARS.sub("_", base)
    base = base.rstrip(" .")
    if not base:
        base = fallback
    stem = Path(base).stem.upper()
    if stem in _WINDOWS_RESERVED:
        base = f"_{base}"
    if len(base) > 200:
        ext = Path(base).suffix[:20]
        base = base[: 200 - len(ext)] + ext
    return base


def parse_content_disposition(header_value: str | None) -> str | None:
    """Extracts filename from Content-Disposition (RFC 6266 / RFC 5987)."""
    if not header_value:
        return None

    # Prefer filename*=UTF-8''...
    m_ext = re.search(r"filename\*\s*=\s*([^;]+)", header_value, flags=re.IGNORECASE)
    if m_ext:
        raw = m_ext.group(1).strip().strip('"').strip("'")
        if "''" in raw:
            _, _, encoded = raw.partition("''")
            decoded = unquote(encoded)
            if decoded:
                return sanitize_filename(decoded)

    m_quoted = re.search(r'filename\s*=\s*"([^"]+)"', header_value, flags=re.IGNORECASE)
    if m_quoted:
        return sanitize_filename(m_quoted.group(1))

    m_plain = re.search(r"filename\s*=\s*([^;\s]+)", header_value, flags=re.IGNORECASE)
    if m_plain:
        return sanitize_filename(m_plain.group(1).strip('"').strip("'"))

    return None


def infer_filename(
    url: str,
    content_disposition: str | None = None,
    content_type: str | None = None,
    suggested_name: str | None = None,
) -> str:
    """Determines the best safe filename from headers, suggestion, or URL."""
    cd_name = parse_content_disposition(content_disposition)
    if cd_name:
        return cd_name

    if suggested_name:
        clean = sanitize_filename(suggested_name)
        if clean:
            return clean

    parsed = urlparse(url)
    path_name = Path(unquote(parsed.path)).name
    clean_url_name = sanitize_filename(path_name, fallback="") if path_name else ""

    mime_clean = (content_type or "").split(";")[0].strip().lower()
    guessed_ext = _EXT_FALLBACK_MAP.get(mime_clean) or mimetypes.guess_extension(mime_clean) or ""
    if guessed_ext == ".jpe":
        guessed_ext = ".jpg"

    if clean_url_name:
        if "." not in clean_url_name and guessed_ext:
            return f"{clean_url_name}{guessed_ext}"
        return clean_url_name

    return f"download{guessed_ext or '.bin'}"


def match_category(filename: str, categories: list[Category]) -> Category | None:
    """Matches a filename's extension to the configured IDM categories."""
    ext = Path(filename).suffix.lower().lstrip(".")
    if ext:
        for cat in categories:
            if cat.matches_extension(ext):
                return cat
    for cat in categories:
        if cat.id == "general":
            return cat
    return categories[0] if categories else None


def resolve_target_path(
    save_dir: str | Path,
    filename: str,
    duplicate_action: str = DuplicateAction.RENAME.value,
) -> Path:
    """Resolves the destination Path according to duplicate handling policy."""
    directory = Path(save_dir)
    directory.mkdir(parents=True, exist_ok=True)
    clean_name = sanitize_filename(filename)
    candidate = directory / clean_name
    if not candidate.exists() or duplicate_action == DuplicateAction.OVERWRITE.value:
        return candidate
    if duplicate_action == DuplicateAction.SKIP.value:
        return candidate

    stem = Path(clean_name).stem
    suffix = Path(clean_name).suffix
    counter = 1
    while True:
        alt = directory / f"{stem} ({counter}){suffix}"
        if not alt.exists():
            return alt
        counter += 1


def expand_batch_pattern(pattern: str, max_urls: int = 2000) -> list[str]:
    """
    Expands IDM-style wildcard batch URL patterns such as:
      https://example.com/file_[01..10].zip
      https://example.com/part_[a..f]_[1..5:2].bin
    """
    pattern = pattern.strip()
    if not pattern:
        return []

    match = _BATCH_TOKEN_RE.search(pattern)
    if not match:
        return [pattern]

    start_tok, end_tok, step_tok = match.group(1), match.group(2), match.group(3)
    step = int(step_tok) if step_tok else 1
    if step <= 0:
        raise ValueError("Batch step must be positive.")

    replacements: list[str] = []
    if start_tok.isdigit() and end_tok.isdigit():
        width = max(len(start_tok), len(end_tok)) if (len(start_tok) > 1 and start_tok.startswith("0")) or (len(end_tok) > 1 and end_tok.startswith("0")) else 0
        start_num = int(start_tok)
        end_num = int(end_tok)
        if end_num >= start_num:
            vals = range(start_num, end_num + 1, step)
        else:
            vals = range(start_num, end_num - 1, -step)
        for v in vals:
            replacements.append(f"{v:0{width}d}" if width else str(v))
            if len(replacements) > max_urls:
                raise ValueError(f"Batch expansion exceeds {max_urls} URLs.")
    elif start_tok.isalpha() and end_tok.isalpha() and len(start_tok) == 1 and len(end_tok) == 1:
        alphabet = string.ascii_lowercase if start_tok.islower() else string.ascii_uppercase
        if start_tok not in alphabet or end_tok not in alphabet:
            raise ValueError("Batch character range must match case (a..z or A..Z).")
        i1, i2 = alphabet.index(start_tok), alphabet.index(end_tok)
        if i2 >= i1:
            seq = alphabet[i1 : i2 + 1 : step]
        else:
            seq = alphabet[i1 : (i2 - 1 if i2 > 0 else None) : -step]
        replacements = list(seq)
    else:
        raise ValueError(f"Invalid batch wildcard range: [{start_tok}..{end_tok}]")

    results: list[str] = []
    prefix = pattern[: match.start()]
    suffix = pattern[match.end() :]
    for rep in replacements:
        sub = f"{prefix}{rep}{suffix}"
        for expanded in expand_batch_pattern(sub, max_urls=max_urls):
            results.append(expanded)
            if len(results) > max_urls:
                raise ValueError(f"Batch expansion exceeds {max_urls} URLs.")
    return results


def format_bytes(num_bytes: int | float | None) -> str:
    if num_bytes is None or num_bytes < 0:
        return "Unknown"
    val = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if val < 1024.0 or unit == "TB":
            return f"{val:.2f} {unit}" if unit != "B" else f"{int(val)} B"
        val /= 1024.0
    return f"{val:.2f} TB"


def format_speed(bps: float | None) -> str:
    if not bps or bps <= 0:
        return "0 B/s"
    return f"{format_bytes(bps)}/s"


def format_eta(seconds: float | None) -> str:
    if seconds is None or seconds < 0:
        return "—"
    sec = int(round(seconds))
    if sec < 60:
        return f"{sec}s"
    mins, sec = divmod(sec, 60)
    if mins < 60:
        return f"{mins}m {sec:02d}s"
    hrs, mins = divmod(mins, 60)
    if hrs < 24:
        return f"{hrs}h {mins:02d}m {sec:02d}s"
    days, hrs = divmod(hrs, 24)
    return f"{days}d {hrs}h"


def clean_subprocess_env() -> dict[str, str]:
    """
    Returns an environment dict suitable for launching external programs (browsers, explorers)
    from a PyInstaller-frozen app without leaking _MEIPASS/_internal DLL paths onto child PATH.
    """
    env = os.environ.copy()
    meipass = getattr(sys, "_MEIPASS", None)
    blocked = set()
    if meipass:
        blocked.add(os.path.normcase(os.path.abspath(str(meipass))))
    if getattr(sys, "frozen", False):
        exe_dir = Path(sys.executable).resolve().parent
        blocked.add(os.path.normcase(str(exe_dir)))
        blocked.add(os.path.normcase(str(exe_dir / "_internal")))

    if blocked and "PATH" in env:
        parts = [
            p for p in env["PATH"].split(os.pathsep)
            if p and os.path.normcase(os.path.abspath(p)) not in blocked
        ]
        env["PATH"] = os.pathsep.join(parts)

    env.pop("_MEIPASS2", None)
    return env


def get_log_file_path() -> Path:
    """Returns the persistent diagnostics log file path under the app data root."""
    log_dir = default_data_root() / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    return log_dir / "korpus.log"


def get_app_logger() -> logging.Logger:
    """Returns the shared rotating file logger for Korpus IDM diagnostics."""
    logger = logging.getLogger("korpus_idm")
    if logger.handlers:
        return logger
    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    try:
        handler = RotatingFileHandler(
            get_log_file_path(),
            maxBytes=2_000_000,
            backupCount=3,
            encoding="utf-8",
        )
        handler.setLevel(logging.DEBUG)
        handler.setFormatter(
            logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
        )
        logger.addHandler(handler)
    except OSError:
        logger.addHandler(logging.NullHandler())
    return logger
