import os
from collections import deque

from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtGui import QFont
from PyQt6.QtWidgets import QDialog, QHBoxLayout, QLabel, QPlainTextEdit, QPushButton, QVBoxLayout


class LogViewerDialog(QDialog):
    """백그라운드(.exe) 실행 중에도 실시간 동작 로그를 확인할 수 있는 뷰어 창."""

    MAX_LINES = 250

    def __init__(self, log_path: str, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Live-Lyric 실시간 로그")
        self.resize(780, 440)
        self._log_path = log_path
        self._last_size = -1
        self._last_mtime = -1.0

        root = QVBoxLayout(self)
        path_lbl = QLabel(f"로그 파일: {log_path}")
        path_lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        root.addWidget(path_lbl)

        self.editor = QPlainTextEdit()
        self.editor.setReadOnly(True)
        self.editor.setFont(QFont("Consolas", 9))
        self.editor.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.editor.setStyleSheet(
            "QPlainTextEdit { background-color: #11151C; color: #E2E8F0; "
            "border: 1px solid #2A3441; border-radius: 6px; padding: 6px; }"
        )
        root.addWidget(self.editor, 1)

        btn_row = QHBoxLayout()
        btn_open_dir = QPushButton("로그 폴더 열기")
        btn_open_dir.clicked.connect(self._open_log_folder)
        btn_refresh = QPushButton("새로고침")
        btn_refresh.clicked.connect(lambda: self.refresh(force=True))
        btn_close = QPushButton("닫기")
        btn_close.clicked.connect(self.close)

        btn_row.addWidget(btn_open_dir)
        btn_row.addStretch(1)
        btn_row.addWidget(btn_refresh)
        btn_row.addWidget(btn_close)
        root.addLayout(btn_row)

        self._timer = QTimer(self)
        self._timer.setInterval(1000)
        self._timer.timeout.connect(self.refresh)
        self._timer.start()

        self.refresh(force=True)

    def _open_log_folder(self):
        folder = os.path.dirname(os.path.abspath(self._log_path))
        if os.path.isdir(folder):
            try:
                os.startfile(folder)
            except Exception:
                pass

    def refresh(self, force: bool = False):
        if not os.path.exists(self._log_path):
            if force:
                self.editor.setPlainText("아직 로그 파일이 생성되지 않았습니다.")
            return
        try:
            st = os.stat(self._log_path)
            if not force and st.st_size == self._last_size and st.st_mtime == self._last_mtime:
                return
            self._last_size = st.st_size
            self._last_mtime = st.st_mtime

            with open(self._log_path, "r", encoding="utf-8", errors="replace") as f:
                tail = deque(f, maxlen=self.MAX_LINES)
            text = "".join(tail)

            sb = self.editor.verticalScrollBar()
            at_bottom = sb.value() >= (sb.maximum() - 4)
            self.editor.setPlainText(text)
            if at_bottom or force:
                sb.setValue(sb.maximum())
        except Exception as e:
            if force:
                self.editor.setPlainText(f"로그 읽기 실패: {e}")

    def closeEvent(self, event):
        self._timer.stop()
        super().closeEvent(event)
