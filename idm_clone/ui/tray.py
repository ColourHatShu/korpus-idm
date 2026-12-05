"""System tray icon and menu for NexusDM."""

from __future__ import annotations

from PySide6.QtCore import Signal
from PySide6.QtGui import QAction, QIcon
from PySide6.QtWidgets import QMenu, QSystemTrayIcon, QWidget


class AppTrayIcon(QSystemTrayIcon):
    """Windows system tray integration with quick IDM actions."""

    restore_requested = Signal()
    add_url_requested = Signal()
    pause_all_requested = Signal()
    toggle_drop_target_requested = Signal()
    toggle_speed_limiter_requested = Signal(bool)
    exit_requested = Signal()

    def __init__(self, icon: QIcon, parent: QWidget | None = None) -> None:
        super().__init__(icon, parent)
        self.setToolTip("NexusDM (IDM Clone)")

        menu = QMenu(parent)
        self._act_restore = QAction("Open NexusDM", menu)
        self._act_restore.triggered.connect(self.restore_requested.emit)
        menu.addAction(self._act_restore)

        self._act_add = QAction("Add New Download...", menu)
        self._act_add.triggered.connect(self.add_url_requested.emit)
        menu.addAction(self._act_add)

        menu.addSeparator()

        self._act_drop = QAction("Show / Hide Drop Target", menu)
        self._act_drop.triggered.connect(self.toggle_drop_target_requested.emit)
        menu.addAction(self._act_drop)

        self._act_limit = QAction("Speed Limiter", menu)
        self._act_limit.setCheckable(True)
        self._act_limit.toggled.connect(self.toggle_speed_limiter_requested.emit)
        menu.addAction(self._act_limit)

        self._act_pause = QAction("Pause All Downloads", menu)
        self._act_pause.triggered.connect(self.pause_all_requested.emit)
        menu.addAction(self._act_pause)

        menu.addSeparator()

        self._act_exit = QAction("Exit", menu)
        self._act_exit.triggered.connect(self.exit_requested.emit)
        menu.addAction(self._act_exit)

        self.setContextMenu(menu)
        self.activated.connect(self._on_activated)

    def set_speed_limiter_checked(self, checked: bool) -> None:
        self._act_limit.blockSignals(True)
        self._act_limit.setChecked(checked)
        self._act_limit.blockSignals(False)

    def _on_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason in (
            QSystemTrayIcon.ActivationReason.DoubleClick,
            QSystemTrayIcon.ActivationReason.Trigger,
        ):
            self.restore_requested.emit()
