"""Unit tests for utils.py."""

from pathlib import Path
import pytest

from idm_clone.models import DuplicateAction, default_categories
from idm_clone.utils import (
    expand_batch_pattern,
    format_bytes,
    format_eta,
    format_speed,
    infer_filename,
    match_category,
    parse_content_disposition,
    resolve_target_path,
    sanitize_filename,
)


def test_sanitize_filename_edge_cases():
    assert sanitize_filename("../../evil<name>?.zip") == "evil_name__.zip"
    assert sanitize_filename("CON.txt") == "_CON.txt"
    assert sanitize_filename("   . .  ") == "download"
    assert len(sanitize_filename("a" * 300 + ".mp4")) <= 200


def test_parse_content_disposition():
    assert parse_content_disposition("attachment; filename*=UTF-8''my%20video%20%281%29.mp4") == "my video (1).mp4"
    assert parse_content_disposition('attachment; filename="archive;v1.zip"') == "archive;v1.zip"
    assert parse_content_disposition("inline; filename=report.pdf") == "report.pdf"
    assert parse_content_disposition(None) is None


def test_infer_filename_and_category():
    fn = infer_filename("https://example.com/dl?id=9", content_type="application/pdf")
    assert fn == "dl.pdf"
    cats = default_categories()
    assert match_category("movie.mkv", cats).id == "video"
    assert match_category("setup.msi", cats).id == "programs"
    assert match_category("unknown.xyz", cats).id == "general"


def test_resolve_target_path_modes(tmp_path: Path):
    (tmp_path / "demo.zip").write_bytes(b"123")
    p1 = resolve_target_path(tmp_path, "demo.zip", DuplicateAction.RENAME.value)
    assert p1.name == "demo (1).zip"
    p2 = resolve_target_path(tmp_path, "demo.zip", DuplicateAction.OVERWRITE.value)
    assert p2.name == "demo.zip"


def test_expand_batch_pattern():
    assert expand_batch_pattern("https://ex.com/f_[01..03].zip") == [
        "https://ex.com/f_01.zip",
        "https://ex.com/f_02.zip",
        "https://ex.com/f_03.zip",
    ]
    assert expand_batch_pattern("https://ex.com/[1..5:2].bin") == [
        "https://ex.com/1.bin",
        "https://ex.com/3.bin",
        "https://ex.com/5.bin",
    ]
    assert expand_batch_pattern("https://ex.com/[a..c].png") == [
        "https://ex.com/a.png",
        "https://ex.com/b.png",
        "https://ex.com/c.png",
    ]
    with pytest.raises(ValueError):
        expand_batch_pattern("https://ex.com/[1..5:0].bin")


def test_formatters():
    assert format_bytes(-1) == "Unknown"
    assert format_bytes(1024) == "1.00 KB"
    assert format_speed(2048) == "2.00 KB/s"
    assert format_eta(125) == "2m 05s"
