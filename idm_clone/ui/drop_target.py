"""Floating always-on-top IDM Drop Target widget accepting dragged URLs and showing live speed."""

from __future__ import annotations

from PySide6.QtCore import QPoint, QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QDragEnterEvent, QDropEvent, QLinearGradient, QMouseEvent, QPainter, QPainterPath, QPen, QPolygonF
from PySide6.QtWidgets import QLabel, QVBoxLayout, QWidget

from ..utils import format_speed


class DropTargetWidget(QWidget):
    """Floating translucent IDM Drop Target pill for quick drag-and-drop URL capture."""

    url_dropped = Signal(str)
    restore_requested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowFlags(
            Qt.WindowType.Tool
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAcceptDrops(True)
        self.setFixedSize(124, 78)
        self._drag_pos: QPoint | None = None
        self._drag_hover = False
        self._is_active = False

        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 8, 12, 8)
        layout.setSpacing(2)

        self._title = QLabel("Korpus IDM")
        self._title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._title.setStyleSheet(
            "color: #FCEE0A; font-weight: 800; font-size: 11px; letter-spacing: 0.6px; background: transparent;"
        )

        self._speed = QLabel("Drop URL")
        self._speed.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._speed.setStyleSheet("color: #00F0FF; font-weight: 700; font-size: 11px; background: transparent;")

        self._count = QLabel("HUD Ready")
        self._count.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._count.setStyleSheet("color: #7D8CA3; font-size: 9px; font-weight: 600; background: transparent;")

        layout.addWidget(self._title)
        layout.addWidget(self._speed)
        layout.addWidget(self._count)

    def update_stats(self, active_count: int, total_speed_bps: float) -> None:
        self._is_active = active_count > 0
        if active_count > 0:
            self._speed.setText(format_speed(total_speed_bps))
            self._speed.setStyleSheet("color: #05FFA1; font-weight: 700; font-size: 11px; background: transparent;")
            self._count.setText(f"{active_count} active")
            self._count.setStyleSheet("color: #FCEE0A; font-size: 9px; font-weight: 700; background: transparent;")
        else:
            self._speed.setText("Drop URL")
            self._speed.setStyleSheet("color: #00F0FF; font-weight: 700; font-size: 11px; background: transparent;")
            self._count.setText("HUD Ready")
            self._count.setStyleSheet("color: #7D8CA3; font-size: 9px; font-weight: 600; background: transparent;")
        self.update()

    def paintEvent(self, event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        r = QRectF(self.rect()).adjusted(2.0, 2.0, -2.0, -2.0)
        c = 11.0
        poly = QPolygonF(
            [
                QPointF(r.left() + c, r.top()),
                QPointF(r.right(), r.top()),
                QPointF(r.right(), r.bottom() - c),
                QPointF(r.right() - c, r.bottom()),
                QPointF(r.left(), r.bottom()),
                QPointF(r.left(), r.top() + c),
            ]
        )
        path = QPainterPath()
        path.addPolygon(poly)
        path.closeSubpath()

        bg = QLinearGradient(0, r.top(), 0, r.bottom())
        bg.setColorAt(0.0, QColor(12, 16, 28, 242))
        bg.setColorAt(1.0, QColor(7, 9, 15, 245))
        p.setBrush(bg)

        if self._drag_hover:
            border = QColor("#FCEE0A")
            width = 2.0
        elif self._is_active:
            border = QColor("#05FFA1")
            width = 1.6
        else:
            border = QColor("#00F0FF")
            width = 1.4
        p.setPen(QPen(border, width))
        p.drawPath(path)

        # Cyber-Yellow top-right accent strip
        p.setPen(QPen(QColor("#FCEE0A"), 2.2))
        p.drawLine(QPointF(r.right() - 22.0, r.top() + 1.5), QPointF(r.right() - 3.0, r.top() + 1.5))
        p.end()

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:  # noqa: N802
        md = event.mimeData()
        if md.hasUrls() or md.hasText():
            self._drag_hover = True
            self.update()
            event.acceptProposedAction()

    def dragLeaveEvent(self, event) -> None:  # noqa: N802
        self._drag_hover = False
        self.update()

    def dropEvent(self, event: QDropEvent) -> None:  # noqa: N802
        self._drag_hover = False
        self.update()
        md = event.mimeData()
        if md.hasUrls():
            for u in md.urls():
                s = u.toString()
                if s.startswith(("http://", "https://")):
                    self.url_dropped.emit(s)
                    event.acceptProposedAction()
                    return
        if md.hasText():
            txt = md.text().strip()
            if txt.startswith(("http://", "https://")):
                self.url_dropped.emit(txt)
                event.acceptProposedAction()

    def mousePressEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_pos = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
            event.accept()

    def mouseMoveEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if self._drag_pos is not None and event.buttons() & Qt.MouseButton.LeftButton:
            self.move(event.globalPosition().toPoint() - self._drag_pos)
            event.accept()

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        self._drag_pos = None

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        self.restore_requested.emit()
