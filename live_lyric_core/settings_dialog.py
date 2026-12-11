from typing import Callable, Optional

from PyQt6.QtCore import Qt
from PyQt6.QtGui import QColor, QFont
from PyQt6.QtWidgets import (
    QCheckBox,
    QColorDialog,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFontComboBox,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSlider,
    QSpinBox,
    QVBoxLayout,
)

from .config import DEFAULT_OVERLAY_STYLE, normalize_overlay_style
from .overlay import resolve_available_font

STYLE_PRESETS = [
    ("기본 시안", dict(DEFAULT_OVERLAY_STYLE)),
    (
        "심플 화이트",
        {
            **DEFAULT_OVERLAY_STYLE,
            "display_style": "simple",
            "current_color": "#FFFFFF",
            "sub_color": "#E6EDF3",
            "next_color": "#C8D1DC",
            "outline_width": 3.5,
            "bg_box_enabled": False,
        },
    ),
    (
        "게임 고대비",
        {
            **DEFAULT_OVERLAY_STYLE,
            "display_style": "scroll",
            "current_color": "#FFF066",
            "sub_color": "#FFFFFF",
            "next_color": "#E2E8F0",
            "outline_width": 5.5,
            "bg_box_enabled": False,
        },
    ),
    (
        "반투명 박스",
        {
            **DEFAULT_OVERLAY_STYLE,
            "display_style": "scroll",
            "current_color": "#FFFFFF",
            "sub_color": "#B8E8FF",
            "outline_width": 2.5,
            "bg_box_enabled": True,
            "bg_box_alpha": 155,
        },
    ),
]

_DARK_DIALOG_QSS = """
QDialog {
    background-color: #141923;
    color: #E6EDF3;
}
QLabel {
    color: #CBD5E1;
}
QComboBox, QSpinBox, QDoubleSpinBox {
    background-color: #1E2634;
    color: #F1F5F9;
    border: 1px solid #303D52;
    border-radius: 5px;
    padding: 4px 8px;
}
QComboBox:focus, QSpinBox:focus, QDoubleSpinBox:focus {
    border: 1px solid #00C8FF;
}
QComboBox QAbstractItemView {
    background-color: #1E2634;
    color: #F1F5F9;
    selection-background-color: #0284C7;
}
QCheckBox {
    color: #E2E8F0;
    spacing: 6px;
}
QPushButton {
    background-color: #1E293B;
    color: #E2E8F0;
    border: 1px solid #334155;
    border-radius: 5px;
    padding: 5px 10px;
}
QPushButton:hover {
    background-color: #273549;
    border: 1px solid #00C8FF;
}
QPushButton:pressed {
    background-color: #0F172A;
}
QSlider::groove:horizontal {
    height: 6px;
    background: #253042;
    border-radius: 3px;
}
QSlider::handle:horizontal {
    background: #00C8FF;
    width: 14px;
    margin: -4px 0;
    border-radius: 7px;
}
"""


class OverlaySettingsDialog(QDialog):
    """오버레이 폰트 · 크기 · 색상 · 외곽선 · 배경 · 폭 실시간 커스터마이징 창."""

    def __init__(
        self,
        current_style: dict,
        on_preview: Callable[[dict], None],
        on_save: Callable[[dict], None],
        on_cancel: Callable[[dict], None],
        parent=None,
    ):
        super().__init__(parent)
        self.setWindowTitle("Live-Lyric 오버레이 설정")
        self.setWindowFlags(self.windowFlags() | Qt.WindowType.WindowStaysOnTopHint)
        self.setMinimumWidth(440)
        self.setStyleSheet(_DARK_DIALOG_QSS)

        self._original_style = normalize_overlay_style(current_style)
        self._working_style = dict(self._original_style)
        self._on_preview = on_preview
        self._on_save = on_save
        self._on_cancel = on_cancel
        self._syncing_ui = False
        self._committed = False

        self._build_ui()
        self._load_style_to_ui(self._working_style)

    def _build_ui(self):
        root = QVBoxLayout(self)
        root.setSpacing(12)

        preset_row = QHBoxLayout()
        preset_row.setSpacing(6)
        preset_lbl = QLabel("빠른 프리셋")
        preset_lbl.setStyleSheet("color: #94A3B8; font-weight: bold;")
        preset_row.addWidget(preset_lbl)
        self._preset_buttons: dict[str, QPushButton] = {}
        for label, preset_style in STYLE_PRESETS:
            btn = QPushButton(label)
            btn.clicked.connect(lambda _checked=False, ps=preset_style: self._apply_preset(ps))
            preset_row.addWidget(btn)
            self._preset_buttons[label] = btn
        root.addLayout(preset_row)

        form = QFormLayout()
        form.setSpacing(10)

        self.display_style_combo = QComboBox()
        self.display_style_combo.addItem("심플 (현재 + 다음)", "simple")
        self.display_style_combo.addItem("스크롤 (과거 · 현재 · 미래)", "scroll")
        self.display_style_combo.currentIndexChanged.connect(self._on_ui_changed)
        form.addRow("표시 방식", self.display_style_combo)

        self.font_combo = QFontComboBox()
        self.font_combo.currentFontChanged.connect(self._on_ui_changed)
        form.addRow("글꼴", self.font_combo)

        self.cur_size_spin = QSpinBox()
        self.cur_size_spin.setRange(12, 44)
        self.cur_size_spin.setSuffix(" pt")
        self.cur_size_spin.valueChanged.connect(self._on_ui_changed)
        form.addRow("현재 가사 크기", self.cur_size_spin)

        self.nxt_size_spin = QSpinBox()
        self.nxt_size_spin.setRange(10, 32)
        self.nxt_size_spin.setSuffix(" pt")
        self.nxt_size_spin.valueChanged.connect(self._on_ui_changed)
        form.addRow("다음 가사 크기", self.nxt_size_spin)

        self.cur_color_btn = self._make_color_button("current_color")
        self.sub_color_btn = self._make_color_button("sub_color")
        self.nxt_color_btn = self._make_color_button("next_color")
        form.addRow("현재 원문 색상", self.cur_color_btn)
        form.addRow("번역/부제목 색상", self.sub_color_btn)
        form.addRow("다음 가사 색상", self.nxt_color_btn)

        nxt_alpha_row = QHBoxLayout()
        self.nxt_alpha_slider = QSlider(Qt.Orientation.Horizontal)
        self.nxt_alpha_slider.setRange(60, 255)
        self.nxt_alpha_val = QLabel()
        self.nxt_alpha_val.setFixedWidth(42)
        self.nxt_alpha_slider.valueChanged.connect(self._on_ui_changed)
        nxt_alpha_row.addWidget(self.nxt_alpha_slider)
        nxt_alpha_row.addWidget(self.nxt_alpha_val)
        form.addRow("다음 가사 투명도", nxt_alpha_row)

        self.outline_spin = QDoubleSpinBox()
        self.outline_spin.setRange(0.0, 8.0)
        self.outline_spin.setSingleStep(0.5)
        self.outline_spin.setSuffix(" px")
        self.outline_spin.valueChanged.connect(self._on_ui_changed)
        form.addRow("외곽선 두께", self.outline_spin)

        self.width_spin = QSpinBox()
        self.width_spin.setRange(600, 2200)
        self.width_spin.setSingleStep(50)
        self.width_spin.setSuffix(" px")
        self.width_spin.valueChanged.connect(self._on_ui_changed)
        form.addRow("오버레이 폭", self.width_spin)

        self.auto_shrink_chk = QCheckBox("폭을 넘는 긴 가사는 폰트 크기 자동 축소")
        self.auto_shrink_chk.stateChanged.connect(self._on_ui_changed)
        form.addRow("자동 축소", self.auto_shrink_chk)

        self.bg_box_chk = QCheckBox("가사 뒤에 반투명 배경 박스 표시")
        self.bg_box_chk.stateChanged.connect(self._on_ui_changed)
        form.addRow("배경 박스", self.bg_box_chk)

        bg_alpha_row = QHBoxLayout()
        self.bg_alpha_slider = QSlider(Qt.Orientation.Horizontal)
        self.bg_alpha_slider.setRange(30, 230)
        self.bg_alpha_val = QLabel()
        self.bg_alpha_val.setFixedWidth(42)
        self.bg_alpha_slider.valueChanged.connect(self._on_ui_changed)
        bg_alpha_row.addWidget(self.bg_alpha_slider)
        bg_alpha_row.addWidget(self.bg_alpha_val)
        form.addRow("배경 투명도", bg_alpha_row)

        root.addLayout(form)

        btn_box = QDialogButtonBox(
            QDialogButtonBox.StandardButton.RestoreDefaults
            | QDialogButtonBox.StandardButton.Ok
            | QDialogButtonBox.StandardButton.Cancel
        )
        btn_box.button(QDialogButtonBox.StandardButton.RestoreDefaults).setText("기본값 복원")
        btn_box.button(QDialogButtonBox.StandardButton.Ok).setText("저장")
        btn_box.button(QDialogButtonBox.StandardButton.Cancel).setText("취소")

        btn_box.button(QDialogButtonBox.StandardButton.RestoreDefaults).clicked.connect(self._restore_defaults)
        btn_box.accepted.connect(self._accept_and_save)
        btn_box.rejected.connect(self._reject_and_revert)
        root.addWidget(btn_box)

    def _make_color_button(self, key: str) -> QPushButton:
        btn = QPushButton()
        btn.setFixedHeight(28)
        btn.clicked.connect(lambda: self._pick_color(key))
        return btn

    @staticmethod
    def _update_color_button(btn: QPushButton, hex_color: str):
        c = QColor(hex_color)
        luminance = 0.299 * c.red() + 0.587 * c.green() + 0.114 * c.blue()
        text_color = "#111111" if luminance > 145 else "#FFFFFF"
        btn.setText(hex_color.upper())
        btn.setStyleSheet(
            f"QPushButton {{ background-color: {hex_color}; color: {text_color}; "
            f"border: 1px solid #666; border-radius: 4px; font-weight: bold; }}"
        )

    def _pick_color(self, key: str):
        initial = QColor(self._working_style[key])
        color = QColorDialog.getColor(initial, self, "색상 선택")
        if color.isValid():
            self._working_style[key] = color.name().upper()
            self._sync_color_buttons()
            self._on_ui_changed()

    def _sync_color_buttons(self):
        self._update_color_button(self.cur_color_btn, self._working_style["current_color"])
        self._update_color_button(self.sub_color_btn, self._working_style["sub_color"])
        self._update_color_button(self.nxt_color_btn, self._working_style["next_color"])

    def _load_style_to_ui(self, style: dict):
        s = normalize_overlay_style(style)
        self._working_style = dict(s)
        self._syncing_ui = True
        try:
            idx = self.display_style_combo.findData(s.get("display_style", "simple"))
            self.display_style_combo.setCurrentIndex(max(0, idx))
            self.font_combo.setCurrentFont(QFont(resolve_available_font(s["font_family"])))
            self.cur_size_spin.setValue(s["current_font_size"])
            self.nxt_size_spin.setValue(s["next_font_size"])
            self._sync_color_buttons()
            self.nxt_alpha_slider.setValue(s["next_alpha"])
            self.nxt_alpha_val.setText(f"{int(s['next_alpha'] * 100 / 255)}%")
            self.outline_spin.setValue(s["outline_width"])
            self.width_spin.setValue(s["overlay_width"])
            self.auto_shrink_chk.setChecked(s["auto_shrink"])
            self.bg_box_chk.setChecked(s["bg_box_enabled"])
            self.bg_alpha_slider.setValue(s["bg_box_alpha"])
            self.bg_alpha_slider.setEnabled(s["bg_box_enabled"])
            self.bg_alpha_val.setText(f"{int(s['bg_box_alpha'] * 100 / 255)}%")
        finally:
            self._syncing_ui = False

    def _collect_style(self) -> dict:
        return normalize_overlay_style({
            "display_style": self.display_style_combo.currentData() or "simple",
            "font_family": self.font_combo.currentFont().family(),
            "current_font_size": self.cur_size_spin.value(),
            "next_font_size": self.nxt_size_spin.value(),
            "current_color": self._working_style["current_color"],
            "sub_color": self._working_style["sub_color"],
            "next_color": self._working_style["next_color"],
            "next_alpha": self.nxt_alpha_slider.value(),
            "outline_width": self.outline_spin.value(),
            "overlay_width": self.width_spin.value(),
            "auto_shrink": self.auto_shrink_chk.isChecked(),
            "bg_box_enabled": self.bg_box_chk.isChecked(),
            "bg_box_alpha": self.bg_alpha_slider.value(),
        })

    def _on_ui_changed(self, *args):
        if self._syncing_ui:
            return
        self._working_style = self._collect_style()
        self.nxt_alpha_val.setText(f"{int(self._working_style['next_alpha'] * 100 / 255)}%")
        self.bg_alpha_val.setText(f"{int(self._working_style['bg_box_alpha'] * 100 / 255)}%")
        self.bg_alpha_slider.setEnabled(self._working_style["bg_box_enabled"])
        self._on_preview(dict(self._working_style))

    def _apply_preset(self, preset_style: dict):
        self._load_style_to_ui(preset_style)
        self._on_preview(dict(self._working_style))

    def _restore_defaults(self):
        self._load_style_to_ui(DEFAULT_OVERLAY_STYLE)
        self._on_preview(dict(self._working_style))

    def _accept_and_save(self):
        self._committed = True
        self._working_style = self._collect_style()
        self._on_save(dict(self._working_style))
        self.accept()

    def _reject_and_revert(self):
        self._committed = True
        self._on_cancel(dict(self._original_style))
        self.reject()

    def closeEvent(self, event):
        if not self._committed:
            self._on_cancel(dict(self._original_style))
        super().closeEvent(event)
