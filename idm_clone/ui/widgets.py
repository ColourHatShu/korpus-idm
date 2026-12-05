"""Custom animated Cyberpunk HUD widgets for NexusDM (IDM Clone)."""

from __future__ import annotations

import math
import time

from PySide6.QtCore import QPointF, QRectF, Qt, QTimer
from PySide6.QtGui import (
    QColor,
    QFont,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPolygonF,
)
from PySide6.QtWidgets import QWidget

from ..models import DownloadStatus, SegmentState
from ..utils import format_speed

_ACTIVE_STATUSES = {
    DownloadStatus.DOWNLOADING.value,
    DownloadStatus.CONNECTING.value,
    DownloadStatus.MERGING.value,
    "Receiving data...",
}


def _chamfer_path(rect: QRectF, chamfer: float) -> QPainterPath:
    """Create a Cyberpunk top-left / bottom-right chamfered HUD polygon path."""
    c = min(chamfer, rect.width() * 0.22, rect.height() * 0.42)
    x0, y0, x1, y1 = rect.left(), rect.top(), rect.right(), rect.bottom()
    poly = QPolygonF(
        [
            QPointF(x0 + c, y0),
            QPointF(x1, y0),
            QPointF(x1, y1 - c),
            QPointF(x1 - c, y1),
            QPointF(x0, y1),
            QPointF(x0, y0 + c),
        ]
    )
    path = QPainterPath()
    path.addPolygon(poly)
    path.closeSubpath()
    return path


class FuturisticProgressBar(QWidget):
    """60 FPS smoothly interpolated Cyberpunk HUD progress bar with QProgressBar-compatible API."""

    def __init__(self, compact: bool = False, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.compact = compact
        self._min = 0
        self._max = 100
        self._target_value = 0.0
        self._target_pct = 0.0
        self._displayed_pct = 0.0
        self._status = ""
        self._text_visible = True
        self._sweep_phase = 0.0
        self._pulse_phase = 0.0
        self._last_tick = time.monotonic()

        if compact:
            self.setMinimumHeight(20)
            self.setMaximumHeight(24)
        else:
            self.setMinimumHeight(28)
            self.setMaximumHeight(34)

        self._timer = QTimer(self)
        self._timer.setInterval(16)
        self._timer.timeout.connect(self._on_tick)

    def setRange(self, minimum: int, maximum: int) -> None:
        self._min = int(minimum)
        self._max = int(maximum)
        self._sync_target_pct()
        self._ensure_timer()
        self.update()

    def setMinimum(self, minimum: int) -> None:
        self.setRange(minimum, self._max)

    def setMaximum(self, maximum: int) -> None:
        self.setRange(self._min, maximum)

    def setTextVisible(self, visible: bool) -> None:
        self._text_visible = bool(visible)
        self.update()

    def value(self) -> int:
        return int(round(self._target_value))

    def setValue(self, value: int | float) -> None:
        if self._max > self._min:
            v = max(float(self._min), min(float(self._max), float(value)))
            self._target_value = v
            self._target_pct = ((v - self._min) / (self._max - self._min)) * 100.0
        else:
            self._target_value = float(value)
            self._target_pct = 0.0
        self._ensure_timer()
        self.update()

    def set_progress(self, percent: float, status: str = "") -> None:
        self._status = status or ""
        pct = max(0.0, min(100.0, float(percent)))
        self._target_pct = pct
        if self._max > self._min:
            self._target_value = self._min + (pct / 100.0) * (self._max - self._min)
        else:
            self._target_value = pct
        if pct == 0.0 and self._displayed_pct > 95.0:
            self._displayed_pct = 0.0
        elif not self.isVisible() and not self._is_active():
            self._displayed_pct = pct
        self._ensure_timer()
        self.update()

    def _sync_target_pct(self) -> None:
        if self._max > self._min:
            self._target_pct = max(
                0.0,
                min(100.0, ((self._target_value - self._min) / (self._max - self._min)) * 100.0),
            )
        else:
            self._target_pct = 0.0

    def _is_active(self) -> bool:
        if self._status in _ACTIVE_STATUSES:
            return True
        if self._max == 0 and self._min == 0:
            return True
        return False

    def _needs_animation(self) -> bool:
        if not self.isVisible():
            return False
        return self._is_active() or abs(self._displayed_pct - self._target_pct) > 0.05

    def _ensure_timer(self) -> None:
        if self._needs_animation():
            if not self._timer.isActive():
                self._last_tick = time.monotonic()
                self._timer.start()
        elif self._timer.isActive():
            self._timer.stop()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._ensure_timer()

    def hideEvent(self, event) -> None:
        self._timer.stop()
        super().hideEvent(event)

    def closeEvent(self, event) -> None:
        self._timer.stop()
        super().closeEvent(event)

    def _on_tick(self) -> None:
        now = time.monotonic()
        dt = max(0.008, min(0.05, now - self._last_tick))
        self._last_tick = now

        diff = self._target_pct - self._displayed_pct
        if abs(diff) <= 0.04:
            self._displayed_pct = self._target_pct
        else:
            alpha = 1.0 - math.exp(-dt * 12.0)
            self._displayed_pct += diff * alpha

        self._sweep_phase = (self._sweep_phase + dt * 0.72) % 1.0
        self._pulse_phase = (self._pulse_phase + dt * 3.2) % (2.0 * math.pi)
        self.update()

        if not self._is_active() and abs(self._displayed_pct - self._target_pct) <= 0.04:
            self._displayed_pct = self._target_pct
            self._timer.stop()

    def _palette_for_status(self) -> tuple[QColor, QColor, QColor, QColor]:
        """Return calibrated low-glare (fill_start, fill_end, border_accent, ink_on_fill) colors."""
        st = self._status
        if st == DownloadStatus.COMPLETED.value or (not st and self._target_pct >= 99.95):
            # Velvet Cyber-Emerald gradient + luminous border + crisp ice-white text (>7:1 contrast)
            return QColor("#064E3B"), QColor("#0F766E"), QColor("#34D399"), QColor("#F8FAFC")
        if st == DownloadStatus.ERROR.value:
            return QColor("#4C0519"), QColor("#9F1239"), QColor("#FB7185"), QColor("#FFE4E6")
        if st == DownloadStatus.MERGING.value:
            return QColor("#4C1D95"), QColor("#0E7490"), QColor("#A78BFA"), QColor("#F8FAFC")
        if st in (DownloadStatus.PAUSED.value, DownloadStatus.QUEUED.value, DownloadStatus.CANCELLED.value):
            return QColor("#78350F"), QColor("#B45309"), QColor("#F5D033"), QColor("#FEF3C7")
        # Downloading: deep cyber-sapphire into luminous plasma-cyan
        return QColor("#0C4A6E"), QColor("#0891B2"), QColor("#22D3EE"), QColor("#F8FAFC")

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        if self.compact:
            v_pad = max(2.0, (self.height() - 22.0) * 0.5)
            outer = QRectF(self.rect()).adjusted(6.0, v_pad, -6.0, -v_pad)
        else:
            outer = QRectF(self.rect()).adjusted(1.0, 1.0, -1.0, -1.0)

        chamfer = 5.0 if self.compact else 8.0
        frame_path = _chamfer_path(outer, chamfer)

        # Deep slate track fill (calm on eyes)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor("#0B101D"))
        painter.drawPath(frame_path)

        c_start, c_end, c_border, c_ink = self._palette_for_status()
        is_indeterminate = (
            (self._min == 0 and self._max == 0)
            or (self._status == DownloadStatus.CONNECTING.value and self._displayed_pct < 1.0)
        )
        is_active = self._is_active()

        painter.save()
        painter.setClipPath(frame_path)

        # Subtle HUD grid ruler ticks
        painter.setPen(QPen(QColor(45, 65, 100, 90), 1.0))
        step = max(16, int(outer.width() / 10))
        for gx in range(int(outer.left()) + step, int(outer.right()), step):
            painter.drawLine(gx, int(outer.top()) + 3, gx, int(outer.bottom()) - 3)

        if is_indeterminate:
            beam_w = max(36.0, outer.width() * 0.28)
            travel = outer.width() + beam_w
            bx = outer.left() - beam_w + self._sweep_phase * travel
            beam_rect = QRectF(bx, outer.top(), beam_w, outer.height())
            grad = QLinearGradient(beam_rect.left(), 0, beam_rect.right(), 0)
            grad.setColorAt(0.0, QColor(34, 211, 238, 0))
            grad.setColorAt(0.5, QColor(34, 211, 238, 190))
            grad.setColorAt(0.85, QColor(245, 208, 51, 210))
            grad.setColorAt(1.0, QColor(245, 208, 51, 0))
            painter.fillRect(beam_rect, grad)
        else:
            frac = max(0.0, min(1.0, self._displayed_pct / 100.0))
            fill_w = outer.width() * frac
            if fill_w > 0.5:
                fill_rect = QRectF(outer.left(), outer.top(), fill_w, outer.height())
                grad = QLinearGradient(fill_rect.left(), 0, fill_rect.right(), 0)
                grad.setColorAt(0.0, c_start)
                grad.setColorAt(1.0, c_end)
                painter.fillRect(fill_rect, grad)

                # Soft translucent sheen stripes & photon pulse while actively streaming
                if is_active:
                    painter.save()
                    painter.setClipRect(fill_rect)
                    stripe_w = 18.0
                    offset = self._sweep_phase * stripe_w * 2.0
                    painter.setPen(QPen(QColor(255, 255, 255, 20), 4.0))
                    x = outer.left() - outer.height() - offset
                    while x < fill_rect.right() + outer.height():
                        painter.drawLine(
                            QPointF(x, outer.bottom() + 2),
                            QPointF(x + outer.height(), outer.top() - 2),
                        )
                        x += stripe_w

                    if fill_w > 18.0:
                        pulse_w = min(72.0, max(22.0, fill_w * 0.35))
                        px = outer.left() - pulse_w + self._sweep_phase * (fill_w + pulse_w)
                        pulse_rect = QRectF(px, outer.top(), pulse_w, outer.height())
                        p_grad = QLinearGradient(pulse_rect.left(), 0, pulse_rect.right(), 0)
                        p_grad.setColorAt(0.0, QColor(56, 189, 248, 0))
                        p_grad.setColorAt(0.5, QColor(255, 255, 255, 72))
                        p_grad.setColorAt(1.0, QColor(245, 208, 51, 0))
                        painter.fillRect(pulse_rect, p_grad)
                    painter.restore()

                # Subtle top highlight inside bar
                painter.setPen(QPen(QColor(c_border.red(), c_border.green(), c_border.blue(), 110), 1.0))
                painter.drawLine(
                    QPointF(outer.left() + chamfer * 0.7, outer.top() + 1.5),
                    QPointF(max(outer.left() + chamfer * 0.7, fill_rect.right() - 2.0), outer.top() + 1.5),
                )

                # Soft Cyber-Gold laser edge at active fill frontier
                if is_active and 1.0 < fill_w < outer.width() - 1.5:
                    glow_alpha = int(170 + 65 * math.sin(self._pulse_phase))
                    head_x = fill_rect.right()
                    painter.setPen(QPen(QColor(245, 208, 51, glow_alpha // 2), 4.0))
                    painter.drawLine(QPointF(head_x, outer.top()), QPointF(head_x, outer.bottom()))
                    painter.setPen(QPen(QColor(248, 250, 252, glow_alpha), 1.6))
                    painter.drawLine(QPointF(head_x, outer.top()), QPointF(head_x, outer.bottom()))

        painter.restore()

        # Subtle HUD frame outline
        frame_border = QColor(c_border)
        if self._status == DownloadStatus.ERROR.value and self._displayed_pct <= 0.5:
            frame_border.setAlpha(155)
        painter.setPen(QPen(frame_border, 1.2))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawPath(frame_path)

        # Cyber-Gold top-left micro notch
        if not self.compact:
            painter.setPen(QPen(QColor("#F5D033"), 2.0))
            painter.drawLine(
                QPointF(outer.left() + chamfer + 1, outer.top() + 1.0),
                QPointF(outer.left() + chamfer + 14, outer.top() + 1.0),
            )

        # High-contrast centered tabular percentage text (always razor-sharp on calm dark fills)
        if self._text_visible and not is_indeterminate:
            label = f"{self._displayed_pct:.0f}%" if self.compact else f"{self._displayed_pct:.1f}%"
            font = QFont("Segoe UI", 9 if self.compact else 10)
            font.setBold(True)
            painter.setFont(font)
            text_rect = outer.adjusted(1, 0, -1, 0)
            painter.setPen(QColor(5, 8, 16, 200))
            painter.drawText(text_rect.translated(0.8, 0.8), Qt.AlignmentFlag.AlignCenter, label)
            painter.setPen(c_ink if self._displayed_pct >= 50.0 else QColor("#E2E8F0"))
            painter.drawText(text_rect, Qt.AlignmentFlag.AlignCenter, label)


class SegmentedProgressBar(QWidget):
    """60 FPS smoothly animated IDM-style multi-connection byte-range progress bar."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setMinimumHeight(28)
        self.setMaximumHeight(34)
        self._segments: list[SegmentState] = []
        self._displayed_bytes: dict[int, float] = {}
        self._total_size: int = 0
        self._is_completed: bool = False
        self._status: str = ""
        self._pulse_phase = 0.0
        self._last_tick = time.monotonic()

        self._timer = QTimer(self)
        self._timer.setInterval(16)
        self._timer.timeout.connect(self._on_tick)

    def set_state(
        self,
        segments: list[SegmentState],
        total_size: int,
        is_completed: bool = False,
        status: str = "",
    ) -> None:
        self._segments = list(segments)
        self._total_size = max(0, total_size)
        self._is_completed = is_completed
        self._status = status or ""

        active_indices = {seg.index for seg in self._segments}
        for idx in list(self._displayed_bytes):
            if idx not in active_indices:
                del self._displayed_bytes[idx]
        for seg in self._segments:
            if seg.index not in self._displayed_bytes:
                self._displayed_bytes[seg.index] = float(seg.downloaded_bytes)

        self._ensure_timer()
        self.update()

    def _has_active_segment(self) -> bool:
        if self._is_completed:
            return False
        if self._status in _ACTIVE_STATUSES:
            return True
        return any(s.status == "downloading" for s in self._segments)

    def _is_interpolating(self) -> bool:
        for seg in self._segments:
            shown = self._displayed_bytes.get(seg.index, float(seg.downloaded_bytes))
            if abs(shown - float(seg.downloaded_bytes)) > 1.0:
                return True
        return False

    def _ensure_timer(self) -> None:
        if self.isVisible() and (self._has_active_segment() or self._is_interpolating()):
            if not self._timer.isActive():
                self._last_tick = time.monotonic()
                self._timer.start()
        elif self._timer.isActive():
            self._timer.stop()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._ensure_timer()

    def hideEvent(self, event) -> None:
        self._timer.stop()
        super().hideEvent(event)

    def closeEvent(self, event) -> None:
        self._timer.stop()
        super().closeEvent(event)

    def _on_tick(self) -> None:
        now = time.monotonic()
        dt = max(0.008, min(0.05, now - self._last_tick))
        self._last_tick = now

        alpha = 1.0 - math.exp(-dt * 12.0)
        still_moving = False
        for seg in self._segments:
            target = float(seg.downloaded_bytes)
            cur = self._displayed_bytes.get(seg.index, target)
            diff = target - cur
            if abs(diff) <= 1.0:
                self._displayed_bytes[seg.index] = target
            else:
                self._displayed_bytes[seg.index] = cur + diff * alpha
                still_moving = True

        self._pulse_phase = (self._pulse_phase + dt * 4.0) % (2.0 * math.pi)
        self.update()

        if not self._has_active_segment() and not still_moving:
            self._timer.stop()

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        rect = QRectF(self.rect()).adjusted(1.0, 1.0, -1.0, -1.0)
        frame_path = _chamfer_path(rect, 7.0)

        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor("#0B101D"))
        painter.drawPath(frame_path)

        painter.save()
        painter.setClipPath(frame_path)

        painter.setPen(QPen(QColor(45, 65, 100, 90), 1.0))
        for i in range(1, 20):
            tx = rect.left() + (rect.width() * i / 20.0)
            painter.drawLine(QPointF(tx, rect.top() + 2), QPointF(tx, rect.bottom() - 2))

        if self._is_completed:
            grad = QLinearGradient(rect.left(), 0, rect.right(), 0)
            grad.setColorAt(0.0, QColor("#064E3B"))
            grad.setColorAt(1.0, QColor("#0F766E"))
            painter.fillRect(rect, grad)
            painter.setPen(QPen(QColor(52, 211, 153, 100), 1.0))
            painter.drawLine(QPointF(rect.left() + 6, rect.top() + 1.5), QPointF(rect.right() - 2, rect.top() + 1.5))
        elif self._total_size > 0 and self._segments:
            w = rect.width()
            h = rect.height()
            pulse_alpha = int(170 + 70 * math.sin(self._pulse_phase))

            for seg in self._segments:
                if seg.end_byte < 0 or seg.total_bytes <= 0:
                    continue
                seg_left = rect.left() + (seg.start_byte / self._total_size) * w
                seg_total_w = (seg.total_bytes / self._total_size) * w
                shown_bytes = self._displayed_bytes.get(seg.index, float(seg.downloaded_bytes))
                fill_frac = max(0.0, min(1.0, shown_bytes / max(1, seg.total_bytes)))
                fill_w = seg_total_w * fill_frac

                if fill_w > 0.6:
                    fill_rect = QRectF(seg_left, rect.top(), fill_w, h)
                    grad = QLinearGradient(fill_rect.left(), 0, fill_rect.right(), 0)
                    if seg.status == "completed":
                        grad.setColorAt(0.0, QColor("#064E3B"))
                        grad.setColorAt(1.0, QColor("#059669"))
                    elif seg.status == "error":
                        grad.setColorAt(0.0, QColor("#4C0519"))
                        grad.setColorAt(1.0, QColor("#BE123C"))
                    elif seg.status == "paused":
                        grad.setColorAt(0.0, QColor("#78350F"))
                        grad.setColorAt(1.0, QColor("#D97706"))
                    else:
                        grad.setColorAt(0.0, QColor("#0C4A6E"))
                        grad.setColorAt(1.0, QColor("#0891B2"))
                    painter.fillRect(fill_rect, grad)

                    painter.setPen(QPen(QColor(255, 255, 255, 55), 1.0))
                    painter.drawLine(QPointF(fill_rect.left(), rect.top() + 1.5), QPointF(fill_rect.right(), rect.top() + 1.5))

                    if seg.status == "downloading" and fill_frac < 0.995:
                        lx = fill_rect.right()
                        painter.setPen(QPen(QColor(245, 208, 51, pulse_alpha), 2.0))
                        painter.drawLine(QPointF(lx, rect.top()), QPointF(lx, rect.bottom()))

                if seg.start_byte > 0:
                    painter.setPen(QPen(QColor("#0E131F"), 1.6))
                    painter.drawLine(QPointF(seg_left, rect.top()), QPointF(seg_left, rect.bottom()))
                    painter.setPen(QPen(QColor("#F5D033"), 1.4))
                    painter.drawLine(QPointF(seg_left, rect.top()), QPointF(seg_left, rect.top() + 4.0))
        elif self._segments:
            seg = self._segments[0]
            if seg.status == "downloading":
                grad = QLinearGradient(rect.left(), 0, rect.right(), 0)
                grad.setColorAt(0.0, QColor(12, 74, 110, 80))
                grad.setColorAt(0.5, QColor(8, 145, 178, 190))
                grad.setColorAt(1.0, QColor(245, 208, 51, 130))
                painter.fillRect(rect, grad)

        painter.restore()

        border_color = QColor("#34D399") if self._is_completed else QColor("#22D3EE")
        painter.setPen(QPen(border_color, 1.2))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawPath(frame_path)


class SpeedSparklineWidget(QWidget):
    """Cyberpunk Night-City telemetry oscilloscope showing real-time transfer rate history."""

    def __init__(
        self,
        max_points: int = 60,
        compact: bool = False,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.max_points = max_points
        self.compact = compact
        self._samples: list[float] = []
        if compact:
            self.setMinimumHeight(38)
            self.setMaximumHeight(44)
        else:
            self.setMinimumHeight(62)
            self.setMaximumHeight(82)

    def push_sample(self, speed_bps: float) -> None:
        self._samples.append(max(0.0, float(speed_bps)))
        if len(self._samples) > self.max_points:
            self._samples.pop(0)
        self.update()

    def clear(self) -> None:
        self._samples.clear()
        self.update()

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        rect = QRectF(self.rect()).adjusted(1.0, 1.0, -1.0, -1.0)
        frame = _chamfer_path(rect, 6.0 if self.compact else 8.0)

        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor("#0B101D"))
        painter.drawPath(frame)

        painter.save()
        painter.setClipPath(frame)

        painter.setPen(QPen(QColor(56, 189, 248, 22), 1.0))
        rows = 3 if self.compact else 4
        for row in range(1, rows):
            y = rect.top() + (rect.height() * row / rows)
            painter.drawLine(QPointF(rect.left(), y), QPointF(rect.right(), y))
        for col in range(1, 8):
            x = rect.left() + (rect.width() * col / 8.0)
            painter.drawLine(QPointF(x, rect.top()), QPointF(x, rect.bottom()))

        peak = max(self._samples) if self._samples else 0.0
        if len(self._samples) >= 2 and peak > 0.0:
            scale_max = max(peak, 1024.0)
            pad_x = 6.0
            pad_top = 15.0 if self.compact else 18.0
            pad_bot = 6.0 if self.compact else 9.0
            w = rect.width() - pad_x * 2
            h = max(8.0, rect.height() - pad_top - pad_bot)

            pts: list[QPointF] = []
            count = len(self._samples)
            for idx, val in enumerate(self._samples):
                x = rect.left() + pad_x + (idx / (count - 1)) * w
                y = rect.bottom() - pad_bot - (val / scale_max) * h
                pts.append(QPointF(x, y))

            curve = QPainterPath()
            curve.moveTo(pts[0])
            for i in range(1, len(pts) - 1):
                mid = QPointF((pts[i].x() + pts[i + 1].x()) * 0.5, (pts[i].y() + pts[i + 1].y()) * 0.5)
                curve.quadTo(pts[i], mid)
            curve.lineTo(pts[-1])

            fill_path = QPainterPath(curve)
            fill_path.lineTo(QPointF(pts[-1].x(), rect.bottom()))
            fill_path.lineTo(QPointF(pts[0].x(), rect.bottom()))
            fill_path.closeSubpath()

            area_grad = QLinearGradient(0, rect.top(), 0, rect.bottom())
            area_grad.setColorAt(0.0, QColor(34, 211, 238, 85))
            area_grad.setColorAt(0.8, QColor(34, 211, 238, 14))
            area_grad.setColorAt(1.0, QColor(245, 208, 51, 4))
            painter.fillPath(fill_path, area_grad)

            painter.setPen(QPen(QColor(34, 211, 238, 48), 4.0))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawPath(curve)

            painter.setPen(QPen(QColor("#22D3EE"), 1.8))
            painter.drawPath(curve)

            last = pts[-1]
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(245, 208, 51, 90))
            painter.drawEllipse(last, 4.5, 4.5)
            painter.setBrush(QColor("#F5D033"))
            painter.drawEllipse(last, 2.2, 2.2)

            hud_font = QFont("Consolas", 8)
            hud_font.setBold(True)
            painter.setFont(hud_font)
            painter.setPen(QColor("#F5D033"))
            painter.drawText(
                rect.adjusted(8, 2, -8, -2),
                Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignRight,
                f"PEAK {format_speed(peak)}",
            )
        else:
            # Calm flat baseline telemetry line at idle
            base_y = rect.bottom() - 6.0
            painter.setPen(QPen(QColor(56, 189, 248, 70), 1.4))
            painter.drawLine(QPointF(rect.left() + 6.0, base_y), QPointF(rect.right() - 6.0, base_y))
            hud_font = QFont("Consolas", 8)
            painter.setFont(hud_font)
            painter.setPen(QColor("#64748B"))
            painter.drawText(
                rect.adjusted(8, 2, -8, -2),
                Qt.AlignmentFlag.AlignCenter,
                "BANDWIDTH TELEMETRY // IDLE",
            )

        painter.restore()

        painter.setPen(QPen(QColor("#233252"), 1.15))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawPath(frame)
