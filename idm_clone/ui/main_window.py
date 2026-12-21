"""Main NexusDM (IDM Clone) window with menus, action toolbar, category/queue tree, and download list."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
import time
from typing import Any
from urllib.parse import unquote, urlparse
import uuid

from PySide6.QtCore import Qt, QTimer, QUrl
from PySide6.QtGui import QAction, QBrush, QCloseEvent, QColor, QDesktopServices, QGuiApplication, QKeySequence
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QSplitter,
    QStatusBar,
    QTableWidget,
    QTableWidgetItem,
    QToolBar,
    QToolButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ..engine import ProbeResult
from ..models import DownloadItem, DownloadStatus, MediaType
from ..utils import format_bytes, format_eta, format_speed, get_app_logger, get_log_file_path, sanitize_filename
from .app_controller import AppController
from .dialogs import (
    AboutDialog,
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
from .drop_target import DropTargetWidget
from .theme import build_app_icon, create_vector_icon, get_stylesheet
from .tray import AppTrayIcon
from .widgets import FuturisticProgressBar, SpeedSparklineWidget

_NON_VIDEO_FILE_EXTS = frozenset({
    ".7z", ".aac", ".apk", ".bin", ".bz2", ".csv", ".deb", ".dmg", ".doc", ".docx",
    ".epub", ".exe", ".flac", ".gif", ".gz", ".img", ".iso", ".jpeg", ".jpg", ".json",
    ".m4a", ".mp3", ".msi", ".msix", ".ogg", ".opus", ".pdf", ".png", ".ppt", ".pptx",
    ".rar", ".rpm", ".svg", ".tar", ".torrent", ".txt", ".wav", ".webp", ".xls", ".xlsx",
    ".xml", ".xz", ".zip",
})


def _has_explicit_non_video_ext(url: str, suggested_name: str = "") -> bool:
    for candidate in (suggested_name, unquote(urlparse(url).path)):
        if not candidate:
            continue
        ext = Path(candidate).suffix.lower()
        if ext in _NON_VIDEO_FILE_EXTS or (len(ext) == 4 and ext.startswith(".r") and ext[2:].isdigit()):
            return True
    return False


class SortableTableItem(QTableWidgetItem):
    """QTableWidgetItem sorting by numeric UserRole key when available."""

    def __init__(self, text: str, sort_value: Any = None) -> None:
        super().__init__(text)
        if sort_value is not None:
            self.setData(Qt.ItemDataRole.UserRole, sort_value)

    def __lt__(self, other: QTableWidgetItem) -> bool:
        a = self.data(Qt.ItemDataRole.UserRole)
        b = other.data(Qt.ItemDataRole.UserRole)
        if a is not None and b is not None:
            try:
                return a < b
            except TypeError:
                pass
        return super().__lt__(other)


class MainWindow(QMainWindow):
    """Main IDM desktop window."""

    COL_NAME = 0
    COL_SIZE = 1
    COL_STATUS = 2
    COL_PROGRESS = 3
    COL_ETA = 4
    COL_RATE = 5
    COL_CATEGORY = 6
    COL_ADDED = 7
    COL_DESC = 8

    def __init__(self, controller: AppController, enable_tray: bool = True) -> None:
        super().__init__()
        self.controller = controller
        self._force_exit = False
        self._shutting_down = False
        self._current_filter: tuple[str, str] = ("special", "all")
        self._search_text = ""
        self._progress_dialogs: dict[str, DownloadProgressDialog] = {}
        self._complete_dialogs: dict[str, DownloadCompleteDialog] = {}
        self._pending_probes: dict[str, dict[str, Any]] = {}
        self._items_cache: dict[str, DownloadItem] = {}
        self._cat_names: dict[str, str] = {}
        self._last_sb_refresh_ts: float = 0.0
        self._last_hud_spark_ts: float = 0.0

        from .. import __version__

        self.setWindowTitle(f"Korpus IDM v{__version__} — Internet Download Manager")
        self.setWindowIcon(build_app_icon())
        self.resize(1260, 730)

        self._apply_theme(self.controller.settings.theme)
        self._build_menus_and_toolbar()
        self._build_central_ui()
        self._apply_hud_theme_style(self.controller.settings.theme)
        self._build_status_bar()

        self.drop_target = DropTargetWidget()
        self.drop_target.url_dropped.connect(self._on_url_dropped)
        self.drop_target.restore_requested.connect(self._restore_from_tray)
        if self.controller.settings.show_drop_target:
            self.drop_target.show()

        self.tray_icon: AppTrayIcon | None = None
        if enable_tray and AppTrayIcon.isSystemTrayAvailable():
            self.tray_icon = AppTrayIcon(build_app_icon(), self)
            self.tray_icon.restore_requested.connect(self._restore_from_tray)
            self.tray_icon.add_url_requested.connect(self.open_add_url_dialog)
            self.tray_icon.pause_all_requested.connect(self.controller.pause_all)
            self.tray_icon.toggle_drop_target_requested.connect(self._toggle_drop_target)
            self.tray_icon.toggle_speed_limiter_requested.connect(self._toggle_speed_limiter)
            self.tray_icon.exit_requested.connect(self.exit_application)
            self.tray_icon.set_speed_limiter_checked(
                self.controller.settings.global_speed_limit_enabled
            )
            self.tray_icon.show()

        # Connect controller signals
        self.controller.download_added.connect(self._on_download_added)
        self.controller.download_updated.connect(self._on_download_updated)
        self.controller.download_removed.connect(self._on_download_removed)
        self.controller.download_completed.connect(self._on_download_completed)
        self.controller.queue_updated.connect(lambda _q: self._refresh_tree())
        self.controller.settings_changed.connect(self._on_settings_changed)
        self.controller.probe_finished.connect(self._on_probe_finished)
        self.controller.ipc_incoming_download.connect(self._on_ipc_incoming_download)
        self.controller.ipc_incoming_batch.connect(self._on_ipc_incoming_batch)

        self._refresh_tree()
        self._refresh_table()
        self._refresh_status_bar()

        self._ui_timer = QTimer(self)
        self._ui_timer.setInterval(500)
        self._ui_timer.timeout.connect(lambda: self._refresh_status_bar(from_timer=True))
        self._ui_timer.start()

    def _apply_theme(self, theme: str) -> None:
        app = QApplication.instance()
        if isinstance(app, QApplication):
            app.setStyleSheet(get_stylesheet(theme))
        self._apply_hud_theme_style(theme)

    def _apply_hud_theme_style(self, theme: str) -> None:
        if not hasattr(self, "_hud_deck"):
            return
        if theme == "light":
            self._hud_deck.setStyleSheet(
                "#cyberNetDeck { background-color: #FFFFFF; border: 1px solid #CBD5E1; "
                "border-left: 3px solid #2563EB; border-radius: 8px; }"
            )
            self._hud_title.setStyleSheet(
                "color: #1D4ED8; font-size: 12px; font-weight: 800; letter-spacing: 0.9px; background: transparent;"
            )
            for t in self._hud_tiles:
                t.setStyleSheet(
                    "QFrame#hudTile { background-color: #F1F5F9; border: 1px solid #CBD5E1; border-radius: 6px; padding: 2px 8px; }"
                )
        elif theme == "dark":
            self._hud_deck.setStyleSheet(
                "#cyberNetDeck { background-color: #161B26; border: 1px solid #2A3244; "
                "border-left: 3px solid #38BDF8; border-radius: 8px; }"
            )
            self._hud_title.setStyleSheet(
                "color: #38BDF8; font-size: 12px; font-weight: 800; letter-spacing: 0.9px; background: transparent;"
            )
            for t in self._hud_tiles:
                t.setStyleSheet(
                    "QFrame#hudTile { background-color: #10141D; border: 1px solid #263042; border-radius: 6px; padding: 2px 8px; }"
                )
        else:
            self._hud_deck.setStyleSheet(
                "#cyberNetDeck { background-color: #131B2E; border: 1px solid #243554; "
                "border-left: 3px solid #F5D033; border-radius: 8px; }"
            )
            self._hud_title.setStyleSheet(
                "color: #F5D033; font-size: 12px; font-weight: 800; letter-spacing: 0.9px; background: transparent;"
            )
            for t in self._hud_tiles:
                t.setStyleSheet(
                    "QFrame#hudTile { background-color: #0E1524; border: 1px solid #213150; border-radius: 6px; padding: 2px 8px; }"
                )

    def _build_menus_and_toolbar(self) -> None:
        mb = self.menuBar()

        # Tasks menu
        tasks_menu = mb.addMenu("&Tasks")
        act_add = QAction("Add New Download...", self)
        act_add.setShortcut(QKeySequence("Ctrl+N"))
        act_add.triggered.connect(lambda: self.open_add_url_dialog())
        tasks_menu.addAction(act_add)

        act_batch = QAction("Add Batch Download...", self)
        act_batch.setShortcut(QKeySequence("Ctrl+B"))
        act_batch.triggered.connect(lambda: self.open_batch_dialog())
        tasks_menu.addAction(act_batch)

        act_grabber = QAction("Run Site Grabber...", self)
        act_grabber.triggered.connect(self.open_site_grabber)
        tasks_menu.addAction(act_grabber)

        tasks_menu.addSeparator()
        act_exit = QAction("E&xit", self)
        act_exit.triggered.connect(self.exit_application)
        tasks_menu.addAction(act_exit)

        # File menu
        file_menu = mb.addMenu("&File")
        act_pause_sel = QAction("Stop / Pause Selected", self)
        act_pause_sel.triggered.connect(self.pause_selected)
        act_resume_sel = QAction("Resume Selected", self)
        act_resume_sel.triggered.connect(self.resume_selected)
        act_del_sel = QAction("Remove Selected", self)
        act_del_sel.setShortcut(QKeySequence.StandardKey.Delete)
        act_del_sel.triggered.connect(lambda: self.delete_selected(delete_files=False))
        file_menu.addActions([act_resume_sel, act_pause_sel, act_del_sel])

        # Downloads menu
        dl_menu = mb.addMenu("&Downloads")
        act_pause_all = QAction("Pause All", self)
        act_pause_all.triggered.connect(self.controller.pause_all)
        act_del_done = QAction("Delete All Completed", self)
        act_del_done.triggered.connect(self.delete_completed)
        act_sched = QAction("Scheduler & Queues...", self)
        act_sched.triggered.connect(self.open_scheduler)
        act_start_q = QAction("Start Main Queue", self)
        act_start_q.triggered.connect(lambda: self.controller.start_queue("main"))
        act_stop_q = QAction("Stop Main Queue", self)
        act_stop_q.triggered.connect(lambda: self.controller.stop_queue("main"))

        self._act_speed_limit = QAction("Speed Limiter", self)
        self._act_speed_limit.setCheckable(True)
        self._act_speed_limit.setChecked(self.controller.settings.global_speed_limit_enabled)
        self._act_speed_limit.toggled.connect(self._toggle_speed_limiter)

        act_opts = QAction("Options...", self)
        act_opts.setShortcut(QKeySequence("Ctrl+O"))
        act_opts.triggered.connect(self.open_options)

        dl_menu.addActions([act_pause_all, act_del_done])
        dl_menu.addSeparator()
        dl_menu.addActions([act_sched, act_start_q, act_stop_q])
        dl_menu.addSeparator()
        dl_menu.addAction(self._act_speed_limit)
        dl_menu.addAction(act_opts)

        # View menu
        view_menu = mb.addMenu("&View")
        self._act_drop_target = QAction("Show Drop Target", self)
        self._act_drop_target.setCheckable(True)
        self._act_drop_target.setChecked(self.controller.settings.show_drop_target)
        self._act_drop_target.triggered.connect(self._toggle_drop_target)

        act_toggle_theme = QAction("Switch Theme (Cyberpunk / Dark / Light)", self)
        act_toggle_theme.triggered.connect(self._toggle_theme)
        act_autofit_cols = QAction("Auto-fit Column Widths", self)
        act_autofit_cols.triggered.connect(self.autofit_table_columns)
        act_reset_cols = QAction("Reset Default Column Widths", self)
        act_reset_cols.triggered.connect(self.reset_table_columns)
        view_menu.addActions([self._act_drop_target, act_toggle_theme])
        view_menu.addSeparator()
        view_menu.addActions([act_autofit_cols, act_reset_cols])

        # Help menu
        help_menu = mb.addMenu("&Help")
        act_ext_setup = QAction("Browser Extension Setup...", self)
        act_ext_setup.triggered.connect(self.open_extension_setup)
        act_open_log = QAction("Open Diagnostics Log...", self)
        act_open_log.triggered.connect(self.open_diagnostics_log)
        act_about = QAction("About Korpus IDM...", self)
        act_about.triggered.connect(lambda: AboutDialog(self).exec())
        help_menu.addActions([act_ext_setup, act_open_log, act_about])

        # Toolbar
        tb = QToolBar("Main Toolbar")
        tb.setMovable(False)
        tb.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextUnderIcon)
        self.addToolBar(tb)

        def add_tb_btn(text: str, icon_name: str, color: str, callback, checkable: bool = False) -> QToolButton:
            btn = QToolButton(tb)
            btn.setText(text)
            btn.setIcon(create_vector_icon(icon_name, color))
            btn.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextUnderIcon)
            btn.setCheckable(checkable)
            if checkable:
                btn.toggled.connect(callback)
            else:
                btn.clicked.connect(callback)
            tb.addWidget(btn)
            return btn

        add_tb_btn("Add URL", "add", "#F5D033", lambda: self.open_add_url_dialog())
        add_tb_btn("Resume", "resume", "#34D399", self.resume_selected)
        add_tb_btn("Stop", "pause", "#FBBF24", self.pause_selected)
        add_tb_btn("Stop All", "stop_all", "#FB7185", self.controller.pause_all)
        tb.addSeparator()
        add_tb_btn("Delete", "delete", "#CBD5E1", lambda: self.delete_selected(delete_files=False))
        add_tb_btn("Del Done", "clean", "#94A3B8", self.delete_completed)
        tb.addSeparator()
        add_tb_btn("Options", "options", "#38BDF8", self.open_options)
        add_tb_btn("Scheduler", "scheduler", "#A78BFA", self.open_scheduler)
        add_tb_btn("Start Q", "queue_start", "#34D399", lambda: self.controller.start_queue(self._selected_queue_id()))
        add_tb_btn("Stop Q", "queue_stop", "#FB7185", lambda: self.controller.stop_queue(self._selected_queue_id()))
        tb.addSeparator()
        add_tb_btn("Grabber", "grabber", "#22D3EE", self.open_site_grabber)
        add_tb_btn("Batch", "batch", "#60A5FA", lambda: self.open_batch_dialog())
        self._tb_speed_btn = add_tb_btn(
            "Limiter",
            "speed",
            "#F5D033",
            self._toggle_speed_limiter,
            checkable=True,
        )
        self._tb_speed_btn.setChecked(self.controller.settings.global_speed_limit_enabled)

        # Spacer + Search filter box
        spacer = QWidget()
        spacer.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        sp_l = QHBoxLayout(spacer)
        sp_l.setContentsMargins(8, 0, 4, 0)
        sp_l.addStretch(1)
        self.search_edit = QLineEdit()
        self.search_edit.setPlaceholderText("Search downloads...")
        self.search_edit.setMinimumWidth(185)
        self.search_edit.setMaximumWidth(230)
        self.search_edit.textChanged.connect(self._on_search_changed)
        sp_l.addWidget(self.search_edit)
        tb.addWidget(spacer)

    def _build_central_ui(self) -> None:
        container = QWidget()
        root = QVBoxLayout(container)
        root.setContentsMargins(10, 8, 10, 8)
        root.setSpacing(8)

        # CyberNetDeck Live Telemetry HUD Strip
        self._hud_deck = QFrame()
        self._hud_deck.setObjectName("cyberNetDeck")
        hud_l = QHBoxLayout(self._hud_deck)
        hud_l.setContentsMargins(14, 7, 14, 7)
        hud_l.setSpacing(14)

        brand_col = QVBoxLayout()
        brand_col.setSpacing(1)
        self._hud_title = QLabel("KORPUS // NETDECK")
        self._hud_bridge = QLabel("● BRIDGE STANDBY")
        self._hud_bridge.setStyleSheet("color: #34D399; font-size: 10px; font-weight: 600; background: transparent;")
        brand_col.addWidget(self._hud_title)
        brand_col.addWidget(self._hud_bridge)
        hud_l.addLayout(brand_col)

        self._hud_sparkline = SpeedSparklineWidget(max_points=60, compact=True)
        self._hud_sparkline.setMinimumWidth(260)
        hud_l.addWidget(self._hud_sparkline, 1)

        def make_stat_tile(caption: str, init_val: str, color: str) -> tuple[QFrame, QLabel]:
            tile = QFrame()
            tile.setObjectName("hudTile")
            tl = QVBoxLayout(tile)
            tl.setContentsMargins(10, 4, 10, 4)
            tl.setSpacing(1)
            c_lbl = QLabel(caption)
            c_lbl.setStyleSheet("color: #64748B; font-size: 9px; font-weight: 700; letter-spacing: 0.6px; border: none; background: transparent;")
            v_lbl = QLabel(init_val)
            v_lbl.setStyleSheet(f"color: {color}; font-size: 12px; font-weight: 700; border: none; background: transparent;")
            tl.addWidget(c_lbl)
            tl.addWidget(v_lbl)
            return tile, v_lbl

        t_rate, self._hud_rate = make_stat_tile("LIVE RATE", "0 B/s", "#38BDF8")
        t_act, self._hud_active = make_stat_tile("ACTIVE", "0", "#F5D033")
        t_done, self._hud_done = make_stat_tile("COMPLETED", "0", "#34D399")
        self._hud_tiles = [t_rate, t_act, t_done]
        hud_l.addWidget(t_rate)
        hud_l.addWidget(t_act)
        hud_l.addWidget(t_done)

        self._hud_theme_btn = QPushButton(f"Theme: {self.controller.settings.theme.title()}")
        self._hud_theme_btn.setToolTip("Cycle Theme (Cyberpunk / Dark / Light)")
        self._hud_theme_btn.setStyleSheet(
            "QPushButton { background-color: #1A2540; color: #E2E8F0; border: 1px solid #2D436E; "
            "border-radius: 6px; padding: 6px 12px; font-size: 11px; font-weight: 700; } "
            "QPushButton:hover { border-color: #F5D033; color: #F5D033; }"
        )
        self._hud_theme_btn.clicked.connect(self._toggle_theme)
        hud_l.addWidget(self._hud_theme_btn)

        root.addWidget(self._hud_deck)

        splitter = QSplitter(Qt.Orientation.Horizontal)
        self._main_splitter = splitter

        # Left Category & Queue Tree
        self.tree = QTreeWidget()
        self.tree.setHeaderHidden(True)
        self.tree.setMinimumWidth(160)
        self.tree.setMaximumWidth(520)
        self.tree.currentItemChanged.connect(self._on_tree_selection)
        splitter.addWidget(self.tree)

        # Right Download Table
        self.table = QTableWidget(0, 9)
        self.table.setHorizontalHeaderLabels(
            ["File Name", "Size", "Status", "Progress", "Time Left", "Transfer Rate", "Category", "Added", "Description"]
        )
        self.table.setAlternatingRowColors(True)
        self.table.setShowGrid(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSortingEnabled(True)
        self.table.setHorizontalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(38)
        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._show_table_context_menu)
        self.table.doubleClicked.connect(self._on_table_double_click)

        hdr = self.table.horizontalHeader()
        hdr.setMinimumSectionSize(56)
        hdr.setStretchLastSection(False)
        for col in range(self.table.columnCount()):
            hdr.setSectionResizeMode(col, QHeaderView.ResizeMode.Interactive)
        self._default_col_widths = (300, 88, 112, 150, 86, 118, 96, 132, 140)
        saved_widths = list(self.controller.settings.table_column_widths or [])
        widths = (
            saved_widths
            if len(saved_widths) == self.table.columnCount() and all(int(w) >= 40 for w in saved_widths)
            else self._default_col_widths
        )
        for col, w in enumerate(widths):
            self.table.setColumnWidth(col, int(w))

        self._layout_save_timer = QTimer(self)
        self._layout_save_timer.setSingleShot(True)
        self._layout_save_timer.setInterval(250)
        self._layout_save_timer.timeout.connect(self._save_table_layout)
        hdr.sectionResized.connect(self._on_layout_changed)
        hdr.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        hdr.customContextMenuRequested.connect(self._show_header_context_menu)

        splitter.addWidget(self.table)
        tree_w = max(160, min(520, int(self.controller.settings.tree_panel_width or 225)))
        splitter.setSizes([tree_w, max(600, 1240 - tree_w)])
        splitter.splitterMoved.connect(self._on_layout_changed)
        root.addWidget(splitter, 1)
        self.setCentralWidget(container)

    def _build_status_bar(self) -> None:
        sb = QStatusBar()
        self.setStatusBar(sb)
        self._sb_count = QLabel("0 files")
        self._sb_speed = QLabel("Speed: 0 B/s")
        self._sb_limit = QLabel("Limiter: Off")
        self._sb_ipc = QLabel("Bridge: Ready")
        sb.addWidget(self._sb_count)
        sb.addPermanentWidget(self._make_sep())
        sb.addPermanentWidget(self._sb_speed)
        sb.addPermanentWidget(self._make_sep())
        sb.addPermanentWidget(self._sb_limit)
        sb.addPermanentWidget(self._make_sep())
        sb.addPermanentWidget(self._sb_ipc)

    @staticmethod
    def _make_sep() -> QFrame:
        sep = QFrame()
        sep.setFrameShape(QFrame.Shape.VLine)
        sep.setStyleSheet("color: #2A3142;")
        return sep

    # ------------------------------------------------------------------ Tree & Table Filtering
    def _selected_queue_id(self) -> str:
        kind, key = self._current_filter
        if kind == "queue":
            return key
        return "main"

    def _refresh_tree(self) -> None:
        if self._shutting_down:
            return
        items = self.controller.db.list_downloads()
        cats = self.controller.db.list_categories()
        queues = self.controller.db.list_queues()
        projects = self.controller.db.list_grabber_projects()
        self._items_cache = {d.id: d for d in items}
        self._cat_names = {c.id: c.name for c in cats}

        unfinished_cnt = sum(1 for d in items if d.status != DownloadStatus.COMPLETED.value)
        finished_cnt = sum(1 for d in items if d.status == DownloadStatus.COMPLETED.value)

        self.tree.blockSignals(True)
        self.tree.clear()

        def make_node(label: str, kind: str, key: str, icon_name: str = "folder", color: str = "#93C5FD") -> QTreeWidgetItem:
            node = QTreeWidgetItem([label])
            node.setData(0, Qt.ItemDataRole.UserRole, (kind, key))
            node.setIcon(0, create_vector_icon(icon_name, color, 18))
            return node

        all_node = make_node(f"All Downloads ({len(items)})", "special", "all", "clean", "#38BDF8")
        self.tree.addTopLevelItem(all_node)

        for c in cats:
            cnt = sum(1 for d in items if d.category_id == c.id)
            all_node.addChild(make_node(f"{c.name} ({cnt})", "category", c.id))

        unfin_node = make_node(f"Unfinished ({unfinished_cnt})", "special", "unfinished", "pause", "#F59E0B")
        fin_node = make_node(f"Finished ({finished_cnt})", "special", "finished", "clean", "#10B981")
        self.tree.addTopLevelItem(unfin_node)
        self.tree.addTopLevelItem(fin_node)

        grab_root = make_node(f"Grabber Projects ({len(projects)})", "special", "grabber", "grabber", "#38BDF8")
        for proj in projects:
            grab_root.addChild(make_node(proj.name, "grabber_proj", proj.id, "grabber", "#94A3B8"))
        self.tree.addTopLevelItem(grab_root)

        q_root = make_node("Queues", "special", "queues", "scheduler", "#A78BFA")
        for q in queues:
            cnt = sum(1 for d in items if d.queue_id == q.id)
            run_tag = " [Running]" if self.controller.coordinator.is_queue_running(q.id) else ""
            q_root.addChild(make_node(f"{q.name} ({cnt}){run_tag}", "queue", q.id, "queue_start", "#A78BFA"))
        self.tree.addTopLevelItem(q_root)

        self.tree.expandAll()
        self.tree.blockSignals(False)

    def _matches_filter(self, item: DownloadItem) -> bool:
        kind, key = self._current_filter
        if kind == "special":
            if key == "unfinished" and item.status == DownloadStatus.COMPLETED.value:
                return False
            if key == "finished" and item.status != DownloadStatus.COMPLETED.value:
                return False
        elif kind == "category":
            if item.category_id != key:
                return False
        elif kind == "queue":
            if item.queue_id != key:
                return False

        if self._search_text:
            q = self._search_text.lower()
            if q not in item.filename.lower() and q not in item.url.lower() and q not in item.description.lower():
                return False
        return True

    def _refresh_table(self) -> None:
        all_items = [d for d in self.controller.db.list_downloads() if self._matches_filter(d)]
        if not self._cat_names:
            self._cat_names = {c.id: c.name for c in self.controller.db.list_categories()}
        sorting = self.table.isSortingEnabled()
        self.table.setSortingEnabled(False)
        self.table.setRowCount(len(all_items))
        for row, item in enumerate(all_items):
            self._populate_row(row, item, in_place=False)
        self.table.setSortingEnabled(sorting)

    def _find_row_for_id(self, download_id: str) -> int:
        for row in range(self.table.rowCount()):
            cell = self.table.item(row, self.COL_NAME)
            if cell and cell.data(Qt.ItemDataRole.UserRole + 1) == download_id:
                return row
        return -1

    @staticmethod
    def _status_brush(status: str) -> QBrush:
        if status == DownloadStatus.COMPLETED.value:
            return QBrush(QColor("#34D399"))
        if status in (DownloadStatus.DOWNLOADING.value, DownloadStatus.CONNECTING.value):
            return QBrush(QColor("#38BDF8"))
        if status == DownloadStatus.MERGING.value:
            return QBrush(QColor("#A78BFA"))
        if status in (DownloadStatus.PAUSED.value, DownloadStatus.QUEUED.value):
            return QBrush(QColor("#FBBF24"))
        if status == DownloadStatus.ERROR.value:
            return QBrush(QColor("#FB7185"))
        return QBrush(QColor("#E2E8F0"))

    def _populate_row(self, row: int, item: DownloadItem, in_place: bool = False) -> None:
        cat_name = self._cat_names.get(item.category_id, item.category_id.title())
        is_unit = item.media_type in (MediaType.HLS.value, MediaType.DASH.value) and item.status != DownloadStatus.COMPLETED.value
        size_txt = f"{item.total_size} seg" if (is_unit and item.total_size > 0) else format_bytes(item.total_size)

        status_txt = item.status
        if item.status == DownloadStatus.ERROR.value and item.error_message:
            status_txt = f"Error: {item.error_message[:28]}"

        pct = int(round(item.progress_percent))
        eta_txt = format_eta(item.eta_seconds) if item.status == DownloadStatus.DOWNLOADING.value else "—"
        eta_key = item.eta_seconds if item.eta_seconds >= 0 else 1e12
        rate_txt = format_speed(item.speed_bps) if item.status == DownloadStatus.DOWNLOADING.value else "—"

        existing_name = self.table.item(row, self.COL_NAME)
        if in_place and existing_name is not None and existing_name.data(Qt.ItemDataRole.UserRole + 1) == item.id:
            # Grab ALL cell & progress widget refs BEFORE mutating sortable keys so live sorting can never split them
            sz_cell = self.table.item(row, self.COL_SIZE)
            st_cell = self.table.item(row, self.COL_STATUS)
            pr_cell = self.table.item(row, self.COL_PROGRESS)
            et_cell = self.table.item(row, self.COL_ETA)
            rt_cell = self.table.item(row, self.COL_RATE)
            cat_cell = self.table.item(row, self.COL_CATEGORY)
            pbar = self.table.cellWidget(row, self.COL_PROGRESS)

            if existing_name.text() != item.filename:
                existing_name.setText(item.filename)
                existing_name.setData(Qt.ItemDataRole.UserRole, item.filename.lower())
            if sz_cell and sz_cell.text() != size_txt:
                sz_cell.setText(size_txt)
                sz_cell.setData(Qt.ItemDataRole.UserRole, item.total_size)
            if st_cell:
                if st_cell.text() != status_txt:
                    st_cell.setText(status_txt)
                    st_cell.setForeground(self._status_brush(item.status))
                if st_cell.data(Qt.ItemDataRole.UserRole) != item.status:
                    st_cell.setData(Qt.ItemDataRole.UserRole, item.status)
            if pr_cell and pr_cell.data(Qt.ItemDataRole.UserRole) != pct:
                pr_cell.setData(Qt.ItemDataRole.UserRole, pct)
            if et_cell and et_cell.text() != eta_txt:
                et_cell.setText(eta_txt)
                et_cell.setData(Qt.ItemDataRole.UserRole, eta_key)
            if rt_cell and rt_cell.text() != rate_txt:
                rt_cell.setText(rate_txt)
                rt_cell.setData(Qt.ItemDataRole.UserRole, item.speed_bps)
            if cat_cell and cat_cell.text() != cat_name:
                cat_cell.setText(cat_name)
                cat_cell.setData(Qt.ItemDataRole.UserRole, cat_name.lower())
            if isinstance(pbar, FuturisticProgressBar):
                pbar.set_progress(item.progress_percent, item.status)
            return

        name_cell = SortableTableItem(item.filename, item.filename.lower())
        name_cell.setData(Qt.ItemDataRole.UserRole + 1, item.id)
        name_cell.setToolTip(item.url)

        size_cell = SortableTableItem(size_txt, item.total_size)

        status_cell = SortableTableItem(status_txt, item.status)
        status_cell.setForeground(self._status_brush(item.status))

        prog_cell = SortableTableItem("", pct)
        eta_cell = SortableTableItem(eta_txt, eta_key)
        rate_cell = SortableTableItem(rate_txt, item.speed_bps)
        cat_cell = SortableTableItem(cat_name, cat_name.lower())
        dt_str = datetime.fromtimestamp(item.created_at).strftime("%Y-%m-%d %H:%M")
        added_cell = SortableTableItem(dt_str, item.created_at)
        desc_cell = SortableTableItem(item.description, item.description.lower())

        self.table.setItem(row, self.COL_NAME, name_cell)
        self.table.setItem(row, self.COL_SIZE, size_cell)
        self.table.setItem(row, self.COL_STATUS, status_cell)
        self.table.setItem(row, self.COL_PROGRESS, prog_cell)
        self.table.setItem(row, self.COL_ETA, eta_cell)
        self.table.setItem(row, self.COL_RATE, rate_cell)
        self.table.setItem(row, self.COL_CATEGORY, cat_cell)
        self.table.setItem(row, self.COL_ADDED, added_cell)
        self.table.setItem(row, self.COL_DESC, desc_cell)

        pbar = self.table.cellWidget(row, self.COL_PROGRESS)
        if not isinstance(pbar, FuturisticProgressBar):
            pbar = FuturisticProgressBar(compact=True)
            pbar.setRange(0, 100)
            self.table.setCellWidget(row, self.COL_PROGRESS, pbar)
        pbar.set_progress(item.progress_percent, item.status)

    def _selected_download_ids(self) -> list[str]:
        ids: list[str] = []
        seen: set[str] = set()
        for idx in self.table.selectionModel().selectedRows():
            cell = self.table.item(idx.row(), self.COL_NAME)
            if cell:
                did = cell.data(Qt.ItemDataRole.UserRole + 1)
                if did and did not in seen:
                    seen.add(did)
                    ids.append(did)
        return ids

    # ------------------------------------------------------------------ Events / Signals
    def _on_tree_selection(self, current: QTreeWidgetItem | None, _prev) -> None:
        if not current:
            return
        data = current.data(0, Qt.ItemDataRole.UserRole)
        if data:
            self._current_filter = data
            self._refresh_table()

    def _on_search_changed(self, text: str) -> None:
        self._search_text = text.strip()
        self._refresh_table()

    def _on_download_added(self, item: DownloadItem) -> None:
        if self._shutting_down:
            return
        self._items_cache[item.id] = item
        self._refresh_tree()
        if self._matches_filter(item):
            sorting = self.table.isSortingEnabled()
            self.table.setSortingEnabled(False)
            self.table.insertRow(0)
            self._populate_row(0, item, in_place=False)
            self.table.setSortingEnabled(sorting)
        if (
            item.id not in self.controller.pre_downloading_ids
            and self.controller.settings.show_progress_dialog
            and item.status in (
                DownloadStatus.CONNECTING.value,
                DownloadStatus.DOWNLOADING.value,
                DownloadStatus.QUEUED.value,
            )
        ):
            self.open_progress_dialog(item)
        self._refresh_status_bar(from_timer=False)

    def _on_download_updated(self, item: DownloadItem) -> None:
        if self._shutting_down:
            return
        prev = self._items_cache.get(item.id)
        status_changed = prev is None or prev.status != item.status
        self._items_cache[item.id] = item

        row = self._find_row_for_id(item.id)
        if row >= 0:
            self._populate_row(row, item, in_place=True)
        elif self._matches_filter(item):
            self._refresh_table()
        dlg = self._progress_dialogs.get(item.id)
        if dlg and dlg.isVisible():
            dlg.refresh(item)
        self._refresh_status_bar(from_timer=status_changed)

    def _on_download_removed(self, download_id: str) -> None:
        if self._shutting_down:
            return
        self._items_cache.pop(download_id, None)
        dlg = self._progress_dialogs.pop(download_id, None)
        if dlg:
            dlg.close()
        row = self._find_row_for_id(download_id)
        if row >= 0:
            self.table.removeRow(row)
        self._refresh_tree()
        self._refresh_status_bar(from_timer=True)

    def _on_download_completed(self, item: DownloadItem) -> None:
        if self._shutting_down or item.id in self.controller.pre_downloading_ids:
            return
        self._items_cache[item.id] = item
        row = self._find_row_for_id(item.id)
        if row >= 0:
            self._populate_row(row, item, in_place=True)
        self._refresh_tree()
        self._refresh_status_bar(from_timer=True)
        if self.tray_icon:
            self.tray_icon.showMessage(
                "Download Complete",
                f"{item.filename} ({format_bytes(item.total_size)})",
                AppTrayIcon.MessageIcon.Information,
                3500,
            )
        if self.controller.settings.show_download_complete_dialog and item.id not in self._complete_dialogs:
            dlg = DownloadCompleteDialog(self.controller, item, parent=self)
            dlg.finished.connect(lambda _r, did=item.id: self._complete_dialogs.pop(did, None))
            self._complete_dialogs[item.id] = dlg
            dlg.show()
            dlg.raise_()

    def _on_settings_changed(self, settings) -> None:
        self._apply_theme(settings.theme)
        if hasattr(self, "_hud_theme_btn"):
            self._hud_theme_btn.setText(f"Theme: {settings.theme.title()}")
        self._act_speed_limit.blockSignals(True)
        self._act_speed_limit.setChecked(settings.global_speed_limit_enabled)
        self._act_speed_limit.blockSignals(False)
        self._tb_speed_btn.blockSignals(True)
        self._tb_speed_btn.setChecked(settings.global_speed_limit_enabled)
        self._tb_speed_btn.blockSignals(False)
        if self.tray_icon:
            self.tray_icon.set_speed_limiter_checked(settings.global_speed_limit_enabled)
        if settings.show_drop_target:
            self.drop_target.show()
        else:
            self.drop_target.hide()
        self._act_drop_target.setChecked(settings.show_drop_target)
        self._refresh_status_bar()

    def _refresh_status_bar(self, from_timer: bool = False) -> None:
        now = time.monotonic()
        if not from_timer and (now - self._last_sb_refresh_ts) < 0.2:
            return
        self._last_sb_refresh_ts = now

        items = list(self._items_cache.values()) if self._items_cache else self.controller.db.list_downloads()
        active = [d for d in items if d.status == DownloadStatus.DOWNLOADING.value]
        done_count = sum(1 for d in items if d.status == DownloadStatus.COMPLETED.value)
        total_speed = sum(d.speed_bps for d in active)
        self._sb_count.setText(f"{len(items)} downloads ({len(active)} active)")
        self._sb_speed.setText(f"Speed: {format_speed(total_speed)}")
        if self.controller.settings.global_speed_limit_enabled:
            self._sb_limit.setText(f"Limiter: {self.controller.settings.global_speed_limit_kbps} KB/s")
        else:
            self._sb_limit.setText("Limiter: Off")
        port = self.controller.ipc_port()
        self._sb_ipc.setText(f"Bridge: 127.0.0.1:{port}" if port else "Bridge: Off")
        self.drop_target.update_stats(len(active), total_speed)

        if hasattr(self, "_hud_sparkline"):
            self._hud_rate.setText(format_speed(total_speed))
            self._hud_active.setText(str(len(active)))
            self._hud_done.setText(str(done_count))
            if active:
                self._hud_bridge.setText(f"● TRANSFERRING • PORT {port or '--'}")
                self._hud_bridge.setStyleSheet("color: #38BDF8; font-size: 10px; font-weight: 700; background: transparent;")
            else:
                self._hud_bridge.setText(
                    f"● BRIDGE ONLINE • PORT {port}" if port else "● LOCAL ENGINE READY"
                )
                self._hud_bridge.setStyleSheet("color: #34D399; font-size: 10px; font-weight: 600; background: transparent;")

            if from_timer and (now - self._last_hud_spark_ts) >= 0.4:
                self._last_hud_spark_ts = now
                self._hud_sparkline.push_sample(total_speed if active else 0.0)

    # ------------------------------------------------------------------ User Actions
    def open_add_url_dialog(self, initial_url: str = "") -> None:
        dlg = AddUrlDialog(self, initial_url=initial_url)
        if dlg.exec() != dlg.DialogCode.Accepted:
            return
        data = dlg.result_data()
        self._start_url_capture(
            url=data["url"],
            headers=data["headers"],
            force_ytdlp=data["use_ytdlp"],
        )

    def _start_url_capture(
        self,
        url: str,
        headers: dict[str, str] | None = None,
        suggested_name: str = "",
        force_ytdlp: bool = False,
        mime_type: str = "",
        media_type: str = "",
        file_size: int = -1,
        format_id: str = "",
        referer_page: str = "",
        show_dialog: bool | None = None,
        original_url: str = "",
    ) -> None:
        if force_ytdlp:
            use_dialog = (
                self.controller.settings.show_download_info_dialog
                if show_dialog is None
                else show_dialog
            )
            if not use_dialog:
                item = self.controller.build_download_item(
                    url=url,
                    filename=suggested_name or "video.mp4",
                    headers=headers,
                    total_size=file_size,
                    resumable=True,
                    mime_type=mime_type,
                    media_type=MediaType.YTDLP.value,
                    media_format_id=format_id,
                    referer_page=referer_page,
                )
                created = self.controller.add_download(item, start_now=True)
                if self.controller.settings.show_progress_dialog:
                    self.open_progress_dialog(created)
                return

            info_dlg = DownloadFileInfoDialog(
                self.controller,
                url=url,
                filename=suggested_name or "video.mp4",
                total_size=file_size,
                resumable=True,
                mime_type=mime_type,
                media_type=MediaType.YTDLP.value,
                headers=headers,
                initial_format_id=format_id,
                referer_page=referer_page,
                parent=self,
            )
            if not format_id:
                info_dlg._fetch_ytdlp_formats()
            if info_dlg.exec() == info_dlg.DialogCode.Accepted and info_dlg.created_item:
                item = (
                    info_dlg.created_item
                    if getattr(info_dlg, "_reused_pre_item", False)
                    else self.controller.add_download(info_dlg.created_item, start_now=info_dlg.start_immediately)
                )
                if info_dlg.start_immediately:
                    if item.status == DownloadStatus.COMPLETED.value:
                        self._on_download_completed(item)
                    elif self.controller.settings.show_progress_dialog:
                        self.open_progress_dialog(item)
            return

        req_id = uuid.uuid4().hex
        self._pending_probes[req_id] = {
            "url": url,
            "headers": headers or {},
            "suggested_name": suggested_name,
            "mime_type": mime_type,
            "media_type": media_type,
            "file_size": file_size,
            "format_id": format_id,
            "referer_page": referer_page,
            "original_url": original_url,
            "show_dialog": (
                self.controller.settings.show_download_info_dialog
                if show_dialog is None
                else show_dialog
            ),
        }
        self.controller.probe_url_async(req_id, url, headers=headers, suggested_name=suggested_name or None)

    def _on_probe_finished(self, request_id: str, probe: ProbeResult | None, error_msg: str) -> None:
        meta = self._pending_probes.pop(request_id, None)
        if not meta:
            return

        url = meta["url"]
        orig_url = str(meta.get("original_url") or "").strip()
        if orig_url and orig_url != url and (probe is None or probe.status_code in (401, 403, 410)):
            get_app_logger().warning(
                "probe fallback_to_original_url status=%s url=%s orig=%s",
                probe.status_code if probe else "ERR",
                url[:80],
                orig_url[:80],
            )
            self._start_url_capture(
                url=orig_url,
                headers=meta["headers"],
                suggested_name=meta["suggested_name"],
                mime_type=meta["mime_type"],
                media_type=meta["media_type"],
                file_size=meta["file_size"],
                format_id=meta["format_id"],
                referer_page=meta["referer_page"],
                show_dialog=meta["show_dialog"],
                original_url="",
            )
            return
        headers = meta["headers"]
        suggested_name = meta["suggested_name"] or ""
        is_non_video_file = _has_explicit_non_video_ext(url, suggested_name)
        filename = probe.filename if probe else (suggested_name or sanitize_filename(url.split("/")[-1] or "download"))
        if is_non_video_file and Path(filename).suffix.lower() in ("", ".html", ".htm"):
            fallback_name = suggested_name or sanitize_filename(unquote(urlparse(url).path.split("/")[-1]) or "download")
            if Path(fallback_name).suffix:
                filename = fallback_name
        total_size = probe.total_size if (probe and probe.total_size >= 0) else meta["file_size"]
        resumable = probe.resumable if probe else False
        mime = (probe.mime_type if probe else "") or meta["mime_type"]
        if is_non_video_file and "text/html" in mime.lower() and meta["file_size"] > 0:
            total_size = meta["file_size"]
        mtype = meta["media_type"] or (probe.media_type if probe else MediaType.DIRECT.value)

        # If server returned text/html on a non-direct video page (and NOT an explicit archive/exe/doc file), offer yt-dlp
        if (
            "text/html" in mime.lower()
            and mtype == MediaType.DIRECT.value
            and not is_non_video_file
            and self.controller.settings.ytdlp_fallback_enabled
            and meta["show_dialog"]
        ):
            mtype = MediaType.YTDLP.value
            if not filename.endswith(".mp4"):
                filename = Path(filename).stem + ".mp4"

        if not meta["show_dialog"]:
            item = self.controller.build_download_item(
                url=url,
                filename=filename,
                headers=headers,
                total_size=total_size,
                resumable=resumable,
                mime_type=mime,
                media_type=mtype,
                media_format_id=meta.get("format_id", ""),
                referer_page=meta["referer_page"],
            )
            created = self.controller.add_download(item, start_now=True)
            if self.controller.settings.show_progress_dialog:
                self.open_progress_dialog(created)
            return

        dlg = DownloadFileInfoDialog(
            self.controller,
            url=url,
            filename=filename,
            total_size=total_size,
            resumable=resumable,
            mime_type=mime,
            media_type=mtype,
            headers=headers,
            initial_format_id=meta.get("format_id", ""),
            referer_page=meta["referer_page"],
            parent=self,
        )
        if dlg.exec() == dlg.DialogCode.Accepted and dlg.created_item:
            item = (
                dlg.created_item
                if getattr(dlg, "_reused_pre_item", False)
                else self.controller.add_download(dlg.created_item, start_now=dlg.start_immediately)
            )
            if dlg.start_immediately:
                if item.status == DownloadStatus.COMPLETED.value:
                    self._on_download_completed(item)
                elif self.controller.settings.show_progress_dialog:
                    self.open_progress_dialog(item)

    def _on_ipc_incoming_download(self, payload: dict[str, Any]) -> None:
        url = str(payload.get("url", "")).strip()
        if not url:
            return
        headers = dict(payload.get("headers") or {})
        if payload.get("referer") and "Referer" not in headers:
            headers["Referer"] = str(payload["referer"])
        if payload.get("userAgent") and "User-Agent" not in headers:
            headers["User-Agent"] = str(payload["userAgent"])
        if payload.get("cookies") and "Cookie" not in headers:
            headers["Cookie"] = str(payload["cookies"])

        self._restore_from_tray()
        self._start_url_capture(
            url=url,
            headers=headers,
            suggested_name=str(payload.get("filename") or ""),
            force_ytdlp=bool(payload.get("useYtdlp", False)),
            mime_type=str(payload.get("mimeType") or ""),
            media_type=str(payload.get("mediaType") or ""),
            file_size=int(payload.get("fileSize", -1) or -1),
            format_id=str(payload.get("formatId") or ""),
            referer_page=str(payload.get("pageUrl") or payload.get("referer") or ""),
            show_dialog=payload.get("showDialog"),
            original_url=str(payload.get("originalUrl") or ""),
        )

    def _on_ipc_incoming_batch(self, payload: dict[str, Any]) -> None:
        urls = list(payload.get("urls") or [])
        if not urls:
            return
        self._restore_from_tray()
        self.open_batch_dialog(initial_urls=urls)

    def _on_url_dropped(self, url: str) -> None:
        self._restore_from_tray()
        self._start_url_capture(url=url)

    def open_progress_dialog(self, item: DownloadItem) -> None:
        dlg = self._progress_dialogs.get(item.id)
        if dlg is None:
            dlg = DownloadProgressDialog(self.controller, item, parent=self)
            dlg.finished.connect(lambda _res, did=item.id: self._progress_dialogs.pop(did, None))
            self._progress_dialogs[item.id] = dlg
        dlg.refresh(item)
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()

    def open_batch_dialog(self, initial_urls: list[str] | None = None) -> None:
        dlg = BatchDownloadDialog(self.controller, initial_urls=initial_urls, parent=self)
        if dlg.exec() == dlg.DialogCode.Accepted:
            qid = None
            for it in dlg.created_items:
                qid = it.queue_id
                self.controller.add_download(it, start_now=False)
            if dlg.start_cb.isChecked() and qid:
                self.controller.start_queue(qid)

    def open_options(self) -> None:
        OptionsDialog(self.controller, parent=self).exec()

    def open_scheduler(self) -> None:
        SchedulerDialog(self.controller, parent=self).exec()
        self._refresh_tree()

    def open_site_grabber(self) -> None:
        SiteGrabberDialog(self.controller, parent=self).exec()
        self._refresh_tree()

    def open_extension_setup(self) -> None:
        ExtensionSetupDialog(parent=self).exec()

    def resume_selected(self) -> None:
        for did in self._selected_download_ids():
            item = self.controller.db.get_download(did)
            if item and item.status != DownloadStatus.COMPLETED.value:
                self.controller.start_download(did)
                if self.controller.settings.show_progress_dialog:
                    self.open_progress_dialog(item)

    def pause_selected(self) -> None:
        for did in self._selected_download_ids():
            self.controller.pause_download(did)

    def delete_selected(self, delete_files: bool = False) -> None:
        ids = self._selected_download_ids()
        if not ids:
            return
        msg = (
            f"Delete {len(ids)} selected download(s) AND remove downloaded files from disk?"
            if delete_files
            else f"Remove {len(ids)} selected download(s) from the list?"
        )
        ans = QMessageBox.question(self, "Confirm Delete", msg)
        if ans == QMessageBox.StandardButton.Yes:
            self.controller.delete_downloads(ids, delete_files=delete_files)

    def delete_completed(self) -> None:
        self.controller.delete_completed()

    def _toggle_speed_limiter(self, checked: bool) -> None:
        self.controller.set_global_speed_limit(
            checked,
            self.controller.settings.global_speed_limit_kbps,
        )

    def _toggle_drop_target(self) -> None:
        s = self.controller.settings
        s.show_drop_target = not s.show_drop_target
        self.controller.save_settings(s)

    def _toggle_theme(self) -> None:
        order = ("cyberpunk", "dark", "light")
        s = self.controller.settings
        try:
            idx = order.index(s.theme)
            s.theme = order[(idx + 1) % len(order)]
        except ValueError:
            s.theme = "cyberpunk"
        self.controller.save_settings(s)

    def _on_table_double_click(self, index) -> None:
        cell = self.table.item(index.row(), self.COL_NAME)
        if not cell:
            return
        did = cell.data(Qt.ItemDataRole.UserRole + 1)
        item = self.controller.db.get_download(did)
        if not item:
            return
        if item.status == DownloadStatus.COMPLETED.value and item.target_path.exists():
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(item.target_path)))
        else:
            self.open_progress_dialog(item)

    def _show_table_context_menu(self, pos) -> None:
        ids = self._selected_download_ids()
        if not ids:
            return
        item = self.controller.db.get_download(ids[0])
        if not item:
            return

        menu = QMenu(self)
        if item.status == DownloadStatus.COMPLETED.value and item.target_path.exists():
            act_open = menu.addAction("Open File")
            act_open.triggered.connect(lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(str(item.target_path))))
        act_folder = menu.addAction("Open Containing Folder")
        act_folder.triggered.connect(lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(item.save_dir)))

        menu.addSeparator()
        act_res = menu.addAction("Resume Download")
        act_res.triggered.connect(self.resume_selected)
        act_pau = menu.addAction("Pause Download")
        act_pau.triggered.connect(self.pause_selected)
        act_prog = menu.addAction("Show Progress Dialog")
        act_prog.triggered.connect(lambda: self.open_progress_dialog(item))
        act_redl = menu.addAction("Redownload from Beginning")
        act_redl.triggered.connect(lambda: self._redownload_item(item))

        q_menu = menu.addMenu("Move to Queue")
        for q in self.controller.db.list_queues():
            qa = q_menu.addAction(q.name)
            qa.triggered.connect(lambda _c=False, qid=q.id: self._move_to_queue(ids, qid))

        menu.addSeparator()
        act_copy = menu.addAction("Copy Download URL")
        act_copy.triggered.connect(lambda: QGuiApplication.clipboard().setText(item.url))
        act_prop = menu.addAction("Properties / Refresh Address...")
        act_prop.triggered.connect(lambda: PropertiesDialog(self.controller, item, self).exec())
        menu.addSeparator()
        act_del = menu.addAction("Remove from List")
        act_del.triggered.connect(lambda: self.delete_selected(delete_files=False))
        act_del_disk = menu.addAction("Delete Download & File from Disk")
        act_del_disk.triggered.connect(lambda: self.delete_selected(delete_files=True))

        menu.exec(self.table.viewport().mapToGlobal(pos))

    def _redownload_item(self, item: DownloadItem) -> None:
        item.segments = []
        item.downloaded_size = 0
        item.status = DownloadStatus.QUEUED.value
        item.error_message = ""
        self.controller.db.upsert_download(item)
        self.controller.start_download(item.id)
        if self.controller.settings.show_progress_dialog:
            self.open_progress_dialog(item)

    def _move_to_queue(self, ids: list[str], queue_id: str) -> None:
        for did in ids:
            it = self.controller.db.get_download(did)
            if it:
                it.queue_id = queue_id
                self.controller.db.upsert_download(it)
                self.controller.download_updated.emit(it)
        self._refresh_tree()

    def _on_layout_changed(self, *_args) -> None:
        if not self._shutting_down:
            self._layout_save_timer.start()

    def _save_table_layout(self) -> None:
        if self._shutting_down:
            return
        widths = [self.table.columnWidth(c) for c in range(self.table.columnCount())]
        tree_w = self._main_splitter.sizes()[0] if self._main_splitter.count() >= 1 else 225
        s = self.controller.settings
        if s.table_column_widths != widths or s.tree_panel_width != tree_w:
            s.table_column_widths = widths
            s.tree_panel_width = max(160, min(520, int(tree_w)))
            self.controller.save_settings(s)

    def autofit_table_columns(self) -> None:
        self.table.resizeColumnsToContents()
        for col in range(self.table.columnCount()):
            cur = self.table.columnWidth(col)
            floor = self._default_col_widths[col] if col == self.COL_PROGRESS else 68
            if cur < floor:
                self.table.setColumnWidth(col, floor)
            elif col == self.COL_NAME and cur > 520:
                self.table.setColumnWidth(col, 520)
        self._save_table_layout()

    def reset_table_columns(self) -> None:
        for col, w in enumerate(self._default_col_widths):
            self.table.setColumnWidth(col, w)
        self._main_splitter.setSizes([225, max(600, self.width() - 225)])
        self._save_table_layout()

    def _show_header_context_menu(self, pos) -> None:
        menu = QMenu(self)
        act_fit = menu.addAction("Auto-fit Column Widths")
        act_reset = menu.addAction("Reset Default Column Widths")
        chosen = menu.exec(self.table.horizontalHeader().mapToGlobal(pos))
        if chosen == act_fit:
            self.autofit_table_columns()
        elif chosen == act_reset:
            self.reset_table_columns()

    def open_diagnostics_log(self) -> None:
        log_path = get_log_file_path()
        if not log_path.exists():
            log_path.write_text("", encoding="utf-8")
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(log_path)))

    def _restore_from_tray(self) -> None:
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def closeEvent(self, event: QCloseEvent) -> None:  # noqa: N802
        if (
            not self._force_exit
            and self.controller.settings.minimize_to_tray
            and self.tray_icon is not None
            and self.tray_icon.isVisible()
        ):
            event.ignore()
            self.hide()
            return
        self._cleanup_resources()
        event.accept()

    def _cleanup_resources(self) -> None:
        self._shutting_down = True
        self._layout_save_timer.stop()
        self._ui_timer.stop()
        for dlg in list(self._progress_dialogs.values()):
            dlg.close()
        for dlg in list(self._complete_dialogs.values()):
            dlg.close()
        self.drop_target.close()
        if self.tray_icon:
            self.tray_icon.hide()
        self.controller.shutdown()

    def exit_application(self) -> None:
        self._force_exit = True
        self.close()
        app = QApplication.instance()
        if app:
            app.quit()
