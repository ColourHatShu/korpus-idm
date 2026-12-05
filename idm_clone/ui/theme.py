"""Cyberpunk 2077, Modern Dark, and Clean Light QSS themes plus crisp QPainter vector icons."""

from __future__ import annotations

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QIcon, QImage, QLinearGradient, QPainter, QPainterPath, QPen, QPixmap, QRadialGradient


def render_brand_qimage(px: int = 256) -> QImage:
    """Renders an HD anti-aliased Cyberpunk 2077 NexusDM angled HUD icon at the requested pixel size."""
    img = QImage(px, px, QImage.Format.Format_RGBA8888)
    img.fill(Qt.GlobalColor.transparent)
    p = QPainter(img)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)

    m = max(1.5, px * 0.055)
    cut = px * 0.21
    path = QPainterPath()
    path.moveTo(m + cut, m)
    path.lineTo(px - m, m)
    path.lineTo(px - m, px - m - cut)
    path.lineTo(px - m - cut, px - m)
    path.lineTo(m, px - m)
    path.lineTo(m, m + cut)
    path.closeSubpath()

    # Deep Midnight-Slate chassis gradient + subtle cyan core glow
    bg_grad = QLinearGradient(0, 0, px, px)
    bg_grad.setColorAt(0.0, QColor("#18233C"))
    bg_grad.setColorAt(0.55, QColor("#0F1526"))
    bg_grad.setColorAt(1.0, QColor("#080C16"))
    p.setBrush(bg_grad)
    p.setPen(Qt.PenStyle.NoPen)
    p.drawPath(path)

    p.save()
    p.setClipPath(path)
    glow = QRadialGradient(QPointF(px * 0.5, px * 0.45), px * 0.46)
    glow.setColorAt(0.0, QColor(34, 211, 238, 52))
    glow.setColorAt(0.7, QColor(34, 211, 238, 12))
    glow.setColorAt(1.0, QColor(0, 0, 0, 0))
    p.fillRect(QRectF(0, 0, px, px), glow)

    # Subtle inner bevel stroke
    p.setBrush(Qt.BrushStyle.NoBrush)
    p.setPen(QPen(QColor(56, 189, 248, 55), max(1.0, px * 0.02)))
    p.drawPath(path)
    p.restore()

    # Crisp Cyber-Gold outer frame border
    border_pen = QPen(
        QColor("#F5D033"),
        max(1.5, px * 0.052),
        Qt.PenStyle.SolidLine,
        Qt.PenCapStyle.SquareCap,
        Qt.PenJoinStyle.MiterJoin,
    )
    p.setBrush(Qt.BrushStyle.NoBrush)
    p.setPen(border_pen)
    p.drawPath(path)

    # Soft cyan bloom beneath arrow
    cx = px * 0.50
    top_y = px * 0.22
    tip_y = px * 0.60
    wing_l = px * 0.30
    wing_r = px * 0.70
    wing_y = px * 0.44

    for width_mult, color in (
        (0.145, QColor(34, 211, 238, 60)),
        (0.095, QColor("#22D3EE")),
    ):
        arrow_pen = QPen(
            color,
            max(1.6, px * width_mult),
            Qt.PenStyle.SolidLine,
            Qt.PenCapStyle.RoundCap,
            Qt.PenJoinStyle.RoundJoin,
        )
        p.setPen(arrow_pen)
        p.drawLine(QPointF(cx, top_y), QPointF(cx, tip_y))
        p.drawLine(QPointF(wing_l, wing_y), QPointF(cx, tip_y + px * 0.015))
        p.drawLine(QPointF(wing_r, wing_y), QPointF(cx, tip_y + px * 0.015))

    # Crisp bright core highlight down arrow shaft
    if px >= 48:
        p.setPen(QPen(QColor("#A5F3FC"), max(1.0, px * 0.025), Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        p.drawLine(QPointF(cx, top_y + px * 0.02), QPointF(cx, tip_y - px * 0.03))

    # Cyber-Gold horizontal dock tray bar
    tray_pen = QPen(
        QColor("#F5D033"),
        max(1.6, px * 0.092),
        Qt.PenStyle.SolidLine,
        Qt.PenCapStyle.RoundCap,
    )
    p.setPen(tray_pen)
    p.drawLine(QPointF(px * 0.27, px * 0.76), QPointF(px * 0.73, px * 0.76))
    p.end()
    return img


def build_app_icon(size: int = 64) -> QIcon:
    """Builds multi-resolution QIcon for NexusDM windows and system tray."""
    icon = QIcon()
    for px in (16, 24, 32, 48, 64, 128, 256):
        icon.addPixmap(QPixmap.fromImage(render_brand_qimage(px)))
    return icon


def create_vector_icon(name: str, color: str = "#00F0FF", size: int = 24) -> QIcon:
    """Draws crisp HiDPI toolbar/tree icons without external image asset dependencies."""
    pm = QPixmap(size * 2, size * 2)
    pm.setDevicePixelRatio(2.0)
    pm.fill(Qt.GlobalColor.transparent)

    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    pen = QPen(QColor(color), 1.9, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
    p.setPen(pen)
    s = float(size)

    if name == "add":
        p.drawEllipse(QRectF(s * 0.14, s * 0.14, s * 0.72, s * 0.72))
        p.drawLine(QPointF(s * 0.5, s * 0.32), QPointF(s * 0.5, s * 0.68))
        p.drawLine(QPointF(s * 0.32, s * 0.5), QPointF(s * 0.68, s * 0.5))
    elif name == "resume":
        path = QPainterPath()
        path.moveTo(s * 0.30, s * 0.22)
        path.lineTo(s * 0.78, s * 0.50)
        path.lineTo(s * 0.30, s * 0.78)
        path.closeSubpath()
        p.setBrush(QColor(color))
        p.drawPath(path)
    elif name == "pause":
        p.setBrush(QColor(color))
        p.setPen(Qt.PenStyle.NoPen)
        p.drawRoundedRect(QRectF(s * 0.26, s * 0.22, s * 0.17, s * 0.56), 2, 2)
        p.drawRoundedRect(QRectF(s * 0.57, s * 0.22, s * 0.17, s * 0.56), 2, 2)
    elif name == "stop_all":
        p.setBrush(QColor(color))
        p.setPen(Qt.PenStyle.NoPen)
        p.drawRoundedRect(QRectF(s * 0.24, s * 0.24, s * 0.52, s * 0.52), 2, 2)
    elif name == "delete":
        p.drawLine(QPointF(s * 0.24, s * 0.30), QPointF(s * 0.76, s * 0.30))
        p.drawLine(QPointF(s * 0.38, s * 0.22), QPointF(s * 0.62, s * 0.22))
        p.drawRoundedRect(QRectF(s * 0.30, s * 0.30, s * 0.40, s * 0.48), 2, 2)
        p.drawLine(QPointF(s * 0.42, s * 0.42), QPointF(s * 0.42, s * 0.66))
        p.drawLine(QPointF(s * 0.58, s * 0.42), QPointF(s * 0.58, s * 0.66))
    elif name == "clean":
        p.drawLine(QPointF(s * 0.22, s * 0.54), QPointF(s * 0.42, s * 0.74))
        p.drawLine(QPointF(s * 0.42, s * 0.74), QPointF(s * 0.78, s * 0.30))
    elif name == "options":
        p.drawEllipse(QRectF(s * 0.33, s * 0.33, s * 0.34, s * 0.34))
        p.drawEllipse(QRectF(s * 0.16, s * 0.16, s * 0.68, s * 0.68))
    elif name == "scheduler":
        p.drawEllipse(QRectF(s * 0.16, s * 0.16, s * 0.68, s * 0.68))
        p.drawLine(QPointF(s * 0.50, s * 0.28), QPointF(s * 0.50, s * 0.52))
        p.drawLine(QPointF(s * 0.50, s * 0.52), QPointF(s * 0.68, s * 0.62))
    elif name == "grabber":
        p.drawEllipse(QRectF(s * 0.16, s * 0.16, s * 0.68, s * 0.68))
        p.drawEllipse(QRectF(s * 0.34, s * 0.16, s * 0.32, s * 0.68))
        p.drawLine(QPointF(s * 0.16, s * 0.50), QPointF(s * 0.84, s * 0.50))
    elif name == "batch":
        p.drawRoundedRect(QRectF(s * 0.18, s * 0.20, s * 0.46, s * 0.46), 2, 2)
        p.drawRoundedRect(QRectF(s * 0.36, s * 0.34, s * 0.46, s * 0.46), 2, 2)
    elif name == "speed":
        p.drawArc(QRectF(s * 0.16, s * 0.22, s * 0.68, s * 0.68), 0 * 16, 180 * 16)
        p.drawLine(QPointF(s * 0.50, s * 0.58), QPointF(s * 0.70, s * 0.34))
    elif name == "folder":
        p.drawRoundedRect(QRectF(s * 0.16, s * 0.28, s * 0.68, s * 0.50), 2, 2)
        p.drawLine(QPointF(s * 0.18, s * 0.28), QPointF(s * 0.42, s * 0.20))
    elif name == "queue_start":
        p.drawRoundedRect(QRectF(s * 0.16, s * 0.22, s * 0.68, s * 0.56), 2, 2)
        path = QPainterPath()
        path.moveTo(s * 0.40, s * 0.34)
        path.lineTo(s * 0.66, s * 0.50)
        path.lineTo(s * 0.40, s * 0.66)
        path.closeSubpath()
        p.setBrush(QColor(color))
        p.drawPath(path)
    elif name == "queue_stop":
        p.drawRoundedRect(QRectF(s * 0.16, s * 0.22, s * 0.68, s * 0.56), 2, 2)
        p.setBrush(QColor(color))
        p.drawRect(QRectF(s * 0.38, s * 0.38, s * 0.24, s * 0.24))

    p.end()
    return QIcon(pm)


CYBERPUNK_QSS = """
QMainWindow, QDialog, QWidget {
    background-color: #0E131F;
    color: #E2E8F0;
    font-family: "Segoe UI", system-ui, sans-serif;
    font-size: 13px;
}

QMenuBar {
    background-color: #121827;
    color: #CBD5E1;
    border-bottom: 1px solid #233252;
    padding: 4px 10px;
    font-weight: 600;
}
QMenuBar::item {
    padding: 5px 12px;
    border-radius: 5px;
}
QMenuBar::item:selected {
    background-color: #1E2942;
    color: #F5D033;
}
QMenu {
    background-color: #141C2F;
    color: #E2E8F0;
    border: 1px solid #2C4166;
    border-radius: 6px;
    padding: 5px;
}
QMenu::item {
    padding: 6px 24px 6px 12px;
    border-radius: 4px;
}
QMenu::item:selected {
    background-color: #22D3EE;
    color: #09101D;
    font-weight: 700;
}
QMenu::separator {
    height: 1px;
    background: #233252;
    margin: 4px 8px;
}

QToolBar {
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 #151D31, stop:1 #111727);
    border-bottom: 1px solid #263859;
    spacing: 6px;
    padding: 7px 10px;
}
QToolButton {
    background-color: #182238;
    color: #CBD5E1;
    border: 1px solid #253657;
    border-radius: 7px;
    padding: 6px 10px;
    font-size: 11px;
    font-weight: 600;
}
QToolButton:hover {
    background-color: #1F2D49;
    border-color: #38BDF8;
    color: #F8FAFC;
}
QToolButton:pressed {
    background-color: #F5D033;
    border-color: #F5D033;
    color: #0E131F;
}
QToolButton:checked {
    background-color: #2D260C;
    border-color: #F5D033;
    color: #F5D033;
}

QSplitter::handle {
    background-color: #1D2A44;
    width: 2px;
}
QSplitter::handle:hover {
    background-color: #38BDF8;
}

QTreeWidget, QTableWidget, QListWidget {
    background-color: #121827;
    alternate-background-color: #161F33;
    color: #E2E8F0;
    border: 1px solid #22304D;
    border-radius: 8px;
    gridline-color: #1D2942;
    selection-background-color: #1B3B55;
    selection-color: #F8FAFC;
    outline: 0;
}
QTreeWidget::item, QTableWidget::item, QListWidget::item {
    padding: 6px 8px;
}
QTreeWidget::item:hover, QTableWidget::item:hover, QListWidget::item:hover {
    background-color: #1A243B;
}
QTreeWidget::item:selected, QTableWidget::item:selected, QListWidget::item:selected {
    background-color: #1A3752;
    color: #F5D033;
    border-left: 2px solid #F5D033;
}

QHeaderView::section {
    background-color: #161E31;
    color: #7DD3FC;
    border: none;
    border-right: 1px solid #22304D;
    border-bottom: 2px solid #243554;
    padding: 8px 10px;
    font-weight: 700;
    font-size: 11px;
    letter-spacing: 0.4px;
    text-transform: uppercase;
}
QHeaderView::section:hover {
    background-color: #1C2740;
    color: #F5D033;
    border-bottom-color: #F5D033;
}

QTabWidget::pane {
    border: 1px solid #233354;
    border-radius: 6px;
    background-color: #121827;
    top: -1px;
}
QTabBar::tab {
    background-color: #151C2D;
    color: #94A3B8;
    border: 1px solid #223150;
    padding: 7px 14px;
    margin-right: 4px;
    border-top-left-radius: 6px;
    border-top-right-radius: 6px;
    font-weight: 600;
}
QTabBar::tab:selected {
    background-color: #121827;
    color: #F5D033;
    border-top: 2px solid #F5D033;
    border-bottom-color: #121827;
}

QGroupBox {
    border: 1px solid #233354;
    border-radius: 7px;
    margin-top: 12px;
    padding-top: 12px;
    font-weight: 700;
    color: #38BDF8;
}
QGroupBox::title {
    subcontrol-origin: margin;
    left: 10px;
    padding: 0 6px;
}

QLineEdit, QTextEdit, QPlainTextEdit, QSpinBox, QTimeEdit, QComboBox {
    background-color: #141C2E;
    color: #F1F5F9;
    border: 1px solid #26395E;
    border-radius: 6px;
    padding: 6px 10px;
    selection-background-color: #38BDF8;
    selection-color: #0E131F;
}
QLineEdit:focus, QTextEdit:focus, QPlainTextEdit:focus, QSpinBox:focus, QTimeEdit:focus, QComboBox:focus {
    border-color: #F5D033;
}
QComboBox::drop-down {
    border: none;
    width: 24px;
}

QPushButton {
    background-color: #18233A;
    color: #E2E8F0;
    border: 1px solid #2A3F66;
    border-radius: 6px;
    padding: 7px 15px;
    font-weight: 600;
}
QPushButton:hover {
    background-color: #1F2E4D;
    border-color: #38BDF8;
    color: #F8FAFC;
}
QPushButton:pressed {
    background-color: #22D3EE;
    color: #0E131F;
}
QPushButton[accent="true"] {
    background-color: #F5D033;
    color: #0E131F;
    border: 1px solid #F5D033;
    font-weight: 700;
}
QPushButton[accent="true"]:hover {
    background-color: #FDE047;
    border-color: #FEF08A;
}
QPushButton[danger="true"] {
    background-color: #4C0519;
    color: #FDA4AF;
    border: 1px solid #E11D48;
}
QPushButton[danger="true"]:hover {
    background-color: #E11D48;
    color: #FFFFFF;
}
QPushButton:disabled, QPushButton[accent="true"]:disabled {
    color: #52637D;
    background-color: #131928;
    border-color: #1F2B44;
}

QProgressBar {
    background-color: #0B101D;
    border: 1px solid #243659;
    border-radius: 5px;
    text-align: center;
    color: #F8FAFC;
    font-weight: 700;
    min-height: 20px;
}
QProgressBar::chunk {
    background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #0C4A6E, stop:1 #0891B2);
    border-radius: 4px;
}

QStatusBar {
    background-color: #101624;
    color: #94A3B8;
    border-top: 1px solid #223150;
    font-family: "Consolas", "Cascadia Mono", monospace;
    font-size: 11px;
}
QStatusBar::item {
    border: none;
}

QScrollBar:vertical {
    background: #0F1522;
    width: 10px;
    margin: 0;
}
QScrollBar::handle:vertical {
    background: #283A5E;
    min-height: 24px;
    border-radius: 5px;
}
QScrollBar::handle:vertical:hover {
    background: #38BDF8;
}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {
    height: 0;
}
QScrollBar:horizontal {
    background: #0F1522;
    height: 10px;
    margin: 0;
}
QScrollBar::handle:horizontal {
    background: #283A5E;
    min-width: 24px;
    border-radius: 5px;
}
QScrollBar::handle:horizontal:hover {
    background: #38BDF8;
}
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {
    width: 0;
}
"""


DARK_QSS = """
QMainWindow, QDialog, QWidget {
    background-color: #11141B;
    color: #E5E9F0;
    font-family: "Segoe UI", system-ui, sans-serif;
    font-size: 13px;
}
QMenuBar {
    background-color: #151922;
    color: #D8DEE9;
    border-bottom: 1px solid #242A38;
    padding: 2px 6px;
}
QMenuBar::item { padding: 5px 10px; border-radius: 5px; }
QMenuBar::item:selected { background-color: #252C3D; }
QMenu {
    background-color: #1A1F2B;
    color: #E5E9F0;
    border: 1px solid #2D3548;
    border-radius: 8px;
    padding: 4px;
}
QMenu::item { padding: 6px 24px 6px 12px; border-radius: 5px; }
QMenu::item:selected { background-color: #2563EB; color: #FFFFFF; }
QToolBar {
    background-color: #161A23;
    border-bottom: 1px solid #242A38;
    spacing: 4px;
    padding: 6px 8px;
}
QToolButton {
    background-color: transparent;
    color: #CBD5E1;
    border: 1px solid transparent;
    border-radius: 7px;
    padding: 6px 8px;
    font-size: 11px;
    font-weight: 500;
}
QToolButton:hover { background-color: #222938; border-color: #323C52; color: #FFFFFF; }
QToolButton:checked { background-color: #1E3A5F; border-color: #38BDF8; color: #38BDF8; }
QTreeWidget, QTableWidget, QListWidget {
    background-color: #131720;
    alternate-background-color: #171C27;
    color: #E5E9F0;
    border: 1px solid #232A38;
    border-radius: 8px;
    gridline-color: #1F2533;
    selection-background-color: #1E40AF;
    selection-color: #FFFFFF;
}
QHeaderView::section {
    background-color: #181D28;
    color: #94A3B8;
    border: none;
    border-right: 1px solid #242B3A;
    border-bottom: 1px solid #242B3A;
    padding: 7px 8px;
    font-weight: 600;
}
QTabWidget::pane { border: 1px solid #262E3F; border-radius: 8px; background-color: #151922; }
QTabBar::tab { background-color: #181D28; color: #94A3B8; border: 1px solid #262E3F; padding: 7px 14px; margin-right: 4px; border-top-left-radius: 6px; border-top-right-radius: 6px; }
QTabBar::tab:selected { background-color: #151922; color: #38BDF8; font-weight: 600; }
QLineEdit, QTextEdit, QPlainTextEdit, QSpinBox, QTimeEdit, QComboBox {
    background-color: #181D28;
    color: #F1F5F9;
    border: 1px solid #2E374B;
    border-radius: 6px;
    padding: 6px 9px;
}
QPushButton {
    background-color: #212838;
    color: #E2E8F0;
    border: 1px solid #323C52;
    border-radius: 6px;
    padding: 7px 14px;
    font-weight: 600;
}
QPushButton[accent="true"] { background-color: #2563EB; color: #FFFFFF; border-color: #3B82F6; }
QPushButton:disabled, QPushButton[accent="true"]:disabled {
    color: #64748B;
    background-color: #191E2A;
    border-color: #232A38;
}
QProgressBar { background-color: #1A202C; border: 1px solid #2A3244; border-radius: 6px; text-align: center; color: #F8FAFC; }
QProgressBar::chunk { background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #2563EB, stop:1 #38BDF8); border-radius: 5px; }
QStatusBar { background-color: #151922; color: #94A3B8; border-top: 1px solid #242A38; }
"""


LIGHT_QSS = """
QMainWindow, QDialog, QWidget {
    background-color: #F4F6FA;
    color: #0F172A;
    font-family: "Segoe UI", system-ui, sans-serif;
    font-size: 13px;
}
QMenuBar, QToolBar, QStatusBar {
    background-color: #FFFFFF;
    color: #1E293B;
    border-color: #E2E8F0;
}
QToolButton { background-color: transparent; color: #334155; border-radius: 6px; padding: 6px 8px; font-size: 11px; font-weight: 500; }
QToolButton:hover { background-color: #E2E8F0; }
QTreeWidget, QTableWidget, QListWidget {
    background-color: #FFFFFF;
    alternate-background-color: #F8FAFC;
    color: #0F172A;
    border: 1px solid #CBD5E1;
    border-radius: 8px;
    selection-background-color: #2563EB;
    selection-color: #FFFFFF;
}
QHeaderView::section {
    background-color: #F1F5F9;
    color: #475569;
    border: none;
    border-right: 1px solid #E2E8F0;
    border-bottom: 1px solid #E2E8F0;
    padding: 7px 8px;
    font-weight: 600;
}
QLineEdit, QTextEdit, QPlainTextEdit, QSpinBox, QTimeEdit, QComboBox {
    background-color: #FFFFFF;
    color: #0F172A;
    border: 1px solid #CBD5E1;
    border-radius: 6px;
    padding: 6px 9px;
}
QPushButton { background-color: #E2E8F0; color: #0F172A; border: 1px solid #CBD5E1; border-radius: 6px; padding: 7px 14px; font-weight: 600; }
QPushButton[accent="true"] { background-color: #2563EB; color: #FFFFFF; border-color: #1D4ED8; }
QPushButton:disabled, QPushButton[accent="true"]:disabled {
    color: #94A3B8;
    background-color: #E2E8F0;
    border-color: #CBD5E1;
}
QProgressBar { background-color: #E2E8F0; border: 1px solid #CBD5E1; border-radius: 6px; color: #0F172A; }
QProgressBar::chunk { background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #2563EB, stop:1 #0EA5E9); border-radius: 5px; }
"""


def get_stylesheet(theme: str = "cyberpunk") -> str:
    if theme == "light":
        return LIGHT_QSS
    if theme == "dark":
        return DARK_QSS
    return CYBERPUNK_QSS
