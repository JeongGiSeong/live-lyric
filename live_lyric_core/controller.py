import asyncio
import bisect
import ctypes
import logging
import sys
import time
import webbrowser
from typing import List, Optional, Tuple

import qasync
from PyQt6.QtCore import QRect, Qt
from PyQt6.QtGui import QAction, QActionGroup, QColor, QFont, QIcon, QPainter, QPen, QPixmap
from PyQt6.QtWidgets import QApplication, QInputDialog, QLineEdit, QMenu, QSystemTrayIcon

from .audio import AudioRecognizer
from .bridge import YouTubeBridgeServer
from .cache import DiskCache
from .config import ConfigManager, get_log_file_path, setup_logging
from .hotkeys import GlobalHotkeyFilter
from .http_client import HttpClientManager
from .log_dialog import LogViewerDialog
from .lyrics import LyricsResolver, PlaylistResolver
from .media import SMTCWatcher
from .models import AudioMatch, ChapterTrack, TrackInfo
from .overlay import OverlayWindow
from .settings_dialog import OverlaySettingsDialog
from .sync import SyncEngine
from .translator import LyricTranslator


class SingleInstanceLock:
    """Windows Named Mutex를 이용해 앱 중복 실행을 방지한다."""

    ERROR_ALREADY_EXISTS = 183

    def __init__(self, mutex_name: str = "Local\\LiveLyricSingleInstanceMutex"):
        self._mutex_name = mutex_name
        self._handle: Optional[int] = None

    def acquire(self) -> bool:
        kernel32 = ctypes.windll.kernel32
        kernel32.SetLastError(0)
        handle = kernel32.CreateMutexW(None, False, self._mutex_name)
        if not handle:
            return True  # 뮤텍스 생성 자체 실패 시에는 실행 차단하지 않음
        last_err = kernel32.GetLastError()
        self._handle = handle
        if last_err == self.ERROR_ALREADY_EXISTS:
            self.release()
            return False
        return True

    def release(self):
        if self._handle:
            try:
                ctypes.windll.kernel32.CloseHandle(self._handle)
            except Exception:
                pass
            self._handle = None


class LiveLyricApp:
    MANUAL_URL = "https://github.com/JeongGiSeong/live-lyric#readme"
    LONG_VIDEO_THRESHOLD = 480.0
    FALLBACK_PLAYLIST_MIN_DURATION = 240.0
    AUDIO_RETRY_COOLDOWN = 25.0
    AUDIO_FAIL_RETRY_DELAY = 10.0
    MAX_AUDIO_RETRIES = 5
    CHAPTER_PREFETCH_LEAD_SEC = 15.0

    FOREIGN_MODE_OPTIONS = [
        ("auto", "자동 (일본어 발음 + 번역)"),
        ("orig_trans", "원문 + 한국어 번역"),
        ("off", "원문만 (번역 끄기)"),
    ]

    GEMINI_PRESET_MODELS = [
        ("gemini-3.1-flash-lite", "gemini-3.1-flash-lite (추천 · 초고속)"),
        ("gemini-3.5-flash-lite", "gemini-3.5-flash-lite (경량 · 고속)"),
        ("gemini-3.1-flash-lite-preview", "gemini-3.1-flash-lite-preview (프리뷰)"),
        ("gemini-3-flash-preview", "gemini-3-flash-preview (고성능)"),
        ("gemini-3.8-flash", "gemini-3.8-flash"),
        ("gemini-4-hydrogen", "gemini-4-hydrogen (범용 고성능)"),
        ("gemini-4-neon", "gemini-4-neon (프론티어)"),
        ("gemini-4-carbon", "gemini-4-carbon (최고 추론)"),
    ]

    def __init__(self, app: QApplication):
        self.app = app
        self._logger = logging.getLogger("live_lyric.app")
        self.config = ConfigManager()
        self.disk_cache = DiskCache()
        self.http_client = HttpClientManager()

        self.watcher = SMTCWatcher()
        self.bridge = YouTubeBridgeServer()
        self.resolver = LyricsResolver(http_client=self.http_client, disk_cache=self.disk_cache)
        self.playlist_resolver = PlaylistResolver(self.resolver, disk_cache=self.disk_cache)
        self.audio_recognizer = AudioRecognizer()
        self.translator = LyricTranslator(http_client=self.http_client, disk_cache=self.disk_cache)
        self.sync = SyncEngine()

        saved_pos = (
            (self.config.window_x, self.config.window_y)
            if self.config.window_x is not None and self.config.window_y is not None
            else None
        )
        self.overlay = OverlayWindow(
            initial_pos=saved_pos,
            style_settings=self.config.overlay_style,
            on_position_changed=self.config.set_window_pos,
            on_lock_changed=self._on_lock_changed,
        )

        self._active_track_key = ""
        self._current_track: Optional[TrackInfo] = None
        self._active_lyric_song: Optional[Tuple[str, str]] = None
        self._lyric_generation: int = 0
        self._running = True
        self._settings_dialog: Optional[OverlaySettingsDialog] = None
        self._log_dialog: Optional[LogViewerDialog] = None
        self._previewing_settings = False
        self._status_summary = "재생 대기 중"

        self._media_load_task: Optional[asyncio.Task] = None
        self._chapter_load_task: Optional[asyncio.Task] = None
        self._prefetch_tasks: set[asyncio.Task] = set()
        self._prefetched_chapters: set[Tuple[str, int]] = set()

        self._is_playlist_mode = False
        self._late_playlist_checked = False
        self._chapters: List[ChapterTrack] = []
        self._chapter_starts: List[float] = []
        self._active_chapter_idx: int = -1

        self._is_audio_mode = False
        self._audio_started_without_track = False
        self._audio_fallback_active = False
        self._audio_match: Optional[AudioMatch] = None
        self._audio_base_video_pos: Optional[float] = None
        self._last_audio_video_pos: Optional[float] = None
        self._audio_seek_recheck_at: float = 0.0
        self._audio_retry_count: int = 0
        self._is_recognizing = False
        self._pending_audio_fallback = False
        self._last_audio_attempt_mono = 0.0
        self._manual_audio_requested = False

        self.hotkey_filter = GlobalHotkeyFilter({
            1: self.overlay.toggle_lock,
            2: lambda: self._adjust_sync(-0.2),
            3: lambda: self._adjust_sync(0.2),
            4: self.overlay.toggle_visibility,
            5: self.quit,
            6: self._request_manual_audio_recognition,
            7: self._cycle_foreign_mode,
        })
        self.app.installNativeEventFilter(self.hotkey_filter)
        failed_hotkeys = self.hotkey_filter.register_all()
        self._init_tray()
        if failed_hotkeys:
            self.overlay.show_toast(
                f"단축키 충돌: {', '.join(failed_hotkeys)}",
                duration_ms=3000,
            )
        elif self.config.is_first_run:
            # 첫 실행 안내 후 설정 파일을 생성해 다음 실행부터는 재표시되지 않도록 함
            self.config.save()
            self.overlay.show_toast(
                "Live-Lyric 시작! 노래 재생 시 가사가 표시됩니다 (이동: Ctrl+Alt+L)",
                duration_ms=5000,
            )
            if self.tray_icon.supportsMessages():
                self.tray_icon.showMessage(
                    "Live-Lyric 실행 중 ♪",
                    "우하단 트레이 아이콘에서 스타일 설정·번역 모드를 바꿀 수 있습니다.\n위치 이동: Ctrl+Alt+L",
                    QSystemTrayIcon.MessageIcon.Information,
                    5000,
                )
        else:
            self.overlay.show_toast("Live-Lyric 실행 중 ♪ (이동: Ctrl+Alt+L)", duration_ms=2200)

    @staticmethod
    def _create_tray_icon(paused: bool = False) -> QIcon:
        pix = QPixmap(64, 64)
        pix.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pix)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        if paused:
            painter.setBrush(QColor(24, 28, 36, 230))
            painter.setPen(QPen(QColor(130, 144, 166, 240), 3))
            painter.drawRoundedRect(4, 4, 56, 56, 14, 14)
            painter.setBrush(QColor(170, 182, 200, 255))
            painter.setPen(Qt.PenStyle.NoPen)
            painter.drawRoundedRect(20, 18, 9, 28, 3, 3)
            painter.drawRoundedRect(35, 18, 9, 28, 3, 3)
        else:
            painter.setBrush(QColor(18, 24, 34, 240))
            painter.setPen(QPen(QColor(0, 200, 255, 255), 3))
            painter.drawRoundedRect(4, 4, 56, 56, 14, 14)

            font = QFont("Malgun Gothic", 26)
            font.setBold(True)
            painter.setFont(font)
            painter.setPen(QColor(0, 215, 255, 255))
            painter.drawText(QRect(0, 0, 64, 64), Qt.AlignmentFlag.AlignCenter, "♪")
        painter.end()
        return QIcon(pix)

    def _update_tray_icon(self):
        if not hasattr(self, "tray_icon"):
            return
        self.tray_icon.setIcon(self._icon_paused if self.config.detection_paused else self._icon_active)

    def _init_tray(self):
        self._icon_active = self._create_tray_icon(paused=False)
        self._icon_paused = self._create_tray_icon(paused=True)
        self.tray_icon = QSystemTrayIcon(
            self._icon_paused if self.config.detection_paused else self._icon_active,
            self.app,
        )
        self.tray_icon.setToolTip("Live-Lyric 실시간 가사 오버레이")

        menu = QMenu()
        self._act_status_header = QAction("상태: 재생 대기 중", menu)
        self._act_status_header.setEnabled(False)
        menu.addAction(self._act_status_header)
        menu.addSeparator()

        self._act_pause_detection = QAction("일시 중지", menu)
        self._act_pause_detection.setCheckable(True)
        self._act_pause_detection.setChecked(self.config.detection_paused)
        self._act_pause_detection.triggered.connect(self._toggle_detection_paused)
        menu.addAction(self._act_pause_detection)

        self._act_move = QAction("위치 이동 모드 (Ctrl+Alt+L)", menu)
        self._act_move.setCheckable(True)
        self._act_move.triggered.connect(self.overlay.toggle_lock)
        menu.addAction(self._act_move)

        self._act_hide = QAction("오버레이 숨기기 (Ctrl+Alt+H)", menu)
        self._act_hide.setCheckable(True)
        self._act_hide.triggered.connect(self.overlay.toggle_visibility)
        menu.addAction(self._act_hide)

        act_settings = QAction("오버레이 스타일 설정...", menu)
        act_settings.triggered.connect(self._open_settings_dialog)
        menu.addAction(act_settings)
        menu.addSeparator()

        # 서브메뉴 1: 유튜브 연동
        youtube_menu = QMenu("유튜브 연동", menu)
        self._act_youtube_only = QAction("유튜브 연동만 감지", youtube_menu)
        self._act_youtube_only.setCheckable(True)
        self._act_youtube_only.setChecked(self.config.youtube_bridge_only)
        self._act_youtube_only.triggered.connect(self._toggle_youtube_bridge_only)
        youtube_menu.addAction(self._act_youtube_only)

        act_install_script = QAction("스크립트 설치 안내...", youtube_menu)
        act_install_script.triggered.connect(self._open_userscript_install)
        youtube_menu.addAction(act_install_script)
        menu.addMenu(youtube_menu)

        # 서브메뉴 2: 번역 · AI
        ai_menu = QMenu("번역 · AI", menu)
        self._foreign_mode_menu = QMenu("외국어 표시 모드", ai_menu)
        self._foreign_mode_group = QActionGroup(self._foreign_mode_menu)
        self._foreign_mode_group.setExclusive(True)
        self._foreign_mode_actions: dict[str, QAction] = {}
        for mode_id, label in self.FOREIGN_MODE_OPTIONS:
            act = QAction(label, self._foreign_mode_menu)
            act.setCheckable(True)
            act.setChecked(mode_id == self.config.foreign_mode)
            act.triggered.connect(lambda checked, mid=mode_id: self._select_foreign_mode(mid))
            self._foreign_mode_group.addAction(act)
            self._foreign_mode_menu.addAction(act)
            self._foreign_mode_actions[mode_id] = act
        ai_menu.addMenu(self._foreign_mode_menu)

        self._act_gemini_key = QAction("Gemini API 키 설정...", ai_menu)
        self._act_gemini_key.triggered.connect(self._prompt_gemini_api_key)
        ai_menu.addAction(self._act_gemini_key)

        self._gemini_model_menu = QMenu("Gemini 번역 모델", ai_menu)
        self._gemini_model_group = QActionGroup(self._gemini_model_menu)
        self._gemini_model_group.setExclusive(True)
        self._custom_gemini_models: List[Tuple[str, str]] = list(self.GEMINI_PRESET_MODELS)
        self._rebuild_gemini_model_menu()
        ai_menu.addMenu(self._gemini_model_menu)
        menu.addMenu(ai_menu)

        # 서브메뉴 3: 도구 · 초기화
        tools_menu = QMenu("도구 · 초기화", menu)
        act_rec = QAction("현재 재생 곡 오디오 인식 (Ctrl+Alt+R)", tools_menu)
        act_rec.triggered.connect(self._request_manual_audio_recognition)
        tools_menu.addAction(act_rec)
        tools_menu.addSeparator()

        act_reset_sync = QAction("현재 곡 싱크 오프셋 초기화", tools_menu)
        act_reset_sync.triggered.connect(self._reset_current_sync)
        tools_menu.addAction(act_reset_sync)

        act_reset_pos = QAction("오버레이 위치 초기화", tools_menu)
        act_reset_pos.triggered.connect(self._reset_overlay_position)
        tools_menu.addAction(act_reset_pos)
        tools_menu.addSeparator()

        act_logs = QAction("실시간 로그 보기...", tools_menu)
        act_logs.triggered.connect(self._open_log_dialog)
        tools_menu.addAction(act_logs)

        act_manual = QAction("사용 설명서 열기...", tools_menu)
        act_manual.triggered.connect(self._open_user_manual)
        tools_menu.addAction(act_manual)
        menu.addMenu(tools_menu)
        menu.addSeparator()

        act_quit = QAction("종료 (Ctrl+Alt+Q)", menu)
        act_quit.triggered.connect(self.quit)
        menu.addAction(act_quit)

        menu.aboutToShow.connect(self._sync_tray_menu_states)
        self.tray_icon.activated.connect(self._on_tray_activated)
        self.tray_icon.setContextMenu(menu)
        self.tray_icon.show()

    def _update_tray_tooltip(self, detail: str = ""):
        self._status_summary = detail or "재생 대기 중"
        if not hasattr(self, "tray_icon"):
            return
        msg = f"Live-Lyric | {detail}" if detail else "Live-Lyric 실시간 가사 오버레이"
        # Windows 트레이 툴팁 최대 127자 제한 준수
        self.tray_icon.setToolTip(msg[:124] + "..." if len(msg) > 127 else msg)

    def _rebuild_gemini_model_menu(self):
        self._gemini_model_menu.clear()
        for act in list(self._gemini_model_group.actions()):
            self._gemini_model_group.removeAction(act)

        models = list(self._custom_gemini_models)
        cur_model = self.config.gemini_model
        if cur_model and all(m_id != cur_model for m_id, _ in models):
            models.insert(0, (cur_model, f"{cur_model} (현재 선택)"))

        for m_id, label in models:
            act = QAction(label, self._gemini_model_menu)
            act.setCheckable(True)
            act.setChecked(m_id == cur_model)
            act.triggered.connect(lambda checked, mid=m_id: self._select_gemini_model(mid))
            self._gemini_model_group.addAction(act)
            self._gemini_model_menu.addAction(act)

        self._gemini_model_menu.addSeparator()
        act_fetch = QAction("API에서 내 모델 목록 불러오기...", self._gemini_model_menu)
        act_fetch.triggered.connect(self._fetch_gemini_models_from_api)
        self._gemini_model_menu.addAction(act_fetch)

        act_custom = QAction("모델명 직접 입력...", self._gemini_model_menu)
        act_custom.triggered.connect(self._prompt_custom_gemini_model)
        self._gemini_model_menu.addAction(act_custom)

    def _sync_tray_menu_states(self):
        summary = self._status_summary if len(self._status_summary) <= 46 else (self._status_summary[:43] + "...")
        self._act_status_header.setText(f"상태: {summary}")
        self._act_move.setChecked(not self.overlay.is_locked)
        self._act_hide.setChecked(self.overlay.is_overlay_hidden)
        self._act_youtube_only.setChecked(self.config.youtube_bridge_only)
        self._act_pause_detection.setChecked(self.config.detection_paused)
        mode_short = {
            "auto": "자동(발음+번역)",
            "orig_trans": "원문+번역",
            "off": "원문만",
        }
        label = mode_short.get(self.config.foreign_mode, "자동")
        self._foreign_mode_menu.setTitle(f"외국어 표시 모드 ({label})")
        for mode_id, act in self._foreign_mode_actions.items():
            act.setChecked(mode_id == self.config.foreign_mode)
        key_state = "연결됨" if self.config.gemini_api_key else "미설정"
        self._act_gemini_key.setText(f"Gemini API 키 설정 ({key_state})...")
        self._gemini_model_menu.setTitle(f"Gemini 번역 모델 ({self.config.gemini_model})")
        for act in self._gemini_model_group.actions():
            m_id = act.text().split(" (", 1)[0]
            act.setChecked(m_id == self.config.gemini_model)

    def _prompt_gemini_api_key(self):
        cur = self.config.gemini_api_key
        masked = f"{cur[:6]}...{cur[-4:]}" if len(cur) > 12 else ("설정됨" if cur else "없음")
        prompt = (
            f"Google AI Studio (aistudio.google.com) API 키를 입력하세요.\n"
            f"현재 키: {masked} (로컬 DPAPI 암호화 저장)\n"
            f"(기존 키를 지우고 싶으면 빈 칸으로 확인을 누르세요)"
        )
        text, ok = QInputDialog.getText(
            None,
            "Gemini API 키 설정",
            prompt,
            QLineEdit.EchoMode.Password,
            "",
        )
        if not ok:
            return
        new_key = text.strip()
        self.config.set_gemini_api_key(new_key)
        if new_key:
            self.overlay.show_toast(f"Gemini API 키 암호화 저장 ({self.config.gemini_model})")
        else:
            self.overlay.show_toast("Gemini API 키 삭제 (Google 번역 사용)")
        self._retranslate_current_song()

    def _select_gemini_model(self, model_id: str):
        self.config.set_gemini_model(model_id)
        self._rebuild_gemini_model_menu()
        self.overlay.show_toast(f"Gemini 모델: {model_id}")
        self._retranslate_current_song()

    def _prompt_custom_gemini_model(self):
        text, ok = QInputDialog.getText(
            None,
            "Gemini 모델명 직접 입력",
            "사용할 Gemini 모델 ID를 입력하세요:",
            QLineEdit.EchoMode.Normal,
            self.config.gemini_model,
        )
        if ok and text.strip():
            self._select_gemini_model(text.strip())

    def _fetch_gemini_models_from_api(self):
        if not self.config.gemini_api_key:
            self.overlay.show_toast("먼저 Gemini API 키를 설정해 주세요")
            return
        self.overlay.show_toast("Gemini 모델 목록 조회 중...")
        asyncio.create_task(self._async_fetch_gemini_models())

    async def _async_fetch_gemini_models(self):
        models = await self.translator.list_gemini_models(
            self.config.gemini_api_key,
            http_client=self.http_client,
        )
        if not models:
            self.overlay.show_toast("모델 목록 조회 실패 (API 키 확인)")
            return
        self._custom_gemini_models = [(m, m) for m in models]
        self._rebuild_gemini_model_menu()
        self.overlay.show_toast(f"사용 가능 모델 {len(models)}개 불러옴")

    def _retranslate_current_song(self):
        if not self.sync.lyrics or self._active_lyric_song is None:
            return
        lines = [txt for _, txt in self.sync.lyrics]
        if self.translator.detect_language(lines) == "ko":
            return
        self._lyric_generation += 1
        title, artist = self._active_lyric_song
        asyncio.create_task(
            self._load_foreign_annotations(self._lyric_generation, title, artist, list(self.sync.lyrics))
        )

    def _select_foreign_mode(self, mode_id: str):
        self.config.set_foreign_mode(mode_id)
        for mid, act in self._foreign_mode_actions.items():
            act.setChecked(mid == mode_id)
        labels = dict(self.FOREIGN_MODE_OPTIONS)
        self.overlay.show_toast(f"표시 모드: {labels.get(mode_id, mode_id)}")

    def _cycle_foreign_mode(self):
        order = [m_id for m_id, _ in self.FOREIGN_MODE_OPTIONS]
        cur = self.config.foreign_mode
        nxt = order[(order.index(cur) + 1) % len(order)] if cur in order else order[0]
        self._select_foreign_mode(nxt)

    def _on_tray_activated(self, reason):
        if reason in (
            QSystemTrayIcon.ActivationReason.Trigger,
            QSystemTrayIcon.ActivationReason.DoubleClick,
        ):
            self.overlay.toggle_visibility()

    def _reset_current_sync(self):
        self.sync.offset = 0.0
        if self._active_lyric_song is not None:
            self.config.set_song_offset(self._active_lyric_song[0], self._active_lyric_song[1], 0.0)
        self.overlay.show_toast("싱크 오프셋 초기화 (0.0초)")

    def _has_active_playing_lyrics(self) -> bool:
        return bool(self._current_track and self._current_track.is_playing and self.sync.lyrics)

    def _should_show_sample_lyrics(self) -> bool:
        return (not self._has_active_playing_lyrics()) and (
            self._previewing_settings or not self.overlay.is_locked
        )

    def _clear_overlay_lyrics(self, four_line: bool = False):
        self.overlay.set_lyrics_text("", "", "", "", four_line=four_line)
        self.overlay.set_scroll_lyrics(None, four_line=four_line)

    def _render_lyrics_at(self, sync_pos: float, four_line: bool):
        if self.overlay._display_style == "scroll":
            state = self.sync.get_scroll_window(sync_pos, self.config.foreign_mode)
            self.overlay.set_scroll_lyrics(state, four_line=four_line)
        else:
            cur, cur_sub, nxt, nxt_sub = self.sync.get_display_lines(sync_pos, self.config.foreign_mode)
            self.overlay.set_lyrics_text(cur, nxt, cur_sub, nxt_sub, four_line=four_line)

    def _on_lock_changed(self, is_locked: bool):
        if not is_locked and self._should_show_sample_lyrics():
            self._show_preview_sample(move_mode=True)
        elif is_locked and not self._should_show_sample_lyrics() and not self._has_active_playing_lyrics():
            self._clear_overlay_lyrics(four_line=False)

    def _open_settings_dialog(self):
        if self._settings_dialog is not None and self._settings_dialog.isVisible():
            self._settings_dialog.raise_()
            self._settings_dialog.activateWindow()
            return

        if self.overlay.is_overlay_hidden:
            self.overlay.toggle_visibility()

        self._previewing_settings = not self._has_active_playing_lyrics()
        if self._previewing_settings:
            self._show_preview_sample()

        dlg = OverlaySettingsDialog(
            current_style=self.config.overlay_style,
            on_preview=self._on_settings_preview,
            on_save=self._on_settings_save,
            on_cancel=self._on_settings_cancel,
        )
        dlg.finished.connect(self._on_settings_closed)
        self._settings_dialog = dlg
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()

    def _show_preview_sample(self, move_mode: bool = False):
        show_four = self.config.foreign_mode != "off"
        main_line = (
            "드래그해서 원하는 위치로 이동하세요 (완료: Ctrl+Alt+L)"
            if move_mode
            else "Live-Lyric 실시간 가사 오버레이 미리보기입니다 (긴 문장은 자동으로 축소됩니다)"
        )
        if self.overlay._display_style == "scroll":
            sample_state = {
                "focus_pos": 2.0,
                "next_gap": 4.0,
                "items": [
                    (0, "지나간 두 번째 전 가사입니다", "이전 가사 번역" if show_four else ""),
                    (1, "방금 지나간 이전 가사입니다", "방금 가사 번역" if show_four else ""),
                    (2, main_line, "현재 가사 번역 미리보기" if show_four else ""),
                    (3, "곧 나올 다음 가사가 위로 올라옵니다", "다음 가사 번역 미리보기" if show_four else ""),
                    (4, "그다음 미래 가사도 부드럽게 페이드인됩니다", "미래 가사 번역" if show_four else ""),
                ],
            }
            self.overlay.set_scroll_lyrics(sample_state, four_line=show_four)
        else:
            self.overlay.set_lyrics_text(
                main_line,
                "다음 줄 가사가 아래에 표시됩니다",
                "번역 줄 색상 및 스타일 미리보기" if show_four else "",
                "다음 줄 번역 미리보기" if show_four else "",
                four_line=show_four,
            )

    def _on_settings_preview(self, style: dict):
        self.overlay.apply_style_settings(style)
        if self._should_show_sample_lyrics():
            self._show_preview_sample(move_mode=not self.overlay.is_locked and not self._previewing_settings)

    def _on_settings_save(self, style: dict):
        self.config.set_overlay_style(style)
        self.overlay.apply_style_settings(self.config.overlay_style)
        self.overlay.show_toast("오버레이 스타일 저장 완료")

    def _on_settings_cancel(self, original_style: dict):
        self.overlay.apply_style_settings(original_style)

    def _on_settings_closed(self, _result: int):
        self._previewing_settings = False
        self._settings_dialog = None
        if not self._should_show_sample_lyrics() and not self._has_active_playing_lyrics():
            self._clear_overlay_lyrics(four_line=False)

    def _reset_overlay_position(self):
        self.overlay.reset_position()
        self.config.clear_window_pos()
        self.overlay.show_toast("오버레이 위치 초기화")

    def _open_log_dialog(self):
        if self._log_dialog is not None and self._log_dialog.isVisible():
            self._log_dialog.refresh(force=True)
            self._log_dialog.raise_()
            self._log_dialog.activateWindow()
            return
        dlg = LogViewerDialog(get_log_file_path())
        dlg.finished.connect(self._on_log_dialog_closed)
        self._log_dialog = dlg
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()

    def _on_log_dialog_closed(self, _result: int):
        self._log_dialog = None

    def _reset_active_track_state(self):
        self._active_track_key = ""
        self._active_lyric_song = None
        self._reset_playback_modes()
        self.sync.set_lyrics([])
        if not self._should_show_sample_lyrics():
            self._clear_overlay_lyrics(four_line=False)

    def _toggle_youtube_bridge_only(self):
        enabled = not self.config.youtube_bridge_only
        self.config.set_youtube_bridge_only(enabled)
        self._reset_active_track_state()
        if enabled:
            self.overlay.show_toast("유튜브 연동만 감지 (다른 사이트 무시)")
        else:
            self.overlay.show_toast("모든 미디어 앱 감지 (SMTC 포함)")

    def _toggle_detection_paused(self):
        paused = not self.config.detection_paused
        self.config.set_detection_paused(paused)
        self._update_tray_icon()
        if paused:
            self._reset_active_track_state()
            self.overlay.show_toast("일시 중지됨")
        else:
            self._active_track_key = ""
            self.overlay.show_toast("일시 중지 해제됨")

    def _open_userscript_install(self):
        url = self.bridge.install_page_url
        try:
            webbrowser.open(url)
            self.overlay.show_toast("브라우저에서 스크립트 설치 안내를 열었습니다", duration_ms=3000)
        except Exception:
            self.overlay.show_toast(f"설치 안내 주소: {url}", duration_ms=4000)

    def _open_user_manual(self):
        try:
            webbrowser.open(self.MANUAL_URL)
            self.overlay.show_toast("브라우저에서 사용 설명서를 열었습니다", duration_ms=2500)
        except Exception:
            self.overlay.show_toast(f"사용 설명서: {self.MANUAL_URL}", duration_ms=4000)

    async def _get_active_track(self) -> Optional[TrackInfo]:
        bridge_track = self.bridge.get_current_track()
        if self.config.youtube_bridge_only:
            return bridge_track
        if bridge_track is not None:
            return bridge_track
        return await self.watcher.get_current_track()

    @staticmethod
    def _fmt_time(sec: float) -> str:
        total = int(max(0, sec))
        m, s = divmod(total, 60)
        h, m = divmod(m, 60)
        return f"{h}:{m:02d}:{s:02d}" if h > 0 else f"{m:02d}:{s:02d}"

    def _adjust_sync(self, delta: float):
        new_offset = self.sync.adjust_offset(delta)
        if self._active_lyric_song is not None:
            self.config.set_song_offset(self._active_lyric_song[0], self._active_lyric_song[1], new_offset)
        sign = "+" if new_offset >= 0 else ""
        self.overlay.show_toast(f"싱크 오프셋: {sign}{new_offset:.1f}초")

    def _request_manual_audio_recognition(self):
        if self._is_recognizing:
            self.overlay.show_toast("이미 오디오 인식 중...")
            return
        self._manual_audio_requested = True

    def quit(self):
        self._running = False
        self.hotkey_filter.unregister_all()
        if self._settings_dialog is not None:
            self._settings_dialog.close()
        if self._log_dialog is not None:
            self._log_dialog.close()
        if hasattr(self, "tray_icon"):
            self.tray_icon.hide()
        self.overlay.close()
        self.app.quit()

    async def _load_foreign_annotations(
        self,
        gen: int,
        title: str,
        artist: str,
        lyrics: List[Tuple[float, str]],
    ):
        has_api_key = bool(self.config.gemini_api_key.strip())
        badge_text = "AI 번역 정제 중..." if has_api_key else "번역 중..."
        show_badge = self.config.foreign_mode != "off"
        if show_badge:
            self.overlay.set_persistent_badge(badge_text)
        try:
            cache_key = f"{artist.strip().lower()}::{title.strip().lower()}::{len(lyrics)}"
            lines = [txt for _, txt in lyrics]

            def _on_partial(p_lang: str, p_trans: List[str], p_prons: List[str], p_engine: str):
                if gen != self._lyric_generation:
                    return
                self.sync.set_annotations(p_lang, p_trans, p_prons)
                self._logger.info("    -> 1차 번역 표시 [%s] (AI 번역 대기 중)", p_engine)

            lang, translations, pronunciations, used_engine = await self.translator.translate_lyrics(
                cache_key,
                lines,
                api_key=self.config.gemini_api_key,
                model=self.config.gemini_model,
                on_partial=_on_partial if has_api_key else None,
            )
            if gen != self._lyric_generation:
                return
            self.sync.set_annotations(lang, translations, pronunciations)
            if lang != "ko":
                lang_name = "일본어(발음+번역)" if lang == "ja" else "외국어(번역)"
                self._logger.info("    -> %s 변환 완료 [%s]", lang_name, used_engine)
        finally:
            if show_badge and gen == self._lyric_generation:
                self.overlay.clear_persistent_badge(badge_text)

    def _apply_lyrics(self, lyrics: List[Tuple[float, str]], title: str, artist: str):
        self._lyric_generation += 1
        gen = self._lyric_generation
        self._active_lyric_song = (title, artist)
        saved_offset = self.config.get_song_offset(title, artist)
        self.sync.set_lyrics(lyrics, initial_offset=saved_offset)
        if lyrics and self.translator.detect_language([txt for _, txt in lyrics]) != "ko":
            asyncio.create_task(self._load_foreign_annotations(gen, title, artist, lyrics))

    def _cancel_background_tasks(self):
        for task_attr in ("_media_load_task", "_chapter_load_task"):
            task = getattr(self, task_attr, None)
            if task is not None and not task.done():
                task.cancel()
            setattr(self, task_attr, None)
        for task in list(self._prefetch_tasks):
            if not task.done():
                task.cancel()
        self._prefetch_tasks.clear()

    def _reset_playback_modes(self):
        self._cancel_background_tasks()
        self._lyric_generation += 1
        self.overlay.clear_persistent_badge("번역 중...")
        self.overlay.clear_persistent_badge("AI 번역 정제 중...")
        self._is_playlist_mode = False
        self._late_playlist_checked = False
        self._chapters = []
        self._chapter_starts = []
        self._active_chapter_idx = -1
        self._prefetched_chapters.clear()
        self._is_audio_mode = False
        self._audio_started_without_track = False
        self._audio_fallback_active = False
        self._audio_match = None
        self._audio_base_video_pos = None
        self._last_audio_video_pos = None
        self._audio_seek_recheck_at = 0.0
        self._audio_retry_count = 0
        self._pending_audio_fallback = False
        self._last_audio_attempt_mono = 0.0

    async def _run_audio_recognition(
        self,
        expected_track_key: str,
        manual: bool = False,
        ignore_cooldown: bool = False,
    ):
        if self._is_recognizing:
            return
        now = time.monotonic()
        if not manual and not ignore_cooldown and (now - self._last_audio_attempt_mono) < self.AUDIO_RETRY_COOLDOWN:
            return

        self._is_recognizing = True
        self._last_audio_attempt_mono = now
        try:
            self._logger.info("  -> [3단계] WASAPI 오디오 캡처 및 Shazam 곡 인식 시작 (약 6초)...")
            self.overlay.show_toast("오디오 인식 중... (6초)", duration_ms=6000)
            match = await self.audio_recognizer.recognize_current_audio()

            if not manual and (expected_track_key != self._active_track_key or self._is_playlist_mode):
                return

            if match is None:
                if manual:
                    self._logger.info("  -> [3단계] 곡을 식별하지 못했습니다.")
                    self.overlay.show_toast("곡을 식별하지 못했습니다")
                elif self._audio_retry_count < self.MAX_AUDIO_RETRIES:
                    self._audio_retry_count += 1
                    self._audio_seek_recheck_at = time.monotonic() + self.AUDIO_FAIL_RETRY_DELAY
                    self._logger.info(
                        "  -> [3단계] 곡을 식별하지 못했습니다. %d초 후 재시도 (%d/%d)",
                        int(self.AUDIO_FAIL_RETRY_DELAY),
                        self._audio_retry_count,
                        self.MAX_AUDIO_RETRIES,
                    )
                else:
                    self._logger.info("  -> [3단계] 연속 식별 실패 (재시도 중단, Ctrl+Alt+R로 수동 인식 가능)")
                return

            self._audio_retry_count = 0
            disp_artist = f"{match.artist} - " if match.artist else ""
            self._logger.info("  -> [3단계 인식 성공] %s%s (위치: %s)", disp_artist, match.title, self._fmt_time(match.offset_sec))
            self.overlay.show_toast(f"인식: {disp_artist}{match.title}", duration_ms=2000)
            self._update_tray_tooltip(f"[오디오] {disp_artist}{match.title}")

            lyrics = await self.resolver.fetch_lyrics(match.title, match.artist)
            if not manual and (expected_track_key != self._active_track_key or self._is_playlist_mode):
                return

            latest_track = await self._get_active_track()
            self._current_track = latest_track

            self._is_playlist_mode = False
            self._is_audio_mode = True
            self._audio_started_without_track = manual and (latest_track is None)
            self._audio_match = match
            self._audio_base_video_pos = latest_track.position if latest_track is not None else None
            self._last_audio_video_pos = self._audio_base_video_pos
            self._audio_seek_recheck_at = 0.0
            self._apply_lyrics(lyrics, match.title, match.artist)

            if lyrics:
                self._logger.info("    -> 싱크 가사 로드 완료 (%d줄)", len(lyrics))
                self._update_tray_tooltip(f"[오디오] {disp_artist}{match.title} ({len(lyrics)}줄)")
            else:
                self._logger.info("    -> 인식된 곡의 싱크 가사 없음")
                self._update_tray_tooltip(f"[오디오] {disp_artist}{match.title} (가사 없음)")
                self.overlay.show_toast(f"싱크 가사 없음: {disp_artist}{match.title}", duration_ms=2500)
        finally:
            self._is_recognizing = False

    async def _load_media(self, track: TrackInfo, playlist_only: bool = False):
        """1단계(단일 곡) -> 2단계(모음집) -> 3단계(오디오 핑거프린팅) 비동기 폴백 파이프라인."""
        key = track.key
        chapters: List[ChapterTrack] = []
        lyrics: List[Tuple[float, str]] = []
        tried_playlist = False
        is_playlist_hint = self.playlist_resolver.looks_like_playlist(track.title)

        try:
            if playlist_only or track.duration >= self.LONG_VIDEO_THRESHOLD or is_playlist_hint:
                if track.duration >= self.LONG_VIDEO_THRESHOLD:
                    self._logger.info("  -> 긴 영상 감지: 유튜브 모음집 챕터/타임스탬프 조회 중...")
                else:
                    self._logger.info("  -> 모음집 키워드 감지: 유튜브 모음집 챕터/타임스탬프 조회 중...")
                chapters = await self.playlist_resolver.fetch_chapters(
                    track.title, track.artist, track.duration, video_url=track.video_url
                )
                tried_playlist = True
                if track.duration >= self.FALLBACK_PLAYLIST_MIN_DURATION:
                    self._late_playlist_checked = True

            if not playlist_only and not chapters:
                lyrics = await self.resolver.fetch_lyrics(track.title, track.artist, track.duration)
                if not lyrics and not tried_playlist and track.duration >= self.FALLBACK_PLAYLIST_MIN_DURATION:
                    self._logger.info("  -> 단일 곡 가사 없음: 모음집 타임스탬프 폴백 조회 중...")
                    chapters = await self.playlist_resolver.fetch_chapters(
                        track.title, track.artist, track.duration, video_url=track.video_url
                    )
                    self._late_playlist_checked = True
        except asyncio.CancelledError:
            return

        if key != self._active_track_key:
            return

        if chapters:
            self._is_playlist_mode = True
            self._audio_fallback_active = False
            self._is_audio_mode = False
            self._pending_audio_fallback = False
            self._audio_match = None
            self._chapters = chapters
            self._chapter_starts = [c.start_time for c in chapters]
            self._active_chapter_idx = -1
            self._logger.info("  -> 모음집 모드 활성화 (%d트랙 파싱 완료)", len(chapters))
            self._update_tray_tooltip(f"[모음집 {len(chapters)}곡] {track.title}")
        elif playlist_only:
            return
        elif lyrics:
            self._is_playlist_mode = False
            self._apply_lyrics(lyrics, track.title, track.artist)
            self._logger.info("  -> 싱크 가사 로드 완료 (%d줄)", len(lyrics))
            disp_artist = f"{track.artist} - " if track.artist else ""
            self._update_tray_tooltip(f"{disp_artist}{track.title}")
            self.overlay.show_toast(f"♪ {disp_artist}{track.title}", duration_ms=2500)
        else:
            self._logger.info("  -> 1·2단계 가사 매칭 실패: 재생 중이면 3단계 오디오 인식 자동 시작")
            self._audio_fallback_active = True
            self._last_audio_video_pos = track.position
            self._pending_audio_fallback = True

    async def _load_chapter_lyrics(self, expected_key: str, idx: int, chap: ChapterTrack):
        try:
            lyrics = await self.resolver.fetch_lyrics(chap.title, chap.artist, chap.duration)
        except asyncio.CancelledError:
            return

        if expected_key != self._active_track_key or idx != self._active_chapter_idx:
            return
        self._apply_lyrics(lyrics, chap.title, chap.artist)
        disp_artist = f"{chap.artist} - " if chap.artist else ""
        self._update_tray_tooltip(f"[트랙 {idx + 1}/{len(self._chapters)}] {disp_artist}{chap.title}")
        if lyrics:
            self._logger.info("    -> 싱크 가사 로드 완료 (%d줄)", len(lyrics))
            self._update_tray_tooltip(f"[트랙 {idx + 1}/{len(self._chapters)}] {disp_artist}{chap.title} ({len(lyrics)}줄)")
            self.overlay.show_toast(f"♪ {disp_artist}{chap.title}", duration_ms=2500)
        else:
            self._logger.info("    -> 싱크 가사 없음")
            self._update_tray_tooltip(f"[트랙 {idx + 1}/{len(self._chapters)}] {disp_artist}{chap.title} (가사 없음)")
            self.overlay.show_toast(f"싱크 가사 없음: {disp_artist}{chap.title}", duration_ms=2500)

    async def _prefetch_chapter(self, expected_key: str, idx: int, chap: ChapterTrack):
        try:
            disp_artist = f"{chap.artist} - " if chap.artist else ""
            self._logger.info("  [프리페칭] 다음 트랙(%d/%d) 준비 중: %s%s", idx + 1, len(self._chapters), disp_artist, chap.title)
            lyrics = await self.resolver.fetch_lyrics(chap.title, chap.artist, chap.duration)
            if expected_key != self._active_track_key or not lyrics:
                return
            lines = [txt for _, txt in lyrics]
            if self.translator.detect_language(lines) != "ko":
                cache_key = f"{chap.artist.strip().lower()}::{chap.title.strip().lower()}::{len(lyrics)}"
                await self.translator.translate_lyrics(
                    cache_key,
                    lines,
                    api_key=self.config.gemini_api_key,
                    model=self.config.gemini_model,
                )
        except asyncio.CancelledError:
            return
        except Exception:
            pass

    def _schedule_next_chapter_prefetch(self, track: TrackInfo):
        if not self._chapters or self._active_chapter_idx < 0:
            return
        nxt_idx = self._active_chapter_idx + 1
        if nxt_idx >= len(self._chapters):
            return
        cur_chap = self._chapters[self._active_chapter_idx]
        if (cur_chap.end_time - track.position) > self.CHAPTER_PREFETCH_LEAD_SEC:
            return
        tag = (track.key, nxt_idx)
        if tag in self._prefetched_chapters:
            return
        self._prefetched_chapters.add(tag)
        nxt_chap = self._chapters[nxt_idx]
        task = asyncio.create_task(self._prefetch_chapter(track.key, nxt_idx, nxt_chap))
        self._prefetch_tasks.add(task)
        task.add_done_callback(self._prefetch_tasks.discard)

    def _switch_chapter_if_needed(self, track: TrackInfo):
        if not self._chapters:
            return
        idx = max(0, bisect.bisect_right(self._chapter_starts, track.position) - 1)
        if idx == self._active_chapter_idx:
            self._schedule_next_chapter_prefetch(track)
            return

        self._active_chapter_idx = idx
        chap = self._chapters[idx]
        self.sync.set_lyrics([])
        self.overlay.set_lyrics_text("", "")
        disp_artist = f"{chap.artist} - " if chap.artist else ""
        self._logger.info(
            "  [트랙 %d/%d] %s%s (시작: %s)",
            idx + 1,
            len(self._chapters),
            disp_artist,
            chap.title,
            self._fmt_time(chap.start_time),
        )

        if self._chapter_load_task is not None and not self._chapter_load_task.done():
            self._chapter_load_task.cancel()
        self._chapter_load_task = asyncio.create_task(
            self._load_chapter_lyrics(track.key, idx, chap)
        )

    async def poll_loop(self):
        self._logger.info("=== LiveLyric 실행됨 (1·2·3단계 + 외국어 발음/번역 + 영구 캐시) ===")
        self._logger.info(
            "단축키: Ctrl+Alt+L(이동) | Ctrl+Alt+[/](싱크) | Ctrl+Alt+T(번역모드) | Ctrl+Alt+R(오디오인식) | Ctrl+Alt+H(숨김) | Ctrl+Alt+Q(종료)"
        )

        await self.bridge.start()

        try:
            while self._running:
                if self._manual_audio_requested:
                    self._manual_audio_requested = False
                    self._audio_retry_count = 0
                    asyncio.create_task(self._run_audio_recognition(self._active_track_key, manual=True))

                if self.config.detection_paused:
                    self._current_track = None
                    if self._active_track_key or self._is_audio_mode:
                        self._reset_active_track_state()
                    elif not self._should_show_sample_lyrics():
                        self._clear_overlay_lyrics(four_line=False)
                    self._update_tray_tooltip("일시 중지")
                    await asyncio.sleep(0.3)
                    continue

                track = await self._get_active_track()
                self._current_track = track

                if track is None:
                    if (
                        self._is_audio_mode
                        and self._audio_started_without_track
                        and self._audio_match is not None
                        and self.sync.lyrics
                    ):
                        sync_pos = max(0.0, self._audio_match.offset_sec + (time.monotonic() - self._audio_match.recognized_at_mono))
                        four_line = (
                            self.config.foreign_mode != "off"
                            and self.sync.detected_lang != "ko"
                            and self.sync.has_valid_translations
                        )
                        self._render_lyrics_at(sync_pos, four_line)
                    else:
                        if self._active_track_key or self._is_audio_mode:
                            self._reset_active_track_state()
                        elif not self._should_show_sample_lyrics():
                            self._clear_overlay_lyrics(four_line=False)
                        self._update_tray_tooltip("유튜브 재생 대기 중" if self.config.youtube_bridge_only else "")
                    await asyncio.sleep(0.1 if (self._is_audio_mode and self._audio_started_without_track) else 0.3)
                    continue

                if track.key != self._active_track_key:
                    self._active_track_key = track.key
                    self._active_lyric_song = None
                    self._reset_playback_modes()
                    self.sync.set_lyrics([])
                    self._clear_overlay_lyrics(four_line=False)
                    self._logger.info("[곡 감지] %s - %s (길이: %.1f초)", track.artist, track.title, track.duration)
                    disp_artist = f"{track.artist} - " if track.artist else ""
                    self._update_tray_tooltip(f"{disp_artist}{track.title}")
                    self._media_load_task = asyncio.create_task(self._load_media(track))

                # 초기 SMTC가 길이 0.0초로 왔다가 뒤늦게 실제 길이가 보고된 경우 2단계 모음집 재확인
                if (
                    not self._is_playlist_mode
                    and not self._late_playlist_checked
                    and track.duration >= self.FALLBACK_PLAYLIST_MIN_DURATION
                    and (self._audio_fallback_active or (not self.sync.lyrics and track.duration >= self.LONG_VIDEO_THRESHOLD))
                    and (self._media_load_task is None or self._media_load_task.done())
                ):
                    self._late_playlist_checked = True
                    self._pending_audio_fallback = False
                    self._logger.info("  -> 영상 길이 지연 감지(%.1f초): 모음집 챕터 재조회", track.duration)
                    self._media_load_task = asyncio.create_task(self._load_media(track, playlist_only=True))

                if (
                    self._pending_audio_fallback
                    and track.is_playing
                    and not self._is_recognizing
                    and (self._media_load_task is None or self._media_load_task.done())
                ):
                    self._pending_audio_fallback = False
                    asyncio.create_task(self._run_audio_recognition(self._active_track_key, manual=False))

                if self._is_playlist_mode and self._chapters:
                    self._switch_chapter_if_needed(track)
                    chap = self._chapters[self._active_chapter_idx]
                    sync_pos = max(0.0, track.position - chap.start_time)
                elif self._is_audio_mode or self._audio_fallback_active:
                    if self._last_audio_video_pos is not None:
                        jump = abs(track.position - self._last_audio_video_pos)
                        if jump > 12.0:
                            self.sync.set_lyrics([])
                            self.overlay.set_lyrics_text("", "")
                            self._audio_match = None
                            self._audio_retry_count = 0
                            self._audio_seek_recheck_at = time.monotonic() + 0.8
                    self._last_audio_video_pos = track.position

                    if self._audio_match is not None:
                        if self._audio_base_video_pos is not None:
                            sync_pos = self._audio_match.offset_sec + (track.position - self._audio_base_video_pos)
                        else:
                            sync_pos = self._audio_match.offset_sec + (time.monotonic() - self._audio_match.recognized_at_mono)

                        last_ts = self.sync._timestamps[-1] if self.sync._timestamps else 0.0
                        out_of_song = (sync_pos < -2.0) or (last_ts > 0 and sync_pos > last_ts + 8.0)
                        if out_of_song:
                            self.sync.set_lyrics([])
                            self.overlay.set_lyrics_text("", "")
                            self._audio_match = None
                            self._audio_retry_count = 0
                            self._audio_seek_recheck_at = time.monotonic() + 0.8
                            sync_pos = 0.0
                        else:
                            sync_pos = max(0.0, sync_pos)
                    else:
                        sync_pos = 0.0

                    if (
                        self._audio_seek_recheck_at > 0
                        and time.monotonic() >= self._audio_seek_recheck_at
                        and track.is_playing
                        and not self._is_recognizing
                    ):
                        self._audio_seek_recheck_at = 0.0
                        asyncio.create_task(
                            self._run_audio_recognition(self._active_track_key, manual=False, ignore_cooldown=True)
                        )
                else:
                    sync_pos = track.position

                four_line = (
                    bool(self.sync.lyrics)
                    and self.config.foreign_mode != "off"
                    and self.sync.detected_lang != "ko"
                    and self.sync.has_valid_translations
                )
                if track.is_playing and self.sync.lyrics:
                    self._previewing_settings = False
                    self._render_lyrics_at(sync_pos, four_line)
                elif not self._should_show_sample_lyrics():
                    self._clear_overlay_lyrics(four_line=four_line if self.sync.lyrics else False)

                await asyncio.sleep(0.05)
        finally:
            await self.shutdown()

    async def shutdown(self):
        self._cancel_background_tasks()
        await self.bridge.stop()
        await self.http_client.close()
        self.disk_cache.close()


def main():
    logger = setup_logging()
    instance_lock = SingleInstanceLock()
    if not instance_lock.acquire():
        logger.warning("Live-Lyric이 이미 실행 중입니다. 중복 실행을 종료합니다.")
        try:
            ctypes.windll.user32.MessageBoxW(
                None,
                "Live-Lyric이 이미 실행 중입니다.\n작업 표시줄 우하단 트레이 아이콘(♪)을 확인해 주세요.",
                "Live-Lyric",
                0x40,
            )
        except Exception:
            pass
        return

    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    loop = qasync.QEventLoop(app)
    asyncio.set_event_loop(loop)

    controller = LiveLyricApp(app)
    try:
        with loop:
            poll_task = loop.create_task(controller.poll_loop())
            loop.run_forever()
            if not poll_task.done():
                poll_task.cancel()
                loop.run_until_complete(asyncio.gather(poll_task, return_exceptions=True))
            else:
                loop.run_until_complete(controller.shutdown())
    finally:
        instance_lock.release()
