import ctypes
import math
import time
from typing import Iterable, List, Optional, Tuple

from PyQt6.QtCore import QPoint, QRect, QRectF, QSize, Qt, QTimer
from PyQt6.QtGui import QColor, QFont, QFontDatabase, QFontMetrics, QPainter, QPainterPath, QPen
from PyQt6.QtWidgets import QApplication, QVBoxLayout, QWidget

from .config import DEFAULT_OVERLAY_STYLE, normalize_overlay_style

DEFAULT_FONT_FALLBACKS = ("Noto Sans KR", "Malgun Gothic", "맑은 고딕", "Segoe UI", "Gulim")


def resolve_available_font(
    preferred: str,
    fallbacks: Tuple[str, ...] = DEFAULT_FONT_FALLBACKS,
    available_families: Optional[Iterable[str]] = None,
) -> str:
    """요청한 글꼴이 시스템에 설치되어 있지 않으면 기본 한글/시스템 글꼴로 폴백한다."""
    if available_families is None:
        if QApplication.instance() is None:
            return preferred
        try:
            available_families = QFontDatabase.families()
        except Exception:
            return preferred

    lower_map = {str(fam).strip().lower(): str(fam).strip() for fam in available_families if str(fam).strip()}
    if not lower_map:
        return preferred

    pref_key = (preferred or "").strip().lower()
    if pref_key and pref_key in lower_map:
        return lower_map[pref_key]

    for fb in fallbacks:
        fb_key = fb.strip().lower()
        if fb_key in lower_map:
            return lower_map[fb_key]

    return preferred or "Malgun Gothic"


def compute_fitted_font_size(
    text: str,
    available_width: int,
    font_family: str,
    base_size: int,
    bold: bool,
    min_size: int = 9,
) -> int:
    """텍스트가 지정된 폭을 초과할 경우 한 줄에 맞도록 폰트 크기를 자동 축소한다."""
    if not text or available_width <= 40 or base_size <= min_size:
        return base_size

    font = QFont(font_family, base_size)
    font.setBold(bold)
    width = QFontMetrics(font).horizontalAdvance(text)
    if width <= available_width:
        return base_size

    # 비율 기반으로 초기 추정치를 잡아 반복 횟수를 최소화
    est = max(min_size, min(base_size - 1, int(base_size * (available_width / max(1, width))) + 1))
    for size in range(est, min_size - 1, -1):
        font.setPointSize(size)
        if QFontMetrics(font).horizontalAdvance(text) <= available_width:
            return size
    return min_size


class OutlinedLabel(QWidget):
    """밝은 게임 화면에서도 선명하게 보이는 외곽선 텍스트 위젯 (자동 축소 지원)."""

    def __init__(
        self,
        font_size: int,
        bold: bool,
        fill_color: QColor,
        outline_width: float = 3.5,
        font_family: str = "Noto Sans KR",
        auto_shrink: bool = True,
    ):
        super().__init__()
        self._text = ""
        self._font_family = font_family
        self._base_font_size = font_size
        self._bold = bold
        self._fill_color = fill_color
        self._outline_color = QColor(0, 0, 0, 220)
        self._outline_width = outline_width
        self._auto_shrink = auto_shrink
        self._font = QFont(font_family, font_size)
        self._font.setBold(bold)
        self._base_ascent = 0
        self._baseline_y = 0.0
        self._recalculate_metrics()

    def _recalculate_metrics(self):
        self._font = QFont(self._font_family, self._base_font_size)
        self._font.setBold(self._bold)
        metrics = QFontMetrics(self._font)
        sample = metrics.tightBoundingRect("가나다라마바사夢gjypq한글")
        pad = int(round(self._outline_width / 2.0)) + 2
        self._base_ascent = metrics.ascent()
        top_need = max(self._base_ascent - 6, -sample.top()) + pad
        bottom_need = max(sample.bottom(), 3) + pad
        self._baseline_y = float(top_need)
        self.setFixedHeight(top_need + bottom_need)

    def apply_style(
        self,
        font_family: str,
        font_size: int,
        bold: bool,
        fill_color: QColor,
        outline_width: float,
        auto_shrink: bool = True,
    ):
        self._font_family = font_family
        self._base_font_size = font_size
        self._bold = bold
        self._fill_color = fill_color
        self._outline_width = outline_width
        self._auto_shrink = auto_shrink
        self._recalculate_metrics()
        self.update()

    def sizeHint(self) -> QSize:
        return QSize(900, self.height())

    def setText(self, text: str):
        if self._text != text:
            self._text = text
            self.update()

    def text(self) -> str:
        return self._text

    def paintEvent(self, event):
        if not self._text:
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing)

        available_w = max(80, self.width() - 24)
        draw_size = self._base_font_size
        if self._auto_shrink:
            draw_size = compute_fitted_font_size(
                self._text,
                available_w,
                self._font_family,
                self._base_font_size,
                self._bold,
            )

        draw_font = QFont(self._font_family, draw_size)
        draw_font.setBold(self._bold)
        painter.setFont(draw_font)
        metrics = painter.fontMetrics()

        text_width = metrics.horizontalAdvance(self._text)
        if text_width <= available_w:
            x = (self.width() - text_width) / 2.0
        else:
            x = 12.0

        # 축소 시에도 원래 기준선 중심에서 자연스럽게 세로 정렬되도록 보정
        y = self._baseline_y - max(0, self._base_ascent - metrics.ascent()) * 0.45

        path = QPainterPath()
        path.addText(x, y, draw_font, self._text)

        scale = draw_size / max(1, self._base_font_size)
        eff_outline = self._outline_width * scale if self._outline_width > 0 else 0.0
        if eff_outline > 0:
            pen = QPen(
                self._outline_color,
                eff_outline,
                Qt.PenStyle.SolidLine,
                Qt.PenCapStyle.RoundCap,
                Qt.PenJoinStyle.RoundJoin,
            )
            painter.strokePath(path, pen)
        painter.fillPath(path, self._fill_color)


class StatusBadge(QWidget):
    """가사를 가리지 않고 상단에 잠깐/지속 표시되는 미니 상태 배지."""

    def __init__(self):
        super().__init__()
        self._text = ""
        self._font = QFont(resolve_available_font("Noto Sans KR"), 10)
        self._font.setBold(True)
        self.setFixedHeight(28)

    def sizeHint(self) -> QSize:
        return QSize(900, 28)

    def setText(self, text: str):
        if self._text != text:
            self._text = text
            self.update()

    def text(self) -> str:
        return self._text

    def paintEvent(self, event):
        if not self._text:
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing)
        painter.setFont(self._font)
        metrics = painter.fontMetrics()

        pad_x = 14
        pill_w = min(self.width() - 20, metrics.horizontalAdvance(self._text) + pad_x * 2)
        pill_h = 24
        pill_x = (self.width() - pill_w) / 2.0
        pill_y = (self.height() - pill_h) / 2.0
        pill_rect = QRectF(pill_x, pill_y, pill_w, pill_h)

        painter.setBrush(QColor(15, 20, 28, 205))
        painter.setPen(QPen(QColor(0, 200, 255, 210), 1.3))
        painter.drawRoundedRect(pill_rect, pill_h / 2.0, pill_h / 2.0)

        painter.setPen(QColor(240, 248, 255, 255))
        painter.drawText(pill_rect, Qt.AlignmentFlag.AlignCenter, self._text)


class ScrollingLyricCanvas(QWidget):
    """과거 · 현재 · 미래 가사를 부드럽게 스크롤하며 페이드 인/아웃으로 그리는 60fps 캔버스."""

    def __init__(self):
        super().__init__()
        self._font_family = resolve_available_font("Noto Sans KR")
        self._cur_size = 21
        self._nxt_size = 14
        self._cur_color = QColor(255, 255, 255, 255)
        self._sub_color = QColor(184, 232, 255, 255)
        self._nxt_color = QColor(220, 220, 220, 175)
        self._nxt_alpha = 175
        self._outline_width = 4.0
        self._auto_shrink = True
        self._four_line = False

        self._items: List[Tuple[int, str, str]] = []
        self._target_pos: Optional[float] = None
        self._visual_pos: float = 0.0
        self._anim_start_pos: float = 0.0
        self._anim_target_pos: float = 0.0
        self._anim_start_mono: float = 0.0
        self._anim_duration: float = 0.42
        self._path_cache: dict[Tuple[str, int, int], Tuple[QPainterPath, float, float]] = {}

        self._anim_timer = QTimer(self)
        self._anim_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._anim_timer.setInterval(16)
        self._anim_timer.timeout.connect(self._on_anim_tick)

    def apply_style(self, settings: dict):
        s = normalize_overlay_style(settings)
        self._font_family = resolve_available_font(s["font_family"])
        self._cur_size = s["current_font_size"]
        self._nxt_size = s["next_font_size"]
        self._cur_color = QColor(s["current_color"])
        self._sub_color = QColor(s["sub_color"])
        self._nxt_color = QColor(s["next_color"])
        self._nxt_alpha = s["next_alpha"]
        self._outline_width = s["outline_width"]
        self._auto_shrink = s["auto_shrink"]
        self._path_cache.clear()
        self.update()

    def resizeEvent(self, event):
        self._path_cache.clear()
        super().resizeEvent(event)

    def preferred_heights(self) -> Tuple[int, int]:
        two_slot = max(36, int(round(self._cur_size * 2.30)))
        sub_sz = max(11, int(round(self._cur_size * 0.80)))
        four_slot = max(64, int(round((self._cur_size + sub_sz) * 2.15)))
        return max(180, int(round(two_slot * 3.95))), max(268, int(round(four_slot * 3.85)))

    def has_content(self) -> bool:
        return bool(self._items)

    def set_scroll_state(self, state: Optional[dict], four_line: bool) -> bool:
        prev_has = bool(self._items)
        self._four_line = four_line
        if not state or not state.get("items"):
            changed = prev_has
            self._items = []
            self._target_pos = None
            self._anim_timer.stop()
            if changed:
                self.update()
            return changed

        new_items = list(state["items"])
        new_target = float(state["focus_pos"])
        next_gap = float(state.get("next_gap", 4.0))
        items_changed = new_items != self._items
        self._items = new_items

        if self._target_pos is None or abs(new_target - self._visual_pos) > 2.5:
            # 최초 진입 또는 Seek로 여러 줄을 점프한 경우 즉시 스냅
            self._target_pos = new_target
            self._visual_pos = new_target
            self._anim_start_pos = new_target
            self._anim_target_pos = new_target
            self._anim_timer.stop()
            self.update()
            return True

        if abs(new_target - self._anim_target_pos) > 1e-3:
            self._target_pos = new_target
            self._anim_start_pos = self._visual_pos
            self._anim_target_pos = new_target
            self._anim_start_mono = time.monotonic()
            self._anim_duration = max(0.16, min(0.45, next_gap * 0.62))
            if not self._anim_timer.isActive():
                self._anim_timer.start()
            self.update()
            return True

        if items_changed:
            self.update()
        return items_changed

    @staticmethod
    def _cubic_bezier_ease(t: float, x1: float = 0.22, y1: float = 1.0, x2: float = 0.36, y2: float = 1.0) -> float:
        """부드럽게 출발해 우아하게 감속 안착하는 cubic-bezier(0.22, 1, 0.36, 1) 보간."""
        if t <= 0.0:
            return 0.0
        if t >= 1.0:
            return 1.0
        lo, hi = 0.0, 1.0
        u = t
        for _ in range(10):
            u = 0.5 * (lo + hi)
            inv = 1.0 - u
            x = 3.0 * inv * inv * u * x1 + 3.0 * inv * u * u * x2 + u * u * u
            if x < t:
                lo = u
            else:
                hi = u
        inv = 1.0 - u
        return 3.0 * inv * inv * u * y1 + 3.0 * inv * u * u * y2 + u * u * u

    @staticmethod
    def _smoothstep(x: float) -> float:
        x = max(0.0, min(1.0, x))
        return x * x * (3.0 - 2.0 * x)

    def _on_anim_tick(self):
        elapsed = time.monotonic() - self._anim_start_mono
        t = min(1.0, max(0.0, elapsed / max(0.01, self._anim_duration)))
        eased = self._cubic_bezier_ease(t)
        self._visual_pos = self._anim_start_pos + (self._anim_target_pos - self._anim_start_pos) * eased
        if t >= 1.0:
            self._visual_pos = self._anim_target_pos
            self._anim_timer.stop()
        self.update()

    @staticmethod
    def _lerp_color(c1: QColor, c2: QColor, t: float, alpha: int) -> QColor:
        r = int(round(c1.red() + (c2.red() - c1.red()) * t))
        g = int(round(c1.green() + (c2.green() - c1.green()) * t))
        b = int(round(c1.blue() + (c2.blue() - c1.blue()) * t))
        return QColor(r, g, b, max(0, min(255, alpha)))

    def _get_cached_path(self, text: str, max_pt: int) -> Tuple[QPainterPath, float, float]:
        avail_w = max(80, self.width() - 32)
        key = (text, max_pt, avail_w)
        cached = self._path_cache.get(key)
        if cached is not None:
            return cached

        draw_pt = (
            compute_fitted_font_size(text, avail_w, self._font_family, max_pt, True)
            if self._auto_shrink
            else max_pt
        )
        font = QFont(self._font_family, draw_pt)
        font.setBold(True)
        metrics = QFontMetrics(font)
        text_w = metrics.horizontalAdvance(text)
        origin_x = -text_w / 2.0
        baseline_y = (metrics.ascent() - metrics.descent()) * 0.5

        path = QPainterPath()
        path.addText(origin_x, baseline_y, font, text)

        if len(self._path_cache) >= 64:
            self._path_cache.clear()
        entry = (path, draw_pt / max(1, max_pt), text_w)
        self._path_cache[key] = entry
        return entry

    def _draw_scaled_text(
        self,
        painter: QPainter,
        text: str,
        center_y: float,
        max_pt: int,
        scale: float,
        color: QColor,
        outline_width: float,
        outline_alpha: int,
    ):
        if not text.strip():
            return
        path, fit_ratio, _ = self._get_cached_path(text, max_pt)
        painter.save()
        painter.translate(self.width() * 0.5, center_y)
        painter.scale(scale, scale)

        eff_outline = outline_width * fit_ratio if outline_width > 0 else 0.0
        if eff_outline > 0 and outline_alpha > 0:
            pen = QPen(
                QColor(0, 0, 0, outline_alpha),
                eff_outline,
                Qt.PenStyle.SolidLine,
                Qt.PenCapStyle.RoundCap,
                Qt.PenJoinStyle.RoundJoin,
            )
            painter.strokePath(path, pen)
        painter.fillPath(path, color)
        painter.restore()

    def paintEvent(self, event):
        if not self._items:
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing)

        h = max(120, self.height())
        center_y = h * 0.5
        slot_h = h / (3.85 if self._four_line else 4.05)
        edge_alpha_base = max(0.30, min(0.65, (self._nxt_alpha / 255.0) * 0.72))
        min_scale = max(0.55, min(0.95, self._nxt_size / max(1, self._cur_size)))
        sub_max_pt = max(11, int(round(self._cur_size * 0.80)))

        for line_idx, main_txt, sub_txt in self._items:
            d = line_idx - self._visual_pos
            dist = abs(d)
            if dist >= 2.02:
                continue

            focus = self._smoothstep(1.0 - min(dist, 1.0))
            if dist <= 1.0:
                alpha_ratio = edge_alpha_base + (1.0 - edge_alpha_base) * focus
            else:
                alpha_ratio = edge_alpha_base * self._smoothstep(1.0 - (dist - 1.0) / 1.02)
            # 지나간 과거 줄은 미래 줄보다 살짝 더 부드럽게 감쇠
            if d < 0:
                alpha_ratio *= 0.86

            alpha = int(round(255 * alpha_ratio))
            if alpha <= 3:
                continue

            # 중앙 강조 줄 주위의 위아래 줄이 겹치지 않도록 부드러운 호흡 여백 부여
            clamped_d = max(-1.0, min(1.0, d))
            visual_d = d + 0.14 * math.sin(clamped_d * math.pi * 0.5)
            slot_y = center_y + visual_d * slot_h

            scale = min_scale + (1.0 - min_scale) * focus
            outline_alpha = int(round(220 * alpha_ratio))
            main_color = self._lerp_color(self._nxt_color, self._cur_color, focus, alpha)

            if self._four_line and sub_txt.strip():
                sub_alpha = int(round(alpha * 0.94))
                sub_color = QColor(self._sub_color.red(), self._sub_color.green(), self._sub_color.blue(), sub_alpha)
                offset = max(11.0, self._cur_size * scale * 0.82)
                self._draw_scaled_text(
                    painter, main_txt, slot_y - offset * 0.86, self._cur_size, scale, main_color, self._outline_width, outline_alpha
                )
                self._draw_scaled_text(
                    painter, sub_txt, slot_y + offset * 0.96, sub_max_pt, scale, sub_color, self._outline_width * 0.85, outline_alpha
                )
            else:
                self._draw_scaled_text(
                    painter, main_txt, slot_y, self._cur_size, scale, main_color, self._outline_width, outline_alpha
                )


class OverlayWindow(QWidget):
    """PyQt6 투명 · 클릭 투과 2줄/4줄/스크롤 자막 오버레이 창."""

    GWL_EXSTYLE = -20
    WS_EX_LAYERED = 0x00080000
    WS_EX_TRANSPARENT = 0x00000020
    SWP_FLAGS = 0x0001 | 0x0002 | 0x0004 | 0x0020

    def __init__(
        self,
        initial_pos: Optional[Tuple[int, int]] = None,
        style_settings: Optional[dict] = None,
        on_position_changed=None,
        on_lock_changed=None,
    ):
        super().__init__()
        self.is_locked = True
        self.is_overlay_hidden = False
        self._four_line_mode = False
        self._drag_pos: Optional[QPoint] = None
        self._on_position_changed = on_position_changed
        self._on_lock_changed = on_lock_changed

        self._style = normalize_overlay_style(style_settings or DEFAULT_OVERLAY_STYLE)
        self._display_style = self._style["display_style"]
        self._bg_box_enabled = self._style["bg_box_enabled"]
        self._bg_box_alpha = self._style["bg_box_alpha"]
        self._overlay_width = self._style["overlay_width"]

        self._persistent_badge = ""
        self._toast_active = False

        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 4, 12, 8)
        layout.setSpacing(0)

        self.status_badge = StatusBadge()
        self.current_label = OutlinedLabel(21, True, QColor(255, 255, 255, 255), outline_width=4.0)
        self.current_sub_label = OutlinedLabel(17, True, QColor(184, 232, 255, 255), outline_width=3.5)
        self.next_label = OutlinedLabel(14, False, QColor(220, 220, 220, 175), outline_width=3.0)
        self.next_sub_label = OutlinedLabel(13, False, QColor(184, 232, 255, 165), outline_width=2.8)

        self.current_sub_label.hide()
        self.next_sub_label.hide()

        self._simple_container = QWidget()
        simple_layout = QVBoxLayout(self._simple_container)
        simple_layout.setContentsMargins(0, 0, 0, 0)
        simple_layout.setSpacing(0)

        cur_group = QVBoxLayout()
        cur_group.setContentsMargins(0, 0, 0, 0)
        cur_group.setSpacing(2)
        cur_group.addWidget(self.current_label)
        cur_group.addWidget(self.current_sub_label)

        nxt_group = QVBoxLayout()
        nxt_group.setContentsMargins(0, 0, 0, 0)
        nxt_group.setSpacing(2)
        nxt_group.addWidget(self.next_label)
        nxt_group.addWidget(self.next_sub_label)

        simple_layout.addStretch(1)
        simple_layout.addLayout(cur_group)
        simple_layout.addSpacing(18)
        simple_layout.addLayout(nxt_group)
        simple_layout.addStretch(1)

        self.scroll_canvas = ScrollingLyricCanvas()

        layout.addWidget(self.status_badge)
        layout.addWidget(self._simple_container, 1)
        layout.addWidget(self.scroll_canvas, 1)

        self._toast_timer = QTimer(self)
        self._toast_timer.setSingleShot(True)
        self._toast_timer.timeout.connect(self._on_toast_timeout)

        self.apply_style_settings(self._style)

        if initial_pos is not None and self._is_pos_visible(initial_pos[0], initial_pos[1]):
            self._anchor_y = initial_pos[1]
            self.move(initial_pos[0], initial_pos[1])
            self._sync_geometry_to_anchor()
        else:
            self.reset_position()

        self.show()
        self._apply_click_through(True)

    def _screen_top_at(self, x: int, y: int) -> int:
        pt = QPoint(x + max(1, self._overlay_width // 2), y + 20)
        for scr in QApplication.screens():
            geo = scr.availableGeometry()
            if geo.contains(pt):
                return geo.top()
        primary = QApplication.primaryScreen()
        return primary.availableGeometry().top() if primary is not None else 0

    def _compute_heights(self) -> Tuple[int, int]:
        if self._display_style == "scroll":
            s_two, s_four = self.scroll_canvas.preferred_heights()
            pad = self.status_badge.height() + 14
            return s_two + pad, s_four + pad

        two_line = (
            self.status_badge.height()
            + self.current_label.height()
            + self.next_label.height()
            + 52
        )
        four_line = (
            two_line
            + self.current_sub_label.height()
            + self.next_sub_label.height()
            + 8
        )
        return max(110, two_line), max(160, four_line)

    def _height_delta(self) -> int:
        two_h, four_h = self._compute_heights()
        return four_h - two_h

    def _base_y(self) -> int:
        return getattr(self, "_anchor_y", self.y())

    def _sync_geometry_to_anchor(self):
        if not hasattr(self, "_anchor_y"):
            self._anchor_y = self.y()
        two_h, four_h = self._compute_heights()
        delta = four_h - two_h
        if self._four_line_mode:
            screen_top = self._screen_top_at(self.x(), self._anchor_y)
            # 화면 상단 여유 공간이 충분할 때만 위로 펼치고, 상단 배치 시에는 아래로 펼쳐 드리프트 방지
            if (self._anchor_y - screen_top) >= delta:
                target_y = self._anchor_y - delta
            else:
                target_y = self._anchor_y
            self.resize(self._overlay_width, four_h)
            self.move(self.x(), target_y)
        else:
            self.resize(self._overlay_width, two_h)
            self.move(self.x(), self._anchor_y)

    def apply_style_settings(self, settings: dict):
        s = normalize_overlay_style(settings)
        self._style = s
        self._display_style = s["display_style"]
        self._bg_box_enabled = s["bg_box_enabled"]
        self._bg_box_alpha = s["bg_box_alpha"]
        self._overlay_width = s["overlay_width"]

        if self._display_style == "scroll":
            self._simple_container.hide()
            self.scroll_canvas.show()
        else:
            self.scroll_canvas.hide()
            self._simple_container.show()

        cur_color = QColor(s["current_color"])
        sub_color = QColor(s["sub_color"])
        nxt_color = QColor(s["next_color"])
        nxt_color.setAlpha(s["next_alpha"])
        nxt_sub_color = QColor(s["sub_color"])
        nxt_sub_color.setAlpha(max(50, s["next_alpha"] - 10))

        cur_size = s["current_font_size"]
        sub_size = max(11, int(round(cur_size * 0.82)))
        nxt_size = s["next_font_size"]
        nxt_sub_size = max(10, int(round(nxt_size * 0.90)))

        outline = s["outline_width"]
        sub_outline = round(outline * 0.88, 2)
        nxt_outline = round(outline * 0.75, 2)
        auto_shrink = s["auto_shrink"]
        family = resolve_available_font(s["font_family"])

        self.current_label.apply_style(family, cur_size, True, cur_color, outline, auto_shrink)
        self.current_sub_label.apply_style(family, sub_size, True, sub_color, sub_outline, auto_shrink)
        self.next_label.apply_style(family, nxt_size, False, nxt_color, nxt_outline, auto_shrink)
        self.next_sub_label.apply_style(family, nxt_sub_size, False, nxt_sub_color, nxt_outline, auto_shrink)
        self.scroll_canvas.apply_style(s)

        self._sync_geometry_to_anchor()
        self.update()

    def set_four_line_mode(self, enabled: bool):
        if self._four_line_mode == enabled:
            return
        self._four_line_mode = enabled
        if enabled:
            self.current_sub_label.show()
            self.next_sub_label.show()
        else:
            self.current_sub_label.hide()
            self.next_sub_label.hide()
        self._sync_geometry_to_anchor()

    def _is_pos_visible(self, x: int, y: int) -> bool:
        target_rect = QRect(x, y, self.width(), self.height())
        for scr in QApplication.screens():
            if scr.availableGeometry().intersects(target_rect):
                return True
        return False

    def reset_position(self):
        screen = QApplication.primaryScreen().availableGeometry()
        two_h, _ = self._compute_heights()
        x = screen.x() + (screen.width() - self._overlay_width) // 2
        base_y = screen.y() + screen.height() - (two_h + 50)
        self._anchor_y = base_y
        self.move(x, base_y)
        self._sync_geometry_to_anchor()

    def _apply_click_through(self, enable: bool):
        hwnd = int(self.winId())
        user32 = ctypes.windll.user32
        ex_style = user32.GetWindowLongW(hwnd, self.GWL_EXSTYLE)
        if enable:
            ex_style |= self.WS_EX_LAYERED | self.WS_EX_TRANSPARENT
        else:
            ex_style = (ex_style | self.WS_EX_LAYERED) & ~self.WS_EX_TRANSPARENT
        user32.SetWindowLongW(hwnd, self.GWL_EXSTYLE, ex_style)
        user32.SetWindowPos(hwnd, 0, 0, 0, 0, 0, self.SWP_FLAGS)

    def toggle_lock(self):
        self.is_locked = not self.is_locked
        self._apply_click_through(self.is_locked)
        if not self.is_locked and self.is_overlay_hidden:
            self.is_overlay_hidden = False
            self.show()
        if self.is_locked and self._on_position_changed:
            self._on_position_changed(self.x(), self._base_y())
        if self._on_lock_changed:
            self._on_lock_changed(self.is_locked)
        msg = "위치 잠금 (클릭 투과 ON)" if self.is_locked else "이동 모드 ON (드래그해서 위치 조정)"
        self.show_toast(msg)
        self.update()

    def toggle_visibility(self):
        self.is_overlay_hidden = not self.is_overlay_hidden
        if self.is_overlay_hidden:
            self.hide()
        else:
            self.show()

    def show_toast(self, text: str, duration_ms: int = 1300):
        self._toast_active = True
        self.status_badge.setText(text)
        self._toast_timer.start(duration_ms)
        self.update()

    def _on_toast_timeout(self):
        self._toast_active = False
        self.status_badge.setText(self._persistent_badge)
        self.update()

    def set_persistent_badge(self, text: str):
        self._persistent_badge = text
        if not self._toast_active:
            self.status_badge.setText(text)
            self.update()

    def clear_persistent_badge(self, expected_text: Optional[str] = None):
        if expected_text is not None and self._persistent_badge != expected_text:
            return
        self._persistent_badge = ""
        if not self._toast_active:
            self.status_badge.setText("")
            self.update()

    def set_lyrics_text(self, current: str, nxt: str, current_sub: str = "", nxt_sub: str = "", four_line: Optional[bool] = None):
        if four_line is not None:
            self.set_four_line_mode(four_line)
        changed = (
            self.current_label.text() != current
            or self.current_sub_label.text() != current_sub
            or self.next_label.text() != nxt
            or self.next_sub_label.text() != nxt_sub
        )
        self.current_label.setText(current)
        self.current_sub_label.setText(current_sub)
        self.next_label.setText(nxt)
        self.next_sub_label.setText(nxt_sub)
        if changed and self._bg_box_enabled:
            self.update()

    def set_scroll_lyrics(self, state: Optional[dict], four_line: Optional[bool] = None):
        if four_line is not None:
            self.set_four_line_mode(four_line)
        changed = self.scroll_canvas.set_scroll_state(state, self._four_line_mode)
        if changed and self._bg_box_enabled:
            self.update()

    def _has_visible_content(self) -> bool:
        if self._display_style == "scroll":
            return self.scroll_canvas.has_content() or bool(self.status_badge.text())
        return bool(
            self.current_label.text()
            or self.next_label.text()
            or self.status_badge.text()
        )

    def paintEvent(self, event):
        if not self.is_locked:
            painter = QPainter(self)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setBrush(QColor(20, 20, 20, 130))
            painter.setPen(QPen(QColor(0, 200, 255, 220), 2, Qt.PenStyle.DashLine))
            painter.drawRoundedRect(self.rect().adjusted(2, 2, -2, -2), 12, 12)
        elif self._bg_box_enabled and self._has_visible_content():
            painter = QPainter(self)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setBrush(QColor(12, 16, 24, self._bg_box_alpha))
            painter.setPen(QPen(QColor(255, 255, 255, 28), 1))
            painter.drawRoundedRect(self.rect().adjusted(4, 2, -4, -2), 14, 14)

    def mousePressEvent(self, event):
        if not self.is_locked and event.button() == Qt.MouseButton.LeftButton:
            self._drag_pos = event.globalPosition().toPoint() - self.frameGeometry().topLeft()

    def mouseMoveEvent(self, event):
        if not self.is_locked and self._drag_pos is not None:
            self.move(event.globalPosition().toPoint() - self._drag_pos)

    def mouseReleaseEvent(self, event):
        was_dragging = self._drag_pos is not None
        self._drag_pos = None
        if was_dragging:
            if self._four_line_mode:
                delta = self._height_delta()
                screen_top = self._screen_top_at(self.x(), self.y())
                # 상단(여유 < delta)에 놓으면 그 위치를 기준점으로 삼고, 하단이면 2줄 바닥 기준점 계산
                self._anchor_y = self.y() if (self.y() - screen_top) < delta else (self.y() + delta)
            else:
                self._anchor_y = self.y()
            if self._on_position_changed:
                self._on_position_changed(self.x(), self._base_y())
