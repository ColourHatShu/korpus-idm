"""All IDM dialogs: Add URL, Download File Info, Segmented Progress, Batch, Options, Scheduler, Site Grabber, Properties, About."""

from __future__ import annotations

import base64
from pathlib import Path
import time
import uuid
from typing import Any

from PySide6.QtCore import Qt, QTime, QTimer, QUrl
from PySide6.QtGui import QDesktopServices, QGuiApplication
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSpinBox,
    QStackedWidget,
    QTabWidget,
    QTableWidget,
    QTableWidgetItem,
    QTimeEdit,
    QVBoxLayout,
    QWidget,
)

from ..grabber import GRABBER_TEMPLATES, DiscoveredResource, GrabberProgress, SiteGrabber
from ..install_native_host import (
    check_native_messaging_installed,
    extension_id_from_public_key_b64,
    find_extension_dir,
    install_native_messaging_host,
    read_extension_key_from_manifest,
)
from ..models import (
    AppSettings,
    Category,
    CompletionAction,
    DownloadItem,
    DownloadStatus,
    DuplicateAction,
    GrabberProject,
    MediaType,
    QueueConfig,
)
from ..utils import (
    clean_subprocess_env,
    expand_batch_pattern,
    format_bytes,
    format_eta,
    format_speed,
    infer_filename,
    match_category,
    sanitize_filename,
)
from .app_controller import AppController
from .widgets import FuturisticProgressBar, SegmentedProgressBar, SpeedSparklineWidget


class AddUrlDialog(QDialog):
    """IDM Add New Download URL dialog."""

    def __init__(self, parent: QWidget | None = None, initial_url: str = "") -> None:
        super().__init__(parent)
        self.setWindowTitle("Enter New Address to Download")
        self.setMinimumWidth(520)

        layout = QVBoxLayout(self)
        form = QFormLayout()

        self.url_edit = QLineEdit()
        self.url_edit.setPlaceholderText("https://example.com/file.zip or video page URL")
        if initial_url:
            self.url_edit.setText(initial_url)
        else:
            clip = QGuiApplication.clipboard().text().strip()
            if clip.startswith(("http://", "https://")):
                self.url_edit.setText(clip)
        form.addRow("Address (URL):", self.url_edit)

        self.use_ytdlp_check = QCheckBox("Extract web page video via yt-dlp (YouTube, Vimeo, etc.)")
        form.addRow("", self.use_ytdlp_check)

        auth_box = QGroupBox("Authorization / Custom Headers (Optional)")
        auth_form = QFormLayout(auth_box)
        self.user_edit = QLineEdit()
        self.pass_edit = QLineEdit()
        self.pass_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.referer_edit = QLineEdit()
        self.referer_edit.setPlaceholderText("https://...")
        auth_form.addRow("Username:", self.user_edit)
        auth_form.addRow("Password:", self.pass_edit)
        auth_form.addRow("Referer:", self.referer_edit)

        layout.addLayout(form)
        layout.addWidget(auth_box)

        btns = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        btns.button(QDialogButtonBox.StandardButton.Ok).setText("Analyze & Continue")
        btns.button(QDialogButtonBox.StandardButton.Ok).setProperty("accent", True)
        btns.accepted.connect(self._on_accept)
        btns.rejected.connect(self.reject)
        layout.addWidget(btns)

    def _on_accept(self) -> None:
        url = self.url_edit.text().strip()
        if not url.startswith(("http://", "https://")):
            QMessageBox.warning(self, "Invalid URL", "Please enter a valid http:// or https:// URL.")
            return
        self.accept()

    def result_data(self) -> dict[str, Any]:
        headers: dict[str, str] = {}
        ref = self.referer_edit.text().strip()
        if ref:
            headers["Referer"] = ref
        user = self.user_edit.text().strip()
        pwd = self.pass_edit.text()
        if user:
            tok = base64.b64encode(f"{user}:{pwd}".encode("utf-8")).decode("ascii")
            headers["Authorization"] = f"Basic {tok}"
        return {
            "url": self.url_edit.text().strip(),
            "headers": headers,
            "use_ytdlp": self.use_ytdlp_check.isChecked(),
        }


class DownloadFileInfoDialog(QDialog):
    """IDM Download File Info capture dialog (Save As, Category, Queue, Start/Later)."""

    def __init__(
        self,
        controller: AppController,
        url: str,
        filename: str = "",
        total_size: int = -1,
        resumable: bool = False,
        mime_type: str = "",
        media_type: str = MediaType.DIRECT.value,
        headers: dict[str, str] | None = None,
        video_formats: list[dict[str, Any]] | None = None,
        initial_format_id: str = "",
        referer_page: str = "",
        pre_download: bool = True,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.controller = controller
        self.url = url
        self.total_size = total_size
        self.resumable = resumable
        self.mime_type = mime_type
        self.media_type = media_type
        self.headers = headers or {}
        self.referer_page = referer_page
        self.video_formats = video_formats or []
        self._initial_format_id = initial_format_id
        self.start_immediately = True
        self.created_item: DownloadItem | None = None
        self._reused_pre_item = False
        self._pre_item: DownloadItem | None = None
        self._signal_connected = False
        self._finalized = False
        self._filename_edited = False
        self._manual_dir = False
        self._closed = False

        self.setWindowTitle("Download File Info")
        self.setMinimumWidth(560)

        layout = QVBoxLayout(self)

        # Info header card
        header_box = QGroupBox("File Details")
        hf = QFormLayout(header_box)
        self.url_label = QLabel(url if len(url) <= 85 else url[:82] + "...")
        self.url_label.setToolTip(url)
        self.url_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        hf.addRow("URL:", self.url_label)

        size_str = format_bytes(total_size) if total_size >= 0 else "Unknown"
        resume_str = "Yes (Multi-segment enabled)" if resumable else "No (Single stream)"
        self.meta_label = QLabel(f"Size: {size_str}   |   Resume: {resume_str}   |   Type: {media_type.upper()}")
        hf.addRow("Info:", self.meta_label)

        self.pre_status_lbl = QLabel("Pre-loading in background...")
        self.pre_status_lbl.setStyleSheet("color: #00F0FF; font-weight: 700; font-size: 11px;")
        self.pre_bar = FuturisticProgressBar(compact=True)
        self.pre_bar.setRange(0, 100)
        hf.addRow("Speed-Start:", self.pre_status_lbl)
        hf.addRow("", self.pre_bar)
        layout.addWidget(header_box)

        form = QFormLayout()
        self.categories: list[Category] = self.controller.db.list_categories()
        self.queues: list[QueueConfig] = self.controller.db.list_queues()

        initial_name = sanitize_filename(filename or infer_filename(url, content_type=mime_type))
        matched_cat = match_category(initial_name, self.categories)

        self.category_combo = QComboBox()
        for c in self.categories:
            self.category_combo.addItem(c.name, c.id)
        if matched_cat:
            idx = self.category_combo.findData(matched_cat.id)
            if idx >= 0:
                self.category_combo.setCurrentIndex(idx)
        self.category_combo.currentIndexChanged.connect(self._on_category_changed)
        form.addRow("Category:", self.category_combo)

        self.filename_edit = QLineEdit(initial_name)
        self.filename_edit.textEdited.connect(lambda: setattr(self, "_filename_edited", True))
        form.addRow("File Name:", self.filename_edit)

        dir_row = QHBoxLayout()
        default_dir = matched_cat.save_dir if matched_cat else self.controller.settings.default_download_dir
        self.dir_edit = QLineEdit(default_dir)
        self.dir_edit.textEdited.connect(lambda: setattr(self, "_manual_dir", True))
        browse_btn = QPushButton("Browse...")
        browse_btn.clicked.connect(self._browse_dir)
        dir_row.addWidget(self.dir_edit, 1)
        dir_row.addWidget(browse_btn)
        form.addRow("Save As Folder:", dir_row)

        self.queue_combo = QComboBox()
        for q in self.queues:
            self.queue_combo.addItem(q.name, q.id)
        form.addRow("Queue:", self.queue_combo)

        # Optional video quality selector
        self.format_combo = QComboBox()
        self.format_combo.activated.connect(self._on_format_changed)
        self.format_row_widget = QWidget()
        fmt_row = QHBoxLayout(self.format_row_widget)
        fmt_row.setContentsMargins(0, 0, 0, 0)
        fmt_row.addWidget(self.format_combo, 1)
        self.fetch_formats_btn = QPushButton("Fetch Qualities")
        self.fetch_formats_btn.clicked.connect(self._fetch_ytdlp_formats)
        fmt_row.addWidget(self.fetch_formats_btn)
        self._populate_formats()
        form.addRow("Stream Quality:", self.format_row_widget)

        self.desc_edit = QLineEdit()
        self.desc_edit.setPlaceholderText("Optional description or notes")
        form.addRow("Description:", self.desc_edit)

        layout.addLayout(form)

        # Action buttons matching IDM: Download Later | Start Download | Cancel
        btn_row = QHBoxLayout()
        self.later_btn = QPushButton("Download Later")
        self.later_btn.clicked.connect(lambda: self._finalize(start_now=False))
        self.start_btn = QPushButton("Start Download")
        self.start_btn.setProperty("accent", True)
        self.start_btn.setDefault(True)
        self.start_btn.clicked.connect(lambda: self._finalize(start_now=True))
        cancel_btn = QPushButton("Cancel")
        cancel_btn.clicked.connect(self.reject)

        btn_row.addWidget(self.later_btn)
        btn_row.addStretch(1)
        btn_row.addWidget(cancel_btn)
        btn_row.addWidget(self.start_btn)
        layout.addLayout(btn_row)

        if pre_download and self.url.startswith(("http://", "https://")):
            self.controller.download_updated.connect(self._on_pre_item_update)
            self._signal_connected = True
            self._start_pre_download()
        else:
            self.pre_status_lbl.setText("Standby")
            self.pre_bar.setVisible(False)

    def _populate_formats(self) -> None:
        self.format_combo.clear()
        self.format_combo.addItem("Best / Default Stream", "")
        for f in self.video_formats:
            size_txt = f" — {format_bytes(f['filesize'])}" if f.get("filesize") else ""
            self.format_combo.addItem(f"{f.get('label', f.get('format_id'))}{size_txt}", f.get("format_id", ""))
        if self._initial_format_id:
            idx = self.format_combo.findData(self._initial_format_id)
            if idx < 0:
                self.format_combo.addItem(f"Selected Stream ({self._initial_format_id})", self._initial_format_id)
                idx = self.format_combo.count() - 1
            self.format_combo.setCurrentIndex(idx)

    def _start_pre_download(self) -> None:
        fname = sanitize_filename(self.filename_edit.text().strip() or "download")
        save_dir = self.dir_edit.text().strip() or self.controller.settings.default_download_dir
        cat_id = str(self.category_combo.currentData() or "general")
        queue_id = str(self.queue_combo.currentData() or "main")
        fmt_id = str(self.format_combo.currentData() or "")
        item = self.controller.build_download_item(
            url=self.url,
            filename=fname,
            save_dir=save_dir,
            category_id=cat_id,
            queue_id=queue_id,
            headers=self.headers,
            total_size=self.total_size,
            resumable=self.resumable,
            mime_type=self.mime_type,
            media_type=self.media_type,
            media_format_id=fmt_id,
            description=self.desc_edit.text().strip(),
            referer_page=self.referer_page,
        )
        self.controller.pre_downloading_ids.add(item.id)
        self._pre_item = self.controller.add_download(item, start_now=True)
        self.pre_bar.set_progress(0.0, DownloadStatus.CONNECTING.value)
        self.pre_status_lbl.setText("Connecting & pre-loading in background...")

    def _on_format_changed(self) -> None:
        if self._finalized or not self._pre_item:
            return
        new_fmt = str(self.format_combo.currentData() or "")
        if new_fmt == self._pre_item.media_format_id:
            return
        old_id = self._pre_item.id
        self.controller.pre_downloading_ids.discard(old_id)
        self._pre_item = None
        self.controller.delete_downloads([old_id], delete_files=True)
        self._start_pre_download()

    def _on_pre_item_update(self, item: DownloadItem) -> None:
        if self._closed or not self._pre_item or item.id != self._pre_item.id:
            return
        self._pre_item = item
        self.pre_bar.set_progress(item.progress_percent, item.status)
        if item.status == DownloadStatus.COMPLETED.value:
            self.pre_status_lbl.setStyleSheet("color: #05FFA1; font-weight: 700; font-size: 11px;")
            self.pre_status_lbl.setText(f"Ready: 100.0% pre-downloaded ({format_bytes(item.total_size)})")
        elif item.status == DownloadStatus.DOWNLOADING.value:
            self.pre_status_lbl.setStyleSheet("color: #00F0FF; font-weight: 700; font-size: 11px;")
            self.pre_status_lbl.setText(
                f"Pre-loading in background: {item.progress_percent:.1f}% ({format_speed(item.speed_bps)})"
            )
        elif item.status == DownloadStatus.MERGING.value:
            self.pre_status_lbl.setStyleSheet("color: #C084FC; font-weight: 700; font-size: 11px;")
            self.pre_status_lbl.setText("Finalizing / merging video & audio streams...")
        elif item.status == DownloadStatus.ERROR.value:
            self.pre_status_lbl.setStyleSheet("color: #FCEE0A; font-weight: 600; font-size: 11px;")
            self.pre_status_lbl.setText(f"Paused on standby ({item.error_message[:45]})")
        else:
            self.pre_status_lbl.setStyleSheet("color: #00F0FF; font-weight: 600; font-size: 11px;")
            self.pre_status_lbl.setText(f"{item.status}...")

        if item.total_size > 0 and self.total_size <= 0:
            self.total_size = item.total_size
            self.resumable = item.resumable
            resume_str = "Yes (Multi-segment enabled)" if item.resumable else "No (Single stream)"
            self.meta_label.setText(
                f"Size: {format_bytes(item.total_size)}   |   Resume: {resume_str}   |   Type: {item.media_type.upper()}"
            )
        if (
            not self._filename_edited
            and item.filename
            and Path(self.filename_edit.text()).stem.lower() in ("watch", "video", "download")
            and Path(item.filename).stem.lower() not in ("watch", "video", "download")
        ):
            self.filename_edit.setText(item.filename)

    def _disconnect_pre_signal(self) -> None:
        if self._signal_connected:
            self._signal_connected = False
            try:
                self.controller.download_updated.disconnect(self._on_pre_item_update)
            except (RuntimeError, TypeError):
                pass

    def _cleanup_pre_download(self) -> None:
        self._disconnect_pre_signal()
        if not self._finalized and self._pre_item is not None:
            pid = self._pre_item.id
            self._pre_item = None
            self.controller.pre_downloading_ids.discard(pid)
            self.controller.delete_downloads([pid], delete_files=True)

    def done(self, r: int) -> None:
        self._closed = True
        self._cleanup_pre_download()
        super().done(r)

    def _fetch_ytdlp_formats(self) -> None:
        self.fetch_formats_btn.setEnabled(False)
        self.fetch_formats_btn.setText("Probing...")
        fut = self.controller.probe_ytdlp_future(self.url, headers=self.headers)

        def poll() -> None:
            if self._closed:
                return
            if not fut.done():
                QTimer.singleShot(150, poll)
                return
            self.fetch_formats_btn.setEnabled(True)
            self.fetch_formats_btn.setText("Fetch Qualities")
            try:
                info = fut.result()
                self.media_type = MediaType.YTDLP.value
                self.video_formats = info.get("formats", [])
                if info.get("title"):
                    self.filename_edit.setText(sanitize_filename(info["title"]) + ".mp4")
                self._populate_formats()
                self.meta_label.setText(
                    f"Extractor: {info.get('extractor', 'yt-dlp')}   |   Formats: {len(self.video_formats)}"
                )
            except Exception as exc:
                QMessageBox.warning(self, "Probe Failed", f"Could not extract video formats:\n{exc}")

        QTimer.singleShot(150, poll)

    def _on_category_changed(self) -> None:
        if self._manual_dir:
            return
        cat_id = self.category_combo.currentData()
        for c in self.categories:
            if c.id == cat_id and c.save_dir:
                self.dir_edit.setText(c.save_dir)
                break

    def _browse_dir(self) -> None:
        chosen = QFileDialog.getExistingDirectory(self, "Select Save Folder", self.dir_edit.text())
        if chosen:
            self._manual_dir = True
            self.dir_edit.setText(chosen)

    def _finalize(self, start_now: bool) -> None:
        self._finalized = True
        self._disconnect_pre_signal()

        fname = sanitize_filename(self.filename_edit.text().strip() or "download")
        save_dir = self.dir_edit.text().strip() or self.controller.settings.default_download_dir
        cat_id = str(self.category_combo.currentData() or "general")
        queue_id = str(self.queue_combo.currentData() or "main")
        fmt_id = str(self.format_combo.currentData() or "")
        desc = self.desc_edit.text().strip()

        self.start_immediately = start_now
        if self._pre_item is not None and self._pre_item.media_format_id == fmt_id:
            pre_id = self._pre_item.id
            self.controller.pre_downloading_ids.discard(pre_id)
            updated = self.controller.update_item_destination(
                pre_id,
                fname,
                save_dir,
                cat_id,
                queue_id,
                desc,
            )
            self.created_item = updated or self._pre_item
            self._reused_pre_item = True
            if start_now:
                if self.created_item.status in (DownloadStatus.PAUSED.value, DownloadStatus.ERROR.value):
                    self.controller.start_download(self.created_item.id)
            elif self.created_item.status != DownloadStatus.COMPLETED.value:
                self.controller.pause_download(self.created_item.id)
            self._pre_item = None
        else:
            if self._pre_item is not None:
                old_id = self._pre_item.id
                self._pre_item = None
                self.controller.pre_downloading_ids.discard(old_id)
                self.controller.delete_downloads([old_id], delete_files=True)
            self._reused_pre_item = False
            self.created_item = self.controller.build_download_item(
                url=self.url,
                filename=fname,
                save_dir=save_dir,
                category_id=cat_id,
                queue_id=queue_id,
                headers=self.headers,
                total_size=self.total_size,
                resumable=self.resumable,
                mime_type=self.mime_type,
                media_type=self.media_type,
                media_format_id=fmt_id,
                description=desc,
                referer_page=self.referer_page,
            )
        self.accept()


class DownloadProgressDialog(QDialog):
    """Signature IDM File Download Progress Dialog with Segmented Chart, Speed Limiter, and Completion Options."""

    def __init__(self, controller: AppController, item: DownloadItem, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.controller = controller
        self.download_id = item.id
        self._item = item
        self._last_win_title = ""
        self._last_spark_ts = 0.0

        self.setWindowTitle(f"{item.filename} — Download Progress")
        self.setMinimumSize(620, 480)

        root = QVBoxLayout(self)

        # Header
        self.title_lbl = QLabel(item.filename)
        self.title_lbl.setStyleSheet("font-size: 15px; font-weight: 700; color: #F5D033;")
        self.url_lbl = QLabel(item.url)
        self.url_lbl.setStyleSheet("color: #38BDF8; font-size: 11px;")
        self.url_lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        root.addWidget(self.title_lbl)
        root.addWidget(self.url_lbl)

        self.tabs = QTabWidget()
        root.addWidget(self.tabs, 1)

        # --- Tab 1: Download Status ---
        status_tab = QWidget()
        st_layout = QVBoxLayout(status_tab)

        grid = QGridLayout()
        self.status_val = QLabel(item.status)
        self.size_val = QLabel("Unknown")
        self.downloaded_val = QLabel("0 B")
        self.rate_val = QLabel("0 B/s")
        self.eta_val = QLabel("—")
        self.resume_val = QLabel("Yes" if item.resumable else "No")

        grid.addWidget(QLabel("Download status:"), 0, 0)
        grid.addWidget(self.status_val, 0, 1)
        grid.addWidget(QLabel("Resume capability:"), 0, 2)
        grid.addWidget(self.resume_val, 0, 3)

        grid.addWidget(QLabel("File size:"), 1, 0)
        grid.addWidget(self.size_val, 1, 1)
        grid.addWidget(QLabel("Transfer rate:"), 1, 2)
        grid.addWidget(self.rate_val, 1, 3)

        grid.addWidget(QLabel("Downloaded:"), 2, 0)
        grid.addWidget(self.downloaded_val, 2, 1)
        grid.addWidget(QLabel("Time left:"), 2, 2)
        grid.addWidget(self.eta_val, 2, 3)
        st_layout.addLayout(grid)

        self.progress_bar = FuturisticProgressBar()
        self.progress_bar.setRange(0, 100)
        st_layout.addWidget(self.progress_bar)

        self.sparkline = SpeedSparklineWidget()
        st_layout.addWidget(self.sparkline)

        self.details_toggle_btn = QPushButton("<< Hide details")
        self.details_toggle_btn.clicked.connect(self._toggle_details)

        self.details_container = QWidget()
        det_layout = QVBoxLayout(self.details_container)
        det_layout.setContentsMargins(0, 4, 0, 0)

        seg_label = QLabel("Start positions and download progress by connections:")
        seg_label.setStyleSheet("color: #38BDF8; font-weight: 700;")
        det_layout.addWidget(seg_label)

        self.seg_bar = SegmentedProgressBar()
        det_layout.addWidget(self.seg_bar)

        self.seg_table = QTableWidget(0, 3)
        self.seg_table.setHorizontalHeaderLabels(["N.", "Downloaded", "Info"])
        self.seg_table.verticalHeader().setVisible(False)
        self.seg_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.seg_table.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        hdr = self.seg_table.horizontalHeader()
        hdr.setMinimumSectionSize(44)
        hdr.setStretchLastSection(False)
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Interactive)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.Interactive)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.Interactive)
        self.seg_table.setColumnWidth(0, 52)
        self.seg_table.setColumnWidth(1, 125)
        self.seg_table.setColumnWidth(2, 310)
        det_layout.addWidget(self.seg_table, 1)

        st_layout.addWidget(self.details_container, 1)

        self.tabs.addTab(status_tab, "Download status")

        # --- Tab 2: Speed Limiter ---
        limiter_tab = QWidget()
        lim_layout = QVBoxLayout(limiter_tab)
        lim_box = QGroupBox("Per-File Bandwidth Limiter")
        lim_form = QFormLayout(lim_box)
        self.lim_enable_cb = QCheckBox("Use speed limiter for this download")
        self.lim_enable_cb.setChecked(item.speed_limiter_enabled)
        self.lim_kbps_spin = QSpinBox()
        self.lim_kbps_spin.setRange(10, 1_000_000)
        self.lim_kbps_spin.setSuffix(" KB/s")
        self.lim_kbps_spin.setValue(max(10, item.speed_limit_kbps or 512))
        lim_apply = QPushButton("Apply Speed Limit")
        lim_apply.setProperty("accent", True)
        lim_apply.clicked.connect(self._apply_speed_limit)
        lim_form.addRow("", self.lim_enable_cb)
        lim_form.addRow("Maximum speed:", self.lim_kbps_spin)
        lim_form.addRow("", lim_apply)
        lim_layout.addWidget(lim_box)
        lim_layout.addStretch(1)
        self.tabs.addTab(limiter_tab, "Speed Limiter")

        # --- Tab 3: Options on completion ---
        comp_tab = QWidget()
        comp_layout = QVBoxLayout(comp_tab)
        comp_box = QGroupBox("When Download Completes")
        comp_form = QFormLayout(comp_box)
        self.comp_combo = QComboBox()
        for act in CompletionAction:
            self.comp_combo.addItem(act.value, act.value)
        idx = self.comp_combo.findData(item.completion_action)
        if idx >= 0:
            self.comp_combo.setCurrentIndex(idx)
        self.comp_combo.currentIndexChanged.connect(self._save_completion_action)
        self.auto_close_cb = QCheckBox("Close this dialog when download completes")
        self.auto_close_cb.setChecked(controller.settings.close_progress_on_complete)
        comp_form.addRow("Action:", self.comp_combo)
        comp_form.addRow("", self.auto_close_cb)
        comp_layout.addWidget(comp_box)
        comp_layout.addStretch(1)
        self.tabs.addTab(comp_tab, "Options on completion")

        # Footer buttons
        footer = QHBoxLayout()
        self.open_btn = QPushButton("Open File")
        self.open_btn.clicked.connect(self._open_file)
        self.folder_btn = QPushButton("Open Folder")
        self.folder_btn.clicked.connect(self._open_folder)
        self.pause_resume_btn = QPushButton("Pause")
        self.pause_resume_btn.setProperty("accent", True)
        self.pause_resume_btn.clicked.connect(self._toggle_pause_resume)
        self.cancel_btn = QPushButton("Cancel")
        self.cancel_btn.clicked.connect(self._on_cancel)

        footer.addWidget(self.details_toggle_btn)
        footer.addWidget(self.open_btn)
        footer.addWidget(self.folder_btn)
        footer.addStretch(1)
        footer.addWidget(self.pause_resume_btn)
        footer.addWidget(self.cancel_btn)
        root.addLayout(footer)

        self.refresh(item)

    def _toggle_details(self) -> None:
        vis = not self.details_container.isVisible()
        self.details_container.setVisible(vis)
        self.details_toggle_btn.setText("<< Hide details" if vis else "Show details >>")

    def _apply_speed_limit(self) -> None:
        self.controller.set_item_speed_limit(
            self.download_id,
            self.lim_enable_cb.isChecked(),
            self.lim_kbps_spin.value(),
        )

    def _save_completion_action(self) -> None:
        fresh = self.controller.db.get_download(self.download_id)
        if fresh:
            fresh.completion_action = str(self.comp_combo.currentData())
            self.controller.db.upsert_download(fresh)

    def _toggle_pause_resume(self) -> None:
        if self._item.status in (DownloadStatus.DOWNLOADING.value, DownloadStatus.CONNECTING.value):
            self.controller.pause_download(self.download_id)
        elif self._item.status in (DownloadStatus.PAUSED.value, DownloadStatus.QUEUED.value, DownloadStatus.ERROR.value):
            self.controller.start_download(self.download_id)

    def _on_cancel(self) -> None:
        if self._item.status in (DownloadStatus.COMPLETED.value, DownloadStatus.CANCELLED.value, DownloadStatus.PAUSED.value, DownloadStatus.ERROR.value):
            self.close()
        else:
            self.controller.pause_download(self.download_id)
            self.close()

    def _open_file(self) -> None:
        p = self._item.target_path
        if p.exists():
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(p)))

    def _open_folder(self) -> None:
        d = Path(self._item.save_dir)
        if d.exists():
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(d)))

    def refresh(self, item: DownloadItem) -> None:
        if item.id != self.download_id:
            return
        self._item = item
        if self.title_lbl.text() != item.filename:
            self.title_lbl.setText(item.filename)

        new_title = f"{int(item.progress_percent)}% — {item.filename}"
        if item.status == DownloadStatus.COMPLETED.value:
            new_title = f"100% — {item.filename}"
        if new_title != self._last_win_title:
            self._last_win_title = new_title
            self.setWindowTitle(new_title)

        st_txt = item.status
        if item.status == DownloadStatus.ERROR.value and item.error_message:
            st_txt = f"Error: {item.error_message}"
        if self.status_val.text() != st_txt:
            self.status_val.setText(st_txt)
        res_txt = "Yes" if item.resumable else "No"
        if self.resume_val.text() != res_txt:
            self.resume_val.setText(res_txt)
            self.resume_val.setStyleSheet(
                "color: #34D399; font-weight: 700;" if item.resumable else "color: #FBBF24; font-weight: 700;"
            )

        is_unit_mode = item.media_type in (MediaType.HLS.value, MediaType.DASH.value) and item.status != DownloadStatus.COMPLETED.value
        if is_unit_mode and item.total_size > 0:
            self.size_val.setText(f"{item.total_size} segments")
            self.downloaded_val.setText(f"{item.downloaded_size} / {item.total_size} ({item.progress_percent:.1f}%)")
        else:
            self.size_val.setText(format_bytes(item.total_size))
            self.downloaded_val.setText(f"{format_bytes(item.downloaded_size)} ({item.progress_percent:.1f}%)")

        self.rate_val.setText(format_speed(item.speed_bps))
        self.eta_val.setText(format_eta(item.eta_seconds))
        self.progress_bar.set_progress(item.progress_percent, item.status)

        now = time.monotonic()
        if item.status == DownloadStatus.DOWNLOADING.value and (now - self._last_spark_ts) >= 0.4:
            self._last_spark_ts = now
            self.sparkline.push_sample(item.speed_bps)

        self.seg_bar.set_state(
            item.segments,
            item.total_size,
            is_completed=(item.status == DownloadStatus.COMPLETED.value),
            status=item.status,
        )

        # In-place update connections table (avoids rebuilding QTableWidgetItem objects every tick)
        ordered = sorted(item.segments, key=lambda s: s.index)
        if self.seg_table.rowCount() != len(ordered):
            self.seg_table.setRowCount(len(ordered))
        for row, seg in enumerate(ordered):
            num_txt = str(seg.index + 1)
            dl_txt = f"{seg.downloaded_bytes} seg" if is_unit_mode else format_bytes(seg.downloaded_bytes)
            info = seg.status.capitalize()
            if seg.status == "downloading" and seg.speed_bps > 0:
                info = f"Receiving data ({format_speed(seg.speed_bps)})"
            elif seg.status == "error" and seg.error:
                info = f"Error: {seg.error}"

            for col, txt in ((0, num_txt), (1, dl_txt), (2, info)):
                cell = self.seg_table.item(row, col)
                if cell is None:
                    self.seg_table.setItem(row, col, QTableWidgetItem(txt))
                elif cell.text() != txt:
                    cell.setText(txt)

        is_done = item.status == DownloadStatus.COMPLETED.value
        self.open_btn.setEnabled(is_done)
        self.folder_btn.setEnabled(Path(item.save_dir).exists())
        if is_done:
            self.pause_resume_btn.setEnabled(False)
            self.pause_resume_btn.setVisible(False)
            self.cancel_btn.setText("Close")
            if self.auto_close_cb.isChecked():
                self.close()
        elif item.status == DownloadStatus.MERGING.value:
            self.pause_resume_btn.setVisible(True)
            self.pause_resume_btn.setEnabled(False)
            self.pause_resume_btn.setText("Merging...")
            self.cancel_btn.setText("Close")
        elif item.status in (DownloadStatus.DOWNLOADING.value, DownloadStatus.CONNECTING.value):
            self.pause_resume_btn.setVisible(True)
            self.pause_resume_btn.setEnabled(True)
            self.pause_resume_btn.setText("Pause")
            self.cancel_btn.setText("Cancel")
        else:
            self.pause_resume_btn.setVisible(True)
            self.pause_resume_btn.setEnabled(True)
            self.pause_resume_btn.setText("Resume")
            self.cancel_btn.setText("Close")


class BatchDownloadDialog(QDialog):
    """IDM Batch Download dialog supporting wildcard patterns and multi-URL lists."""

    def __init__(self, controller: AppController, initial_urls: list[str] | None = None, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.controller = controller
        self.setWindowTitle("Add Batch Download")
        self.setMinimumSize(640, 500)
        self.created_items: list[DownloadItem] = []

        layout = QVBoxLayout(self)

        pat_box = QGroupBox("Wildcard Pattern or Multi-URL List")
        pf = QVBoxLayout(pat_box)
        row1 = QHBoxLayout()
        self.pattern_edit = QLineEdit()
        self.pattern_edit.setPlaceholderText("e.g. https://example.com/archive_[01..10].zip or [a..f]")
        gen_btn = QPushButton("Expand Pattern")
        gen_btn.clicked.connect(self._expand_pattern)
        row1.addWidget(self.pattern_edit, 1)
        row1.addWidget(gen_btn)
        pf.addLayout(row1)

        self.raw_urls_edit = QPlainTextEdit()
        self.raw_urls_edit.setPlaceholderText("Or paste multiple URLs (one per line)...")
        self.raw_urls_edit.setMaximumHeight(90)
        if initial_urls:
            self.raw_urls_edit.setPlainText("\n".join(initial_urls))
        pf.addWidget(self.raw_urls_edit)

        parse_btn = QPushButton("Load URLs into Preview")
        parse_btn.clicked.connect(self._load_multiline)
        pf.addWidget(parse_btn)
        layout.addWidget(pat_box)

        # Preview list
        self.preview_list = QListWidget()
        layout.addWidget(self.preview_list, 1)

        sel_row = QHBoxLayout()
        sel_all = QPushButton("Check All")
        sel_all.clicked.connect(lambda: self._set_all_checked(True))
        sel_none = QPushButton("Uncheck All")
        sel_none.clicked.connect(lambda: self._set_all_checked(False))
        sel_row.addWidget(sel_all)
        sel_row.addWidget(sel_none)
        sel_row.addStretch(1)
        layout.addLayout(sel_row)

        opts_form = QFormLayout()
        self.queue_combo = QComboBox()
        for q in self.controller.db.list_queues():
            self.queue_combo.addItem(q.name, q.id)
        opts_form.addRow("Target Queue:", self.queue_combo)

        dir_row = QHBoxLayout()
        self.dir_edit = QLineEdit(self.controller.settings.default_download_dir)
        browse_btn = QPushButton("Browse...")
        browse_btn.clicked.connect(self._browse)
        dir_row.addWidget(self.dir_edit, 1)
        dir_row.addWidget(browse_btn)
        opts_form.addRow("Save Folder (blank = auto by category):", dir_row)
        layout.addLayout(opts_form)

        btn_row = QHBoxLayout()
        self.start_cb = QCheckBox("Start queue immediately")
        self.start_cb.setChecked(True)
        btn_row.addWidget(self.start_cb)
        btn_row.addStretch(1)
        cancel_btn = QPushButton("Cancel")
        cancel_btn.clicked.connect(self.reject)
        ok_btn = QPushButton("Add Checked Downloads")
        ok_btn.setProperty("accent", True)
        ok_btn.clicked.connect(self._accept_batch)
        btn_row.addWidget(cancel_btn)
        btn_row.addWidget(ok_btn)
        layout.addLayout(btn_row)

        if initial_urls:
            self._load_multiline()

    def _populate_urls(self, urls: list[str]) -> None:
        self.preview_list.clear()
        for u in urls:
            u = u.strip()
            if not u.startswith(("http://", "https://")):
                continue
            item = QListWidgetItem(u)
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(Qt.CheckState.Checked)
            self.preview_list.addItem(item)

    def _expand_pattern(self) -> None:
        try:
            urls = expand_batch_pattern(self.pattern_edit.text().strip())
        except ValueError as exc:
            QMessageBox.warning(self, "Invalid Pattern", str(exc))
            return
        self._populate_urls(urls)

    def _load_multiline(self) -> None:
        lines = [ln.strip() for ln in self.raw_urls_edit.toPlainText().splitlines() if ln.strip()]
        self._populate_urls(lines)

    def _set_all_checked(self, checked: bool) -> None:
        state = Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked
        for i in range(self.preview_list.count()):
            self.preview_list.item(i).setCheckState(state)

    def _browse(self) -> None:
        d = QFileDialog.getExistingDirectory(self, "Select Folder", self.dir_edit.text())
        if d:
            self.dir_edit.setText(d)

    def _accept_batch(self) -> None:
        selected: list[str] = []
        for i in range(self.preview_list.count()):
            it = self.preview_list.item(i)
            if it.checkState() == Qt.CheckState.Checked:
                selected.append(it.text())
        if not selected:
            QMessageBox.information(self, "Nothing Selected", "Please check at least one URL to download.")
            return
        qid = str(self.queue_combo.currentData() or "main")
        custom_dir = self.dir_edit.text().strip()
        for url in selected:
            dl = self.controller.build_download_item(url=url, save_dir=custom_dir, queue_id=qid)
            self.created_items.append(dl)
        self.accept()


class OptionsDialog(QDialog):
    """Multi-tab IDM Configuration Dialog."""

    def __init__(self, controller: AppController, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.controller = controller
        self.settings = AppSettings.from_dict(controller.settings.to_dict())
        self.setWindowTitle("NexusDM Configuration (Options)")
        self.setMinimumSize(660, 520)

        layout = QVBoxLayout(self)
        self.tabs = QTabWidget()
        layout.addWidget(self.tabs, 1)

        # --- Tab 1: General & Browser Integration ---
        gen_tab = QWidget()
        gl = QVBoxLayout(gen_tab)
        ui_box = QGroupBox("Application Behavior & Theme")
        uf = QFormLayout(ui_box)
        self.theme_combo = QComboBox()
        self.theme_combo.addItem("Cyberpunk 2077 (Futuristic)", "cyberpunk")
        self.theme_combo.addItem("Modern Dark (Fluent)", "dark")
        self.theme_combo.addItem("Clean Light", "light")
        theme_idx = self.theme_combo.findData(self.settings.theme)
        self.theme_combo.setCurrentIndex(theme_idx if theme_idx >= 0 else 0)
        self.tray_cb = QCheckBox("Minimize to system tray on close")
        self.tray_cb.setChecked(self.settings.minimize_to_tray)
        self.drop_cb = QCheckBox("Show floating Drop Target widget")
        self.drop_cb.setChecked(self.settings.show_drop_target)
        uf.addRow("Appearance:", self.theme_combo)
        uf.addRow("", self.tray_cb)
        uf.addRow("", self.drop_cb)
        gl.addWidget(ui_box)

        ext_box = QGroupBox("Browser Integration (Chrome / Edge MV3 + Native Messaging)")
        ef = QVBoxLayout(ext_box)
        self.bridge_status_lbl = QLabel()
        self._refresh_bridge_status()
        ef.addWidget(self.bridge_status_lbl)

        ef.addWidget(QLabel("Extra Extension IDs (comma-separated, optional if using bundled key):"))
        self.ext_ids_edit = QLineEdit(", ".join(self.settings.extension_ids))
        self.ext_ids_edit.setPlaceholderText("32-character extension ID from chrome://extensions")
        ef.addWidget(self.ext_ids_edit)

        b_row = QHBoxLayout()
        install_btn = QPushButton("Install / Repair Native Messaging Host")
        install_btn.setProperty("accent", True)
        install_btn.clicked.connect(self._install_native_host)
        open_ext_btn = QPushButton("Open Extension Folder")
        open_ext_btn.clicked.connect(self._open_extension_folder)
        b_row.addWidget(install_btn)
        b_row.addWidget(open_ext_btn)
        ef.addLayout(b_row)
        gl.addWidget(ext_box)
        gl.addStretch(1)
        self.tabs.addTab(gen_tab, "General")

        # --- Tab 2: File Types ---
        ft_tab = QWidget()
        ftl = QVBoxLayout(ft_tab)
        ftl.addWidget(QLabel("Automatically capture downloads with these file extensions (space/comma separated):"))
        self.exts_edit = QPlainTextEdit(" ".join(self.settings.capture_extensions))
        self.exts_edit.setMaximumHeight(110)
        ftl.addWidget(self.exts_edit)

        ftl.addWidget(QLabel("Don't start downloading automatically from these addresses (one domain per line):"))
        self.excl_edit = QPlainTextEdit("\n".join(self.settings.excluded_sites))
        self.excl_edit.setMaximumHeight(100)
        ftl.addWidget(self.excl_edit)

        self.ytdlp_cb = QCheckBox("Enable yt-dlp stream extraction fallback for web video pages")
        self.ytdlp_cb.setChecked(self.settings.ytdlp_fallback_enabled)
        ftl.addWidget(self.ytdlp_cb)
        ftl.addStretch(1)
        self.tabs.addTab(ft_tab, "File Types")

        # --- Tab 3: Save To ---
        sv_tab = QWidget()
        svl = QVBoxLayout(sv_tab)
        cat_form = QFormLayout()
        self.categories = self.controller.db.list_categories()
        self.cat_combo = QComboBox()
        for c in self.categories:
            self.cat_combo.addItem(c.name, c.id)
        self.cat_combo.currentIndexChanged.connect(self._on_cat_selected)
        self.cat_dir_edit = QLineEdit()
        self.cat_exts_edit = QLineEdit()
        cat_dir_row = QHBoxLayout()
        cat_dir_row.addWidget(self.cat_dir_edit, 1)
        cat_browse = QPushButton("Browse...")
        cat_browse.clicked.connect(self._browse_cat_dir)
        cat_dir_row.addWidget(cat_browse)

        cat_form.addRow("Category:", self.cat_combo)
        cat_form.addRow("Category Folder:", cat_dir_row)
        cat_form.addRow("Extensions:", self.cat_exts_edit)

        self.temp_dir_edit = QLineEdit(self.settings.temp_dir)
        self.dup_combo = QComboBox()
        self.dup_combo.addItem("Rename automatically (file (1).ext)", DuplicateAction.RENAME.value)
        self.dup_combo.addItem("Overwrite existing file", DuplicateAction.OVERWRITE.value)
        self.dup_combo.addItem("Skip if exists", DuplicateAction.SKIP.value)
        didx = self.dup_combo.findData(self.settings.duplicate_action)
        if didx >= 0:
            self.dup_combo.setCurrentIndex(didx)

        cat_form.addRow("Temporary Folder:", self.temp_dir_edit)
        cat_form.addRow("When File Exists:", self.dup_combo)
        svl.addLayout(cat_form)
        svl.addStretch(1)
        self._on_cat_selected()
        self.tabs.addTab(sv_tab, "Save To")

        # --- Tab 4: Connection ---
        cn_tab = QWidget()
        cnf = QFormLayout(cn_tab)
        self.conns_spin = QSpinBox()
        self.conns_spin.setRange(1, 32)
        self.conns_spin.setValue(self.settings.max_connections_per_download)

        self.g_limit_cb = QCheckBox("Enable global speed limiter")
        self.g_limit_cb.setChecked(self.settings.global_speed_limit_enabled)
        self.g_limit_spin = QSpinBox()
        self.g_limit_spin.setRange(10, 1_000_000)
        self.g_limit_spin.setSuffix(" KB/s")
        self.g_limit_spin.setValue(max(10, self.settings.global_speed_limit_kbps))

        self.retries_spin = QSpinBox()
        self.retries_spin.setRange(0, 20)
        self.retries_spin.setValue(self.settings.max_retries)
        self.timeout_spin = QSpinBox()
        self.timeout_spin.setRange(5, 300)
        self.timeout_spin.setSuffix(" s")
        self.timeout_spin.setValue(int(self.settings.timeout_seconds))
        self.ua_edit = QLineEdit(self.settings.user_agent)

        cnf.addRow("Default max connection number:", self.conns_spin)
        cnf.addRow("", self.g_limit_cb)
        cnf.addRow("Global max speed:", self.g_limit_spin)
        cnf.addRow("Retry attempts:", self.retries_spin)
        cnf.addRow("Socket timeout:", self.timeout_spin)
        cnf.addRow("Default User-Agent:", self.ua_edit)
        self.tabs.addTab(cn_tab, "Connection")

        # --- Tab 5: Proxy ---
        px_tab = QWidget()
        pxf = QFormLayout(px_tab)
        self.proxy_mode_combo = QComboBox()
        self.proxy_mode_combo.addItem("No proxy", "none")
        self.proxy_mode_combo.addItem("Use system proxy settings", "system")
        self.proxy_mode_combo.addItem("Manual proxy", "manual")
        pidx = self.proxy_mode_combo.findData(self.settings.proxy_mode)
        if pidx >= 0:
            self.proxy_mode_combo.setCurrentIndex(pidx)
        self.proxy_url_edit = QLineEdit(self.settings.proxy_url)
        self.proxy_url_edit.setPlaceholderText("http://127.0.0.1:8080")
        self.proxy_user_edit = QLineEdit(self.settings.proxy_username)
        self.proxy_pass_edit = QLineEdit(self.settings.proxy_password)
        self.proxy_pass_edit.setEchoMode(QLineEdit.EchoMode.Password)

        pxf.addRow("Proxy Mode:", self.proxy_mode_combo)
        pxf.addRow("Proxy URL:", self.proxy_url_edit)
        pxf.addRow("Username:", self.proxy_user_edit)
        pxf.addRow("Password:", self.proxy_pass_edit)
        self.tabs.addTab(px_tab, "Proxy")

        # --- Tab 6: Downloads & Antivirus ---
        dl_tab = QWidget()
        dlf = QFormLayout(dl_tab)
        self.show_info_cb = QCheckBox("Show Download File Info dialog before starting")
        self.show_info_cb.setChecked(self.settings.show_download_info_dialog)
        self.show_prog_cb = QCheckBox("Show Download Progress dialog")
        self.show_prog_cb.setChecked(self.settings.show_progress_dialog)
        self.show_complete_cb = QCheckBox("Show Download Complete popup dialog")
        self.show_complete_cb.setChecked(self.settings.show_download_complete_dialog)
        self.auto_close_cb = QCheckBox("Auto-close progress dialog upon completion")
        self.auto_close_cb.setChecked(self.settings.close_progress_on_complete)
        self.av_cb = QCheckBox("Automatically run antivirus check on completed downloads")
        self.av_cb.setChecked(self.settings.av_scan_enabled)
        self.av_path_edit = QLineEdit(self.settings.av_scanner_path)
        self.av_args_edit = QLineEdit(self.settings.av_scanner_args)

        dlf.addRow("", self.show_info_cb)
        dlf.addRow("", self.show_prog_cb)
        dlf.addRow("", self.show_complete_cb)
        dlf.addRow("", self.auto_close_cb)
        dlf.addRow("", self.av_cb)
        dlf.addRow("Antivirus EXE:", self.av_path_edit)
        dlf.addRow("Arguments:", self.av_args_edit)
        self.tabs.addTab(dl_tab, "Downloads")

        btns = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        btns.button(QDialogButtonBox.StandardButton.Ok).setProperty("accent", True)
        btns.accepted.connect(self._save_all)
        btns.rejected.connect(self.reject)
        layout.addWidget(btns)

    def _refresh_bridge_status(self) -> None:
        st = check_native_messaging_installed()
        c = "Registered" if st.get("chrome") else "Not installed"
        e = "Registered" if st.get("edge") else "Not installed"
        self.bridge_status_lbl.setText(f"Chrome Native Host: {c}   |   Edge Native Host: {e}")

    def _install_native_host(self) -> None:
        extra = [x.strip() for x in self.ext_ids_edit.text().split(",") if x.strip()]
        try:
            res = install_native_messaging_host(extra_extension_ids=extra)
            self._refresh_bridge_status()
            QMessageBox.information(
                self,
                "Browser Integration Installed",
                f"Registered Native Messaging host for Chrome & Edge.\n\nAllowed origins:\n{res['allowed_origins']}",
            )
        except Exception as exc:
            QMessageBox.warning(self, "Registration Failed", str(exc))

    def _open_extension_folder(self) -> None:
        ext_dir = find_extension_dir()
        if ext_dir and ext_dir.exists():
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(ext_dir)))

    def _on_cat_selected(self) -> None:
        cid = self.cat_combo.currentData()
        for c in self.categories:
            if c.id == cid:
                self.cat_dir_edit.setText(c.save_dir)
                self.cat_exts_edit.setText(" ".join(c.extensions))
                break

    def _browse_cat_dir(self) -> None:
        d = QFileDialog.getExistingDirectory(self, "Select Category Folder", self.cat_dir_edit.text())
        if d:
            self.cat_dir_edit.setText(d)
            self._commit_current_category()

    def _commit_current_category(self) -> None:
        cid = self.cat_combo.currentData()
        for c in self.categories:
            if c.id == cid:
                c.save_dir = self.cat_dir_edit.text().strip()
                c.extensions = [
                    x.strip().lower().lstrip(".")
                    for x in self.cat_exts_edit.text().replace(",", " ").split()
                    if x.strip()
                ]
                self.controller.db.upsert_category(c)
                break

    def _save_all(self) -> None:
        self._commit_current_category()
        s = self.settings
        s.theme = str(self.theme_combo.currentData() or "cyberpunk")
        s.minimize_to_tray = self.tray_cb.isChecked()
        s.show_drop_target = self.drop_cb.isChecked()
        s.extension_ids = [x.strip() for x in self.ext_ids_edit.text().split(",") if x.strip()]
        s.capture_extensions = [
            x.strip().lower().lstrip(".")
            for x in self.exts_edit.toPlainText().replace(",", " ").split()
            if x.strip()
        ]
        s.excluded_sites = [x.strip() for x in self.excl_edit.toPlainText().splitlines() if x.strip()]
        s.ytdlp_fallback_enabled = self.ytdlp_cb.isChecked()
        s.temp_dir = self.temp_dir_edit.text().strip() or s.temp_dir
        s.duplicate_action = str(self.dup_combo.currentData() or DuplicateAction.RENAME.value)
        s.max_connections_per_download = self.conns_spin.value()
        s.global_speed_limit_enabled = self.g_limit_cb.isChecked()
        s.global_speed_limit_kbps = self.g_limit_spin.value()
        s.max_retries = self.retries_spin.value()
        s.timeout_seconds = float(self.timeout_spin.value())
        s.user_agent = self.ua_edit.text().strip() or s.user_agent
        s.proxy_mode = str(self.proxy_mode_combo.currentData() or "none")
        s.proxy_url = self.proxy_url_edit.text().strip()
        s.proxy_username = self.proxy_user_edit.text().strip()
        s.proxy_password = self.proxy_pass_edit.text()
        s.show_download_info_dialog = self.show_info_cb.isChecked()
        s.show_progress_dialog = self.show_prog_cb.isChecked()
        s.show_download_complete_dialog = self.show_complete_cb.isChecked()
        s.close_progress_on_complete = self.auto_close_cb.isChecked()
        s.av_scan_enabled = self.av_cb.isChecked()
        s.av_scanner_path = self.av_path_edit.text().strip()
        s.av_scanner_args = self.av_args_edit.text().strip()

        self.controller.save_settings(s)
        self.accept()


class SchedulerDialog(QDialog):
    """IDM Scheduler & Queue Management Dialog."""

    def __init__(self, controller: AppController, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.controller = controller
        self.setWindowTitle("Scheduler & Queues")
        self.setMinimumSize(640, 440)
        self._current_qid: str | None = None

        layout = QHBoxLayout(self)

        # Left queues list
        left = QVBoxLayout()
        self.queue_list = QListWidget()
        self.queue_list.currentRowChanged.connect(self._on_queue_selected)
        left.addWidget(QLabel("Queues:"))
        left.addWidget(self.queue_list, 1)
        q_btns = QHBoxLayout()
        add_q_btn = QPushButton("+ New Queue")
        add_q_btn.clicked.connect(self._new_queue)
        del_q_btn = QPushButton("Delete")
        del_q_btn.clicked.connect(self._delete_queue)
        q_btns.addWidget(add_q_btn)
        q_btns.addWidget(del_q_btn)
        left.addLayout(q_btns)
        layout.addLayout(left, 1)

        # Right configuration
        right = QVBoxLayout()
        form = QFormLayout()
        self.name_edit = QLineEdit()
        self.conc_spin = QSpinBox()
        self.conc_spin.setRange(1, 16)
        self.sched_cb = QCheckBox("Enable automatic scheduled start")
        self.start_time_edit = QTimeEdit()
        self.start_time_edit.setDisplayFormat("HH:mm")
        self.stop_cb = QCheckBox("Stop queue at:")
        self.stop_time_edit = QTimeEdit()
        self.stop_time_edit.setDisplayFormat("HH:mm")

        days_row = QHBoxLayout()
        self.day_cbs: list[QCheckBox] = []
        for lbl in ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"):
            cb = QCheckBox(lbl)
            self.day_cbs.append(cb)
            days_row.addWidget(cb)

        self.comp_combo = QComboBox()
        for act in CompletionAction:
            self.comp_combo.addItem(act.value, act.value)

        form.addRow("Queue Name:", self.name_edit)
        form.addRow("Download files concurrently:", self.conc_spin)
        form.addRow("", self.sched_cb)
        form.addRow("Start time:", self.start_time_edit)
        form.addRow(self.stop_cb, self.stop_time_edit)
        form.addRow("Active days:", days_row)
        form.addRow("On queue completion:", self.comp_combo)
        right.addLayout(form)
        right.addStretch(1)

        act_row = QHBoxLayout()
        self.start_now_btn = QPushButton("Start Queue Now")
        self.start_now_btn.setProperty("accent", True)
        self.start_now_btn.clicked.connect(self._start_now)
        self.stop_now_btn = QPushButton("Stop Queue")
        self.stop_now_btn.clicked.connect(self._stop_now)
        save_btn = QPushButton("Save & Close")
        save_btn.clicked.connect(self._save_and_close)
        act_row.addWidget(self.start_now_btn)
        act_row.addWidget(self.stop_now_btn)
        act_row.addStretch(1)
        act_row.addWidget(save_btn)
        right.addLayout(act_row)
        layout.addLayout(right, 2)

        self._reload_list()

    def _reload_list(self, select_qid: str | None = None) -> None:
        self.queue_list.clear()
        self.queues = self.controller.db.list_queues()
        sel_row = 0
        for i, q in enumerate(self.queues):
            it = QListWidgetItem(q.name)
            it.setData(Qt.ItemDataRole.UserRole, q.id)
            self.queue_list.addItem(it)
            if select_qid and q.id == select_qid:
                sel_row = i
        if self.queues:
            self.queue_list.setCurrentRow(sel_row)

    def _on_queue_selected(self, row: int) -> None:
        if row < 0 or row >= len(self.queues):
            return
        self._commit_current()
        q = self.queues[row]
        self._current_qid = q.id
        self.name_edit.setText(q.name)
        self.name_edit.setEnabled(not q.is_system)
        self.conc_spin.setValue(q.max_concurrent)
        self.sched_cb.setChecked(q.schedule_enabled)
        self.start_time_edit.setTime(QTime.fromString(q.start_time, "HH:mm"))
        self.stop_cb.setChecked(q.stop_enabled)
        self.stop_time_edit.setTime(QTime.fromString(q.stop_time, "HH:mm"))
        for idx, cb in enumerate(self.day_cbs):
            cb.setChecked(idx in q.days_of_week)
        cidx = self.comp_combo.findData(q.completion_action)
        if cidx >= 0:
            self.comp_combo.setCurrentIndex(cidx)

    def _commit_current(self) -> None:
        if not self._current_qid:
            return
        q = self.controller.db.get_queue(self._current_qid)
        if not q:
            return
        if not q.is_system and self.name_edit.text().strip():
            q.name = self.name_edit.text().strip()
        q.max_concurrent = self.conc_spin.value()
        q.schedule_enabled = self.sched_cb.isChecked()
        q.start_time = self.start_time_edit.time().toString("HH:mm")
        q.stop_enabled = self.stop_cb.isChecked()
        q.stop_time = self.stop_time_edit.time().toString("HH:mm")
        q.days_of_week = [i for i, cb in enumerate(self.day_cbs) if cb.isChecked()]
        q.completion_action = str(self.comp_combo.currentData())
        self.controller.db.upsert_queue(q)

    def _new_queue(self) -> None:
        self._commit_current()
        qid = f"q_{uuid.uuid4().hex[:8]}"
        q = QueueConfig(id=qid, name=f"Custom Queue {len(self.queues)}", max_concurrent=3, is_system=False)
        self.controller.db.upsert_queue(q)
        self._reload_list(select_qid=qid)

    def _delete_queue(self) -> None:
        if not self._current_qid:
            return
        q = self.controller.db.get_queue(self._current_qid)
        if not q or q.is_system:
            QMessageBox.information(self, "Protected Queue", "System queues cannot be deleted.")
            return
        self.controller.db.delete_queue(q.id)
        self._current_qid = None
        self._reload_list()

    def _start_now(self) -> None:
        self._commit_current()
        if self._current_qid:
            self.controller.start_queue(self._current_qid)

    def _stop_now(self) -> None:
        if self._current_qid:
            self.controller.stop_queue(self._current_qid)

    def _save_and_close(self) -> None:
        self._commit_current()
        self.accept()


class SiteGrabberDialog(QDialog):
    """IDM 4-Step Site Grabber Wizard Dialog."""

    def __init__(self, controller: AppController, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.controller = controller
        self.setWindowTitle("NexusDM Site Grabber")
        self.setMinimumSize(700, 520)
        self._grabber = SiteGrabber(controller.settings)
        self._discovered: list[DiscoveredResource] = []
        self._crawl_future = None
        self._closed = False

        layout = QVBoxLayout(self)
        self.step_lbl = QLabel("Step 1 of 4: Start Page & Template")
        self.step_lbl.setStyleSheet("font-weight: 700; color: #38BDF8; font-size: 14px;")
        layout.addWidget(self.step_lbl)

        self.stack = QStackedWidget()
        layout.addWidget(self.stack, 1)

        # Step 1
        p1 = QWidget()
        f1 = QFormLayout(p1)
        self.proj_name_edit = QLineEdit("Site Grabber Project")
        self.start_url_edit = QLineEdit()
        self.start_url_edit.setPlaceholderText("https://example.com/gallery/")
        self.tmpl_combo = QComboBox()
        for k, meta in GRABBER_TEMPLATES.items():
            self.tmpl_combo.addItem(meta["label"], k)
        self.tmpl_combo.currentIndexChanged.connect(self._apply_template)
        f1.addRow("Project Name:", self.proj_name_edit)
        f1.addRow("Start Page URL:", self.start_url_edit)
        f1.addRow("Template:", self.tmpl_combo)
        self.stack.addWidget(p1)

        # Step 2
        p2 = QWidget()
        f2 = QFormLayout(p2)
        dir_row = QHBoxLayout()
        self.save_dir_edit = QLineEdit(str(Path(controller.settings.default_download_dir) / "Grabber"))
        b_btn = QPushButton("Browse...")
        b_btn.clicked.connect(self._browse_dir)
        dir_row.addWidget(self.save_dir_edit, 1)
        dir_row.addWidget(b_btn)
        self.queue_combo = QComboBox()
        for q in controller.db.list_queues():
            self.queue_combo.addItem(q.name, q.id)
        f2.addRow("Save Downloaded Files To:", dir_row)
        f2.addRow("Target Queue:", self.queue_combo)
        self.stack.addWidget(p2)

        # Step 3
        p3 = QWidget()
        f3 = QFormLayout(p3)
        self.depth_spin = QSpinBox()
        self.depth_spin.setRange(0, 6)
        self.depth_spin.setValue(2)
        self.domain_combo = QComboBox()
        self.domain_combo.addItem("Stay on exact domain", "same")
        self.domain_combo.addItem("Allow subdomains", "subdomains")
        self.domain_combo.addItem("Follow any domain", "any")
        self.inc_exts_edit = QLineEdit()
        self.exc_pats_edit = QPlainTextEdit()
        self.exc_pats_edit.setPlaceholderText("Optional exclude substrings/regex (one per line)")
        self.exc_pats_edit.setMaximumHeight(90)
        f3.addRow("Explore Depth:", self.depth_spin)
        f3.addRow("Domain Scope:", self.domain_combo)
        f3.addRow("Include Extensions:", self.inc_exts_edit)
        f3.addRow("Exclude Patterns:", self.exc_pats_edit)
        self.stack.addWidget(p3)

        # Step 4
        p4 = QWidget()
        v4 = QVBoxLayout(p4)
        self.crawl_status_lbl = QLabel("Ready to explore.")
        v4.addWidget(self.crawl_status_lbl)
        self.res_table = QTableWidget(0, 4)
        self.res_table.setHorizontalHeaderLabels(["Get", "File Name", "Type", "URL"])
        rh = self.res_table.horizontalHeader()
        rh.setMinimumSectionSize(40)
        rh.setStretchLastSection(False)
        for col, w in enumerate((48, 200, 88, 340)):
            rh.setSectionResizeMode(col, QHeaderView.ResizeMode.Interactive)
            self.res_table.setColumnWidth(col, w)
        v4.addWidget(self.res_table, 1)

        s4_btns = QHBoxLayout()
        self.stop_crawl_btn = QPushButton("Stop Exploring")
        self.stop_crawl_btn.clicked.connect(self._grabber.cancel)
        self.add_selected_btn = QPushButton("Add Checked to Download Queue")
        self.add_selected_btn.setProperty("accent", True)
        self.add_selected_btn.clicked.connect(self._enqueue_selected)
        s4_btns.addWidget(self.stop_crawl_btn)
        s4_btns.addStretch(1)
        s4_btns.addWidget(self.add_selected_btn)
        v4.addLayout(s4_btns)
        self.stack.addWidget(p4)

        # Nav footer
        nav = QHBoxLayout()
        self.back_btn = QPushButton("< Back")
        self.back_btn.clicked.connect(self._prev_step)
        self.next_btn = QPushButton("Next >")
        self.next_btn.setProperty("accent", True)
        self.next_btn.clicked.connect(self._next_step)
        close_btn = QPushButton("Close")
        close_btn.clicked.connect(self._close_cleanly)
        nav.addWidget(self.back_btn)
        nav.addWidget(self.next_btn)
        nav.addStretch(1)
        nav.addWidget(close_btn)
        layout.addLayout(nav)

        self._apply_template()
        self._update_nav()

    def _apply_template(self) -> None:
        key = str(self.tmpl_combo.currentData())
        exts = GRABBER_TEMPLATES.get(key, {}).get("extensions", [])
        self.inc_exts_edit.setText(" ".join(exts))

    def _browse_dir(self) -> None:
        d = QFileDialog.getExistingDirectory(self, "Select Save Folder", self.save_dir_edit.text())
        if d:
            self.save_dir_edit.setText(d)

    def _update_nav(self) -> None:
        idx = self.stack.currentIndex()
        titles = [
            "Step 1 of 4: Start Page & Template",
            "Step 2 of 4: Save Location & Queue",
            "Step 3 of 4: Crawl Depth & File Filters",
            "Step 4 of 4: Explore & Select Files",
        ]
        self.step_lbl.setText(titles[idx])
        self.back_btn.setEnabled(idx > 0)
        self.next_btn.setVisible(idx < 3)
        self.next_btn.setText("Start Exploring >" if idx == 2 else "Next >")

    def _prev_step(self) -> None:
        idx = self.stack.currentIndex()
        if idx > 0:
            self.stack.setCurrentIndex(idx - 1)
            self._update_nav()

    def _next_step(self) -> None:
        idx = self.stack.currentIndex()
        if idx == 0:
            url = self.start_url_edit.text().strip()
            if not url.startswith(("http://", "https://")):
                QMessageBox.warning(self, "Invalid URL", "Please enter a valid http:// or https:// start URL.")
                return
        if idx < 3:
            self.stack.setCurrentIndex(idx + 1)
            self._update_nav()
            if idx + 1 == 3:
                self._start_crawl()

    def _start_crawl(self) -> None:
        self._discovered.clear()
        self.res_table.setRowCount(0)
        self.stop_crawl_btn.setEnabled(True)
        self.crawl_status_lbl.setText("Starting crawl...")

        exts = [x.strip().lower().lstrip(".") for x in self.inc_exts_edit.text().replace(",", " ").split() if x.strip()]
        excls = [x.strip() for x in self.exc_pats_edit.toPlainText().splitlines() if x.strip()]
        updates: list[tuple[GrabberProgress, DiscoveredResource | None]] = []

        def on_upd(prog: GrabberProgress, res: DiscoveredResource | None) -> None:
            updates.append((prog, res))

        self._crawl_future = self.controller.run_grabber_future(
            self._grabber,
            start_url=self.start_url_edit.text().strip(),
            max_depth=self.depth_spin.value(),
            domain_mode=str(self.domain_combo.currentData()),
            include_extensions=exts,
            exclude_patterns=excls,
            on_update=on_upd,
        )

        def poll() -> None:
            if self._closed:
                return
            while updates:
                prog, res = updates.pop(0)
                self.crawl_status_lbl.setText(
                    f"Pages crawled: {prog.pages_crawled} | Queued: {prog.queued_pages} | Found: {prog.discovered_count}"
                )
                if res:
                    self._discovered.append(res)
                    r = self.res_table.rowCount()
                    self.res_table.insertRow(r)
                    chk = QTableWidgetItem()
                    chk.setCheckState(Qt.CheckState.Checked)
                    self.res_table.setItem(r, 0, chk)
                    self.res_table.setItem(r, 1, QTableWidgetItem(res.filename))
                    self.res_table.setItem(r, 2, QTableWidgetItem(res.extension.upper()))
                    self.res_table.setItem(r, 3, QTableWidgetItem(res.url))
            if self._crawl_future and not self._crawl_future.done():
                QTimer.singleShot(120, poll)
            else:
                self.stop_crawl_btn.setEnabled(False)
                proj = GrabberProject(
                    id=str(uuid.uuid4()),
                    name=self.proj_name_edit.text().strip() or "Grabber Project",
                    start_url=self.start_url_edit.text().strip(),
                    template=str(self.tmpl_combo.currentData()),
                    max_depth=self.depth_spin.value(),
                    same_domain_only=(self.domain_combo.currentData() == "same"),
                    include_extensions=exts,
                    exclude_patterns=excls,
                    save_dir=self.save_dir_edit.text().strip(),
                    discovered_urls=[d.url for d in self._discovered],
                )
                self.controller.db.upsert_grabber_project(proj)

        QTimer.singleShot(120, poll)

    def _enqueue_selected(self) -> None:
        qid = str(self.queue_combo.currentData() or "main")
        save_dir = self.save_dir_edit.text().strip()
        added = 0
        for row in range(self.res_table.rowCount()):
            if self.res_table.item(row, 0).checkState() == Qt.CheckState.Checked:
                res = self._discovered[row]
                dl = self.controller.build_download_item(
                    url=res.url,
                    filename=res.filename,
                    save_dir=save_dir,
                    queue_id=qid,
                    headers={"Referer": res.source_page},
                )
                self.controller.add_download(dl, start_now=False)
                added += 1
        if added > 0:
            self.controller.start_queue(qid)
        QMessageBox.information(self, "Site Grabber", f"Added {added} files to queue and started download.")

    def _close_cleanly(self) -> None:
        self._closed = True
        self._grabber.cancel()
        self.accept()

    def done(self, r: int) -> None:
        self._closed = True
        self._grabber.cancel()
        super().done(r)


class PropertiesDialog(QDialog):
    """Download Properties & 'Refresh Download Address' dialog."""

    def __init__(self, controller: AppController, item: DownloadItem, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.controller = controller
        self.item = item
        self.setWindowTitle(f"Properties — {item.filename}")
        self.setMinimumWidth(520)

        layout = QVBoxLayout(self)
        form = QFormLayout()
        self.url_edit = QLineEdit(item.url)
        self.fname_edit = QLineEdit(item.filename)
        self.dir_edit = QLineEdit(item.save_dir)
        self.desc_edit = QLineEdit(item.description)
        self.referer_edit = QLineEdit(item.headers.get("Referer", item.referer_page))
        self.size_lbl = QLabel(format_bytes(item.total_size))
        self.status_lbl = QLabel(item.status)

        form.addRow("Address (URL):", self.url_edit)
        form.addRow("File Name:", self.fname_edit)
        form.addRow("Save Folder:", self.dir_edit)
        form.addRow("Referer:", self.referer_edit)
        form.addRow("Description:", self.desc_edit)
        form.addRow("Size:", self.size_lbl)
        form.addRow("Status:", self.status_lbl)
        layout.addLayout(form)

        note = QLabel("Tip: Updating the URL preserves already-downloaded segment chunks so you can resume expired links.")
        note.setWordWrap(True)
        note.setStyleSheet("color: #94A3B8; font-size: 11px;")
        layout.addWidget(note)

        btns = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        btns.button(QDialogButtonBox.StandardButton.Ok).setProperty("accent", True)
        btns.accepted.connect(self._save)
        btns.rejected.connect(self.reject)
        layout.addWidget(btns)

    def _save(self) -> None:
        new_url = self.url_edit.text().strip()
        if new_url and new_url != self.item.url:
            self.item.url = new_url
            self.item.final_url = ""  # Forces re-probe on resume while preserving segments!
        self.item.filename = sanitize_filename(self.fname_edit.text().strip() or self.item.filename)
        self.item.save_dir = self.dir_edit.text().strip() or self.item.save_dir
        self.item.description = self.desc_edit.text().strip()
        ref = self.referer_edit.text().strip()
        if ref:
            self.item.headers["Referer"] = ref
        self.controller.db.upsert_download(self.item)
        self.controller.download_updated.emit(self.item)
        self.accept()


class ExtensionSetupDialog(QDialog):
    """Guided Chrome / Edge Browser Extension setup dialog launched from Setup or Help menu."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Install NexusDM Browser Extension (Chrome / Edge)")
        self.setMinimumWidth(580)

        ext_dir = find_extension_dir()
        self._ext_path = str(ext_dir) if ext_dir else "Extension folder not found"
        key = read_extension_key_from_manifest(ext_dir)
        ext_id = extension_id_from_public_key_b64(key) if key else "miaeebncpmdfelengfkecdmnojdbllif"

        layout = QVBoxLayout(self)

        intro = QLabel(
            "Google Chrome & Microsoft Edge block silent sideloading of local extensions on consumer Windows PCs. "
            "Native Messaging is already registered for your Extension ID — complete these 3 quick steps once:"
        )
        intro.setWordWrap(True)
        layout.addWidget(intro)

        steps_box = QGroupBox("3-Step Browser Extension Setup")
        sl = QVBoxLayout(steps_box)
        steps_lbl = QLabel(
            "1. Click <b>Open Chrome Extensions</b> (or Edge) below — this also copies the extension path.<br>"
            "2. Turn ON <b>Developer mode</b> (top-right toggle in Chrome, left panel in Edge).<br>"
            "3. Click <b>Load unpacked</b>, paste the copied path (<b>Ctrl+V</b>), and click <b>Select Folder</b>."
        )
        steps_lbl.setWordWrap(True)
        sl.addWidget(steps_lbl)

        path_row = QHBoxLayout()
        self.path_edit = QLineEdit(self._ext_path)
        self.path_edit.setReadOnly(True)
        copy_btn = QPushButton("Copy Path")
        copy_btn.clicked.connect(self._copy_path)
        folder_btn = QPushButton("Open Folder")
        folder_btn.clicked.connect(self._open_folder)
        path_row.addWidget(self.path_edit, 1)
        path_row.addWidget(copy_btn)
        path_row.addWidget(folder_btn)
        sl.addLayout(path_row)

        id_lbl = QLabel(f"Bundled Extension ID: {ext_id}")
        id_lbl.setStyleSheet("color: #94A3B8; font-size: 11px;")
        sl.addWidget(id_lbl)
        layout.addWidget(steps_box)

        self.status_lbl = QLabel()
        self._refresh_status()
        layout.addWidget(self.status_lbl)

        btn_row = QHBoxLayout()
        chrome_btn = QPushButton("Open Chrome Extensions")
        chrome_btn.setProperty("accent", True)
        chrome_btn.clicked.connect(lambda: self._open_browser("chrome"))

        edge_btn = QPushButton("Open Edge Extensions")
        edge_btn.clicked.connect(lambda: self._open_browser("edge"))

        repair_btn = QPushButton("Repair Native Host")
        repair_btn.clicked.connect(self._repair_host)

        close_btn = QPushButton("Done")
        close_btn.clicked.connect(self.accept)

        btn_row.addWidget(chrome_btn)
        btn_row.addWidget(edge_btn)
        btn_row.addWidget(repair_btn)
        btn_row.addStretch(1)
        btn_row.addWidget(close_btn)
        layout.addLayout(btn_row)

    def _refresh_status(self) -> None:
        st = check_native_messaging_installed()
        c = "Registered" if st.get("chrome") else "Not registered"
        e = "Registered" if st.get("edge") else "Not registered"
        self.status_lbl.setText(f"Native Messaging Bridge — Chrome: {c}   |   Edge: {e}")

    def _copy_path(self) -> None:
        QGuiApplication.clipboard().setText(self._ext_path)

    def _open_folder(self) -> None:
        p = Path(self._ext_path)
        if p.exists():
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(p)))

    def _repair_host(self) -> None:
        install_native_messaging_host()
        self._refresh_status()

    def _open_browser(self, which: str) -> None:
        import subprocess
        import winreg

        self._copy_path()
        exe_name = "chrome.exe" if which == "chrome" else "msedge.exe"
        target_url = "chrome://extensions/" if which == "chrome" else "edge://extensions/"
        exe_path = None

        for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
            try:
                sub = rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{exe_name}"
                with winreg.OpenKey(hive, sub) as k:
                    val, _ = winreg.QueryValueEx(k, "")
                    if val and Path(val).exists():
                        exe_path = val
                        break
            except OSError:
                pass

        if exe_path:
            subprocess.Popen(
                [exe_path, target_url],
                cwd=str(Path.home()),
                env=clean_subprocess_env(),
            )
        else:
            QMessageBox.information(
                self,
                "Browser Not Found",
                f"Could not locate {exe_name} automatically. Open {target_url} manually and paste:\n{self._ext_path}",
            )


class DownloadCompleteDialog(QDialog):
    """IDM 'Download complete' popup dialog with Open, Open with..., Open folder, and Don't show again."""

    def __init__(self, controller: AppController, item: DownloadItem, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.controller = controller
        self.item = item
        self.setWindowTitle("Download complete")
        self.setMinimumWidth(520)

        layout = QVBoxLayout(self)

        head_row = QHBoxLayout()
        badge = QLabel("✓")
        badge.setFixedSize(40, 40)
        badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        badge.setStyleSheet(
            "background-color: #052E24; color: #05FFA1; border: 1.5px solid #05FFA1; "
            "border-radius: 6px; font-size: 20px; font-weight: 700;"
        )
        head_row.addWidget(badge)

        text_col = QVBoxLayout()
        title_lbl = QLabel("Download complete")
        title_lbl.setStyleSheet("font-size: 15px; font-weight: 700; color: #FCEE0A;")
        size_bytes = max(0, int(item.total_size if item.total_size >= 0 else item.downloaded_size))
        sub_lbl = QLabel(f"Downloaded {format_bytes(size_bytes)} ({size_bytes:,} Bytes)")
        sub_lbl.setStyleSheet("color: #67E8F9; font-size: 12px;")
        text_col.addWidget(title_lbl)
        text_col.addWidget(sub_lbl)
        head_row.addLayout(text_col, 1)
        layout.addLayout(head_row)

        form = QFormLayout()
        self.addr_edit = QLineEdit(item.url)
        self.addr_edit.setReadOnly(True)
        self.path_edit = QLineEdit(str(item.target_path))
        self.path_edit.setReadOnly(True)
        form.addRow("Address:", self.addr_edit)
        form.addRow("The file saved as:", self.path_edit)
        layout.addLayout(form)

        btn_row = QHBoxLayout()
        self.open_btn = QPushButton("Open")
        self.open_btn.setProperty("accent", True)
        self.open_btn.setDefault(True)
        self.open_btn.clicked.connect(self._open_file)

        self.open_with_btn = QPushButton("Open with...")
        self.open_with_btn.clicked.connect(self._open_with)

        self.open_folder_btn = QPushButton("Open folder")
        self.open_folder_btn.clicked.connect(self._open_folder)

        self.close_btn = QPushButton("Close")
        self.close_btn.clicked.connect(self._close_dialog)

        btn_row.addWidget(self.open_btn)
        btn_row.addWidget(self.open_with_btn)
        btn_row.addWidget(self.open_folder_btn)
        btn_row.addStretch(1)
        btn_row.addWidget(self.close_btn)
        layout.addLayout(btn_row)

        self.dont_show_cb = QCheckBox("Don't show this dialog again")
        layout.addWidget(self.dont_show_cb)

    def _save_pref(self) -> None:
        if self.dont_show_cb.isChecked():
            s = self.controller.settings
            if s.show_download_complete_dialog:
                s.show_download_complete_dialog = False
                self.controller.save_settings(s)

    def _open_file(self) -> None:
        self._save_pref()
        p = self.item.target_path
        if p.exists():
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(p)))
        self.accept()

    def _open_with(self) -> None:
        import os
        import subprocess

        self._save_pref()
        p = self.item.target_path
        if p.exists() and os.name == "nt":
            subprocess.Popen(
                ["rundll32.exe", "shell32.dll,OpenAs_RunDLL", str(p)],
                env=clean_subprocess_env(),
            )
        self.accept()

    def _open_folder(self) -> None:
        import os
        import subprocess

        self._save_pref()
        p = self.item.target_path
        if os.name == "nt" and p.exists():
            subprocess.Popen(["explorer", "/select,", str(p)], env=clean_subprocess_env())
        elif Path(self.item.save_dir).exists():
            QDesktopServices.openUrl(QUrl.fromLocalFile(self.item.save_dir))
        self.accept()

    def _close_dialog(self) -> None:
        self._save_pref()
        self.accept()


class AboutDialog(QDialog):
    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        from .. import __version__

        self.setWindowTitle(f"About Korpus IDM v{__version__}")
        self.setMinimumWidth(420)
        layout = QVBoxLayout(self)
        title = QLabel(f"Korpus IDM — Modern Dark IDM v{__version__}")
        title.setStyleSheet("font-size: 16px; font-weight: 700; color: #38BDF8;")
        body = QLabel(
            "• Dynamic Multi-Segment HTTP/HTTPS Acceleration & Resume\n"
            "• Manifest V3 Chrome/Edge Integration + Native Messaging\n"
            "• Floating Video Grabber (MP4/WebM/HLS/DASH/yt-dlp + FFmpeg)\n"
            "• Batch Wildcards, Queues, Scheduler, Site Grabber & Speed Limiter"
        )
        body.setWordWrap(True)
        layout.addWidget(title)
        layout.addWidget(body)
        btns = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok)
        btns.accepted.connect(self.accept)
        layout.addWidget(btns)
