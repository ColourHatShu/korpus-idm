"""PySide6 UI tests via pytest-qt covering MainWindow, Dialogs, SegmentedProgressBar, and DropTarget."""

from pathlib import Path
import time
import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QLabel

from idm_clone.models import DownloadItem, DownloadStatus, SegmentState
from idm_clone.storage import Database
from idm_clone.ui.app_controller import AppController
from idm_clone.ui.dialogs import (
    AddUrlDialog,
    BatchDownloadDialog,
    DownloadCompleteDialog,
    DownloadFileInfoDialog,
    DownloadProgressDialog,
    ExtensionSetupDialog,
    OptionsDialog,
    PropertiesDialog,
    SchedulerDialog,
    SiteGrabberDialog,
)
from idm_clone.ui.drop_target import DropTargetWidget
from idm_clone.ui.main_window import MainWindow
from idm_clone.ui.widgets import FuturisticProgressBar


@pytest.fixture
def ui_env(qtbot, tmp_path: Path):
    db = Database(tmp_path / "ui.db", default_dl_dir=tmp_path / "dl")
    s = db.get_settings()
    s.default_download_dir = str(tmp_path / "dl")
    s.temp_dir = str(tmp_path / "temp")
    s.show_progress_dialog = False
    s.minimize_to_tray = False
    db.save_settings(s)

    ctrl = AppController(db=db, data_root=tmp_path, enable_ipc=False)
    win = MainWindow(ctrl, enable_tray=False)
    qtbot.addWidget(win)
    win.show()
    try:
        yield win, ctrl, db
    finally:
        win._force_exit = True
        win.close()


def test_main_window_filtering_sorting_and_download_e2e(qtbot, ui_env, test_server):
    win, ctrl, db = ui_env

    # Add items across categories
    it_zip = ctrl.build_download_item(url=f"{test_server.base_url}/no_head.bin", filename="pack.zip")
    it_zip.total_size = 5000
    it_vid = ctrl.build_download_item(url=f"{test_server.base_url}/file.bin", filename="clip.mp4")
    it_vid.total_size = 100
    it_vid.status = DownloadStatus.COMPLETED.value
    ctrl.add_download(it_zip, start_now=False)
    ctrl.add_download(it_vid, start_now=False)

    assert win.table.rowCount() == 2

    # Search filter
    win.search_edit.setText("clip")
    assert win.table.rowCount() == 1
    assert win.table.item(0, win.COL_NAME).text() == "clip.mp4"
    win.search_edit.clear()
    assert win.table.rowCount() == 2

    # Numeric size sorting
    win.table.sortItems(win.COL_SIZE, Qt.SortOrder.AscendingOrder)
    assert win.table.item(0, win.COL_NAME).text() == "clip.mp4"
    assert win.table.item(1, win.COL_NAME).text() == "pack.zip"

    # Trigger live download from controller and wait for UI update
    ctrl.start_download(it_zip.id)
    qtbot.waitUntil(
        lambda: db.get_download(it_zip.id).status == DownloadStatus.COMPLETED.value,
        timeout=8000,
    )
    assert (Path(it_zip.save_dir) / it_zip.filename).exists()


def test_dialogs_and_custom_widgets(qtbot, ui_env, test_server):
    win, ctrl, db = ui_env

    # 1. AddUrlDialog
    add_dlg = AddUrlDialog(win, initial_url=f"{test_server.base_url}/file.bin")
    qtbot.addWidget(add_dlg)
    assert add_dlg.result_data()["url"].endswith("/file.bin")

    # 2. DownloadFileInfoDialog category auto-dir switch
    info_dlg = DownloadFileInfoDialog(
        ctrl,
        url=f"{test_server.base_url}/file.bin",
        filename="archive.zip",
        total_size=2_000_000,
        resumable=True,
        parent=win,
    )
    qtbot.addWidget(info_dlg)
    assert "Compressed" in info_dlg.dir_edit.text()
    idx_vid = info_dlg.category_combo.findData("video")
    info_dlg.category_combo.setCurrentIndex(idx_vid)
    assert "Video" in info_dlg.dir_edit.text()
    info_dlg._finalize(start_now=False)
    assert info_dlg.created_item is not None

    # 3. DownloadProgressDialog + FuturisticProgressBar + SegmentedProgressBar + Sparkline
    assert ctrl.settings.theme == "cyberpunk"
    assert win.table.rowCount() >= 0
    item = DownloadItem(
        url=f"{test_server.base_url}/file.bin",
        filename="seg_test.bin",
        save_dir=ctrl.settings.default_download_dir,
        total_size=1000,
        downloaded_size=600,
        resumable=True,
        status=DownloadStatus.DOWNLOADING.value,
        speed_bps=50_000,
        segments=[
            SegmentState(0, 0, 499, 400, "downloading", 25_000),
            SegmentState(1, 500, 999, 200, "downloading", 25_000),
        ],
    )
    db.upsert_download(item)
    prog_dlg = DownloadProgressDialog(ctrl, item, parent=win)
    qtbot.addWidget(prog_dlg)
    prog_dlg.show()
    prog_dlg.repaint()
    assert isinstance(prog_dlg.progress_bar, FuturisticProgressBar)
    assert prog_dlg.tabs.count() == 3
    assert prog_dlg.seg_table.rowCount() == 2
    assert prog_dlg.progress_bar.value() == 60
    assert prog_dlg.pause_resume_btn.isVisible()
    assert prog_dlg.details_container.isVisible()
    prog_dlg._toggle_details()
    assert not prog_dlg.details_container.isVisible()
    assert prog_dlg.details_toggle_btn.text() == "Show details >>"
    prog_dlg._toggle_details()
    assert prog_dlg.details_container.isVisible()

    # Completed download hides Resume button cleanly
    item.status = DownloadStatus.COMPLETED.value
    item.downloaded_size = 1000
    item.segments = [SegmentState(0, 0, 999, 1000, "completed", 0.0)]
    prog_dlg.refresh(item)
    assert prog_dlg.progress_bar.value() == 100
    assert not prog_dlg.pause_resume_btn.isVisible()
    assert prog_dlg.cancel_btn.text() == "Close"
    prog_dlg.close()

    # 3b. DownloadCompleteDialog & Don't show again persistence
    done_item = DownloadItem(
        url=f"{test_server.base_url}/file.bin",
        filename="completed_video.mp4",
        save_dir=ctrl.settings.default_download_dir,
        total_size=123456,
        downloaded_size=123456,
        status=DownloadStatus.COMPLETED.value,
    )
    comp_dlg = DownloadCompleteDialog(ctrl, done_item, parent=win)
    qtbot.addWidget(comp_dlg)
    assert any("123,456 Bytes" in l.text() for l in comp_dlg.findChildren(QLabel))
    comp_dlg.dont_show_cb.setChecked(True)
    comp_dlg._close_dialog()
    assert ctrl.settings.show_download_complete_dialog is False

    # 4. BatchDownloadDialog wildcard expansion
    batch_dlg = BatchDownloadDialog(ctrl, parent=win)
    qtbot.addWidget(batch_dlg)
    batch_dlg.pattern_edit.setText("https://example.com/part_[01..04].zip")
    batch_dlg._expand_pattern()
    assert batch_dlg.preview_list.count() == 4
    batch_dlg._accept_batch()
    assert len(batch_dlg.created_items) == 4

    # 5. OptionsDialog, SchedulerDialog, SiteGrabberDialog, PropertiesDialog
    opt_dlg = OptionsDialog(ctrl, parent=win)
    qtbot.addWidget(opt_dlg)
    assert opt_dlg.tabs.count() == 6
    assert opt_dlg.theme_combo.findData("cyberpunk") >= 0
    assert opt_dlg.theme_combo.currentData() == "cyberpunk"

    # Theme cycling: cyberpunk -> dark -> light -> cyberpunk
    win._toggle_theme()
    assert ctrl.settings.theme == "dark"
    win._toggle_theme()
    assert ctrl.settings.theme == "light"
    win._toggle_theme()
    assert ctrl.settings.theme == "cyberpunk"

    # Table row uses FuturisticProgressBar compact mode
    win._refresh_table()
    if win.table.rowCount() > 0:
        assert isinstance(win.table.cellWidget(0, win.COL_PROGRESS), FuturisticProgressBar)

    sched_dlg = SchedulerDialog(ctrl, parent=win)
    qtbot.addWidget(sched_dlg)
    assert sched_dlg.queue_list.count() >= 2

    grab_dlg = SiteGrabberDialog(ctrl, parent=win)
    qtbot.addWidget(grab_dlg)
    assert grab_dlg.stack.count() == 4

    prop_dlg = PropertiesDialog(ctrl, item, parent=win)
    qtbot.addWidget(prop_dlg)
    prop_dlg.url_edit.setText(f"{test_server.base_url}/file_alias.bin")
    prop_dlg._save()
    assert db.get_download(item.id).final_url == ""

    # 6. DropTargetWidget
    drop = DropTargetWidget()
    qtbot.addWidget(drop)
    drop.show()
    drop.update_stats(2, 128_000)
    assert "2 active" in drop._count.text()
    drop.close()

    # 7. ExtensionSetupDialog
    ext_dlg = ExtensionSetupDialog(parent=win)
    qtbot.addWidget(ext_dlg)
    assert Path(ext_dlg.path_edit.text()).name == "extension"
    assert any("miaeebncpmdfelengfkecdmnojdbllif" in lbl.text() for lbl in ext_dlg.findChildren(QLabel))


@pytest.mark.asyncio
async def test_live_ipc_to_mainwindow_download_e2e(qtbot, tmp_path: Path, test_server):
    """End-to-end test: IPC /add -> AppController -> MainWindow -> DynamicDownloadTask -> File on disk."""
    from idm_clone.ipc import send_ipc_request

    db = Database(tmp_path / "e2e.db", default_dl_dir=tmp_path / "dl")
    s = db.get_settings()
    s.default_download_dir = str(tmp_path / "dl")
    s.temp_dir = str(tmp_path / "temp")
    s.ipc_port = 0
    s.show_progress_dialog = False
    s.minimize_to_tray = False
    db.save_settings(s)

    ctrl = AppController(db=db, data_root=tmp_path, enable_ipc=True)
    win = MainWindow(ctrl, enable_tray=False)
    qtbot.addWidget(win)
    win.show()
    try:
        resp = await send_ipc_request(
            "POST",
            "/add",
            payload={
                "url": f"{test_server.base_url}/no_head.bin",
                "filename": "from_extension.bin",
                "showDialog": False,
            },
            data_root=tmp_path,
        )
        assert resp["ok"] is True

        qtbot.waitUntil(
            lambda: any(
                d.filename == "from_extension.bin" and d.status == DownloadStatus.COMPLETED.value
                for d in db.list_downloads()
            ),
            timeout=10000,
        )
        out_path = Path(s.default_download_dir) / "from_extension.bin"
        assert out_path.exists()
        assert out_path.read_bytes() == test_server.payload_small
    finally:
        win._force_exit = True
        win.close()


def test_pre_download_speed_start_and_cancel(qtbot, ui_env, test_server):
    """DownloadFileInfoDialog begins downloading immediately in the background and handles Start/Cancel cleanly."""
    win, ctrl, db = ui_env

    info = DownloadFileInfoDialog(
        ctrl,
        url=f"{test_server.base_url}/file.bin",
        filename="speed_start.bin",
        total_size=len(test_server.payload_main),
        resumable=True,
        parent=win,
    )
    qtbot.addWidget(info)
    assert info._pre_item is not None
    pre_id = info._pre_item.id
    assert pre_id in ctrl.pre_downloading_ids

    # Let background pre-download run before user clicks Start Download
    qtbot.waitUntil(
        lambda: db.get_download(pre_id) is not None and db.get_download(pre_id).downloaded_size > 0,
        timeout=8000,
    )

    # Change category/folder mid-flight and confirm Start Download
    idx_vid = info.category_combo.findData("video")
    info.category_combo.setCurrentIndex(idx_vid)
    info._finalize(start_now=True)

    assert info._reused_pre_item is True
    assert info.created_item is not None
    assert info.created_item.id == pre_id
    assert pre_id not in ctrl.pre_downloading_ids

    qtbot.waitUntil(
        lambda: db.get_download(pre_id).status == DownloadStatus.COMPLETED.value,
        timeout=8000,
    )
    moved = db.get_download(pre_id)
    assert "Video" in moved.save_dir
    assert (Path(moved.save_dir) / moved.filename).read_bytes() == test_server.payload_main

    # Cancelling DownloadFileInfoDialog deletes the background pre-download cleanly
    info_cancel = DownloadFileInfoDialog(
        ctrl,
        url=f"{test_server.base_url}/no_head.bin",
        filename="cancel_clean.bin",
        parent=win,
    )
    qtbot.addWidget(info_cancel)
    assert info_cancel._pre_item is not None
    cancel_id = info_cancel._pre_item.id
    qtbot.waitUntil(lambda: db.get_download(cancel_id) is not None, timeout=5000)
    info_cancel.reject()
    assert cancel_id not in ctrl.pre_downloading_ids
    assert db.get_download(cancel_id) is None

    # Auto-start (showDialog: False) from extension opens progress dialog directly without File Info prompt
    ctrl.settings.show_progress_dialog = True
    win._on_ipc_incoming_download(
        {
            "url": f"{test_server.base_url}/no_head.bin",
            "filename": "one_click_vid.bin",
            "showDialog": False,
        }
    )
    qtbot.waitUntil(
        lambda: any(
            d.filename == "one_click_vid.bin" and d.status == DownloadStatus.COMPLETED.value
            for d in db.list_downloads()
        ),
        timeout=8000,
    )
    dl_match = [d for d in db.list_downloads() if d.filename == "one_click_vid.bin"][0]
    assert (Path(dl_match.save_dir) / dl_match.filename).read_bytes() == test_server.payload_small

    # Merging state caps progress at 99% and transitions cleanly to Complete (100%) even with live sorting on
    win.table.sortItems(win.COL_SIZE, Qt.SortOrder.AscendingOrder)
    mux_item = DownloadItem(
        url="https://example.com/mux_test.mp4",
        filename="mux_test.mp4",
        save_dir=ctrl.settings.default_download_dir,
        total_size=10_000,
        downloaded_size=10_000,
        status=DownloadStatus.MERGING.value,
    )
    assert mux_item.progress_percent == 99.0
    ctrl.add_download(mux_item, start_now=False)
    r_mux = win._find_row_for_id(mux_item.id)
    assert r_mux >= 0
    assert win.table.item(r_mux, win.COL_STATUS).text() == DownloadStatus.MERGING.value
    assert win.table.cellWidget(r_mux, win.COL_PROGRESS).value() == 99

    mux_item.status = DownloadStatus.COMPLETED.value
    mux_item.total_size = 10_500
    mux_item.downloaded_size = 10_500
    assert mux_item.progress_percent == 100.0
    win._on_download_updated(mux_item)
    win._on_download_completed(mux_item)
    r_done = win._find_row_for_id(mux_item.id)
    assert r_done >= 0
    assert win.table.item(r_done, win.COL_STATUS).text() == DownloadStatus.COMPLETED.value
    assert win.table.cellWidget(r_done, win.COL_PROGRESS).value() == 100


def test_html_probe_on_archive_stays_direct_compressed(qtbot, ui_env):
    """Archive/binary URLs returning text/html on probe must NEVER morph into .mp4 / Video / ytdlp."""
    from idm_clone.engine import ProbeResult
    from idm_clone.models import MediaType
    from idm_clone.ui.main_window import _has_explicit_non_video_ext

    win, ctrl, db = ui_env
    rar_url = "https://store8.gofile.io/download/web/abc/Game.part1.rar"
    assert _has_explicit_non_video_ext(rar_url, "Game.part1.rar") is True
    assert _has_explicit_non_video_ext("https://www.youtube.com/watch?v=123", "") is False

    req_id = "req_rar_html_probe"
    win._pending_probes[req_id] = {
        "url": rar_url,
        "headers": {},
        "suggested_name": "Game.part1.rar",
        "mime_type": "application/x-rar-compressed",
        "media_type": "",
        "file_size": 4_800_000_000,
        "format_id": "",
        "referer_page": "https://gofile.io/d/HFBXsB5k",
        "show_dialog": False,
    }
    probe = ProbeResult(
        url=rar_url,
        final_url=rar_url,
        filename="Game.part1.rar",
        total_size=-1,
        resumable=False,
        mime_type="text/html; charset=utf-8",
        status_code=200,
        media_type=MediaType.DIRECT.value,
    )
    ctrl.settings.ytdlp_fallback_enabled = True
    # Also verify show_dialog=True path (monkeypatch DownloadFileInfoDialog to capture params)
    captured: dict[str, object] = {}
    import idm_clone.ui.main_window as mw_mod

    class SpyDlg:
        class DialogCode:
            Accepted = 1

        def __init__(self, _ctrl, **kw):
            captured.update(kw)
            self.created_item = None

        def exec(self):
            return 0

    orig_dlg = mw_mod.DownloadFileInfoDialog
    mw_mod.DownloadFileInfoDialog = SpyDlg
    try:
        win._pending_probes[req_id]["show_dialog"] = True
        win._on_probe_finished(req_id, probe, "")
    finally:
        mw_mod.DownloadFileInfoDialog = orig_dlg

    assert captured["filename"] == "Game.part1.rar"
    assert captured["media_type"] == MediaType.DIRECT.value
    assert captured["total_size"] == 4_800_000_000


def test_all_table_columns_interactive_and_persistent(qtbot, ui_env):
    """Every column in main table must be interactively resizable and persist across reloads."""
    from PySide6.QtWidgets import QHeaderView

    win, ctrl, db = ui_env
    hdr = win.table.horizontalHeader()
    for col in range(win.table.columnCount()):
        assert hdr.sectionResizeMode(col) == QHeaderView.ResizeMode.Interactive

    win.table.setColumnWidth(win.COL_NAME, 410)
    win.table.setColumnWidth(win.COL_DESC, 260)
    win._save_table_layout()

    saved = db.get_settings()
    assert saved.table_column_widths[win.COL_NAME] == 410
    assert saved.table_column_widths[win.COL_DESC] == 260

    win.reset_table_columns()
    assert win.table.columnWidth(win.COL_NAME) == win._default_col_widths[win.COL_NAME]


def test_probe_403_falls_back_to_original_url(qtbot, ui_env, monkeypatch):
    """When a redirected CDN URL fails probe with 403, MainWindow automatically re-probes originalUrl."""
    from idm_clone.engine import ProbeResult

    win, ctrl, _db = ui_env
    reprobed: list[str] = []
    monkeypatch.setattr(
        ctrl,
        "probe_url_async",
        lambda req_id, url, **_kw: reprobed.append(url),
    )

    cdn_url = "https://uc123.dl.dropboxusercontent.com/cd/0/get/abc/file?dl=1"
    orig_url = "https://www.dropbox.com/scl/fi/xyz/sketch.zip?dl=1"
    win._pending_probes["req_403"] = {
        "url": cdn_url,
        "headers": {},
        "suggested_name": "sketch.zip",
        "mime_type": "application/zip",
        "media_type": "",
        "file_size": -1,
        "format_id": "",
        "referer_page": "https://sites.google.com/view/test",
        "original_url": orig_url,
        "show_dialog": True,
    }
    probe = ProbeResult(
        url=cdn_url,
        final_url=cdn_url,
        filename="file",
        total_size=-1,
        resumable=False,
        mime_type="text/html",
        status_code=403,
    )
    win._on_probe_finished("req_403", probe, "")
    assert reprobed == [orig_url]


@pytest.mark.asyncio
async def test_ipc_check_reachable_falls_back_to_browser_on_403(ui_env, test_server):
    """When checkReachable is set and desktop probe gets 403/HTML guard, hand download back to Chrome."""
    from aiohttp import web

    _win, ctrl, _db = ui_env
    emitted: list[dict] = []
    ctrl.ipc_incoming_download.connect(lambda p: emitted.append(p))

    async def handle_cf_403(_req):
        return web.Response(status=403, text="Cloudflare challenge")

    app = web.Application()
    app.router.add_get("/dl.php", handle_cf_403)
    app.router.add_get("/ok.zip", lambda _req: web.Response(body=b"PK\x03\x04ok", content_type="application/zip"))
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]

    try:
        res_403 = await ctrl._handle_ipc_add(
            {"url": f"http://127.0.0.1:{port}/dl.php", "filename": "test.torrent", "checkReachable": True}
        )
        assert res_403["accepted"] is False
        assert res_403["fallbackToBrowser"] is True
        assert emitted == []

        res_ok = await ctrl._handle_ipc_add(
            {"url": f"http://127.0.0.1:{port}/ok.zip", "filename": "ok.zip", "checkReachable": True}
        )
        assert res_ok["accepted"] is True
        assert len(emitted) == 1
    finally:
        await runner.cleanup()
