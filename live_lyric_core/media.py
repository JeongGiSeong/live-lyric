import logging
import os
import re
import threading
from datetime import datetime, timedelta, timezone
from typing import Optional

from winrt.windows.media.control import (
    GlobalSystemMediaTransportControlsSessionManager as MediaManager,
    GlobalSystemMediaTransportControlsSessionPlaybackStatus as PlaybackStatus,
)

from .models import TrackInfo

_BROWSER_TOKENS = (
    "chrome",
    "msedge",
    "firefox",
    "whale",
    "brave",
    "opera",
    "vivaldi",
    "chromium",
    "arc",
    "iexplore",
    "308046b0af4a39cb",  # Firefox Windows AUMID
)

_MUSIC_TITLE_HINT_RE = re.compile(
    r"(?i)\b(?:playlist|mix|medley|ost|mv|m/v|lyrics|official|audio|music|live|cover|ver\.?)\b"
    r"|플레이리스트|플리|모음집|모음|메들리|노동요|노래|가사|뮤비|라이브|커버|팝송"
)


def is_browser_app(app_id: str) -> bool:
    """일반 웹 브라우저 세션인지 판별한다 (YouTube Music 등 PWA 프록시는 제외)."""
    raw = (app_id or "").strip()
    if not raw:
        return False
    if "\\" in raw or "/" in raw:
        raw = os.path.basename(raw.replace("/", "\\"))
    norm = raw.lower()
    if "proxy" in norm or "youtubemusic" in norm or "youtube music" in norm:
        return False
    stem = norm[:-4] if norm.endswith(".exe") else norm
    return any(tok == stem or tok in norm for tok in _BROWSER_TOKENS)


def should_ignore_browser_non_music(app_id: str, title: str, artist: str) -> bool:
    """일반 브라우저에서 아티스트(채널명)가 비어 있고 음악·플리 힌트도 없는 동영상은 무시한다."""
    if (artist or "").strip():
        return False
    if not is_browser_app(app_id):
        return False
    if _MUSIC_TITLE_HINT_RE.search(title or ""):
        return False
    return True


class SMTCWatcher:
    """Windows SMTC 연동 + 이벤트 기반 Seek 동기화 감시기."""

    def __init__(self):
        self._logger = logging.getLogger("live_lyric.media")
        self._manager = None
        self._lock = threading.Lock()
        self._bound_session = None
        self._bound_app_id: str = ""
        self._timeline_token = None
        self._playback_token = None

        self._last_track_key: str = ""
        self._base_pos: float = 0.0
        self._base_time_utc: datetime = datetime.now(timezone.utc)
        self._is_playing: bool = False
        self._playback_rate: float = 1.0
        self._duration: float = 0.0
        self._last_raw_pos: float = -1.0
        self._last_raw_updated: Optional[datetime] = None

    @staticmethod
    def _to_seconds(td) -> float:
        if td is None:
            return 0.0
        if hasattr(td, "total_seconds"):
            return td.total_seconds()
        if hasattr(td, "duration"):  # 구버전 winrt 100ns 단위 대응
            return td.duration / 10_000_000.0
        return 0.0

    @staticmethod
    def _to_utc_datetime(dt) -> Optional[datetime]:
        if dt is None:
            return None
        if isinstance(dt, datetime):
            if dt.tzinfo is None:
                return dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc)
        if hasattr(dt, "universal_time"):
            ut = dt.universal_time
            if ut <= 0:
                return None
            return datetime(1601, 1, 1, tzinfo=timezone.utc) + timedelta(microseconds=ut // 10)
        return None

    def _update_from_session(self, session, force_sync: bool = False):
        """세션의 타임라인과 재생 상태를 읽어 기준점(위치, 시각)을 갱신한다."""
        try:
            timeline = session.get_timeline_properties()
            playback_info = session.get_playback_info()
        except Exception:
            return

        now_utc = datetime.now(timezone.utc)
        raw_pos = max(0.0, self._to_seconds(timeline.position))
        start_sec = max(0.0, self._to_seconds(timeline.start_time))
        end_sec = max(0.0, self._to_seconds(timeline.end_time))
        duration = max(0.0, end_sec - start_sec) if end_sec > start_sec else end_sec

        is_playing = playback_info.playback_status == PlaybackStatus.PLAYING
        rate = getattr(playback_info, "playback_rate", None)
        playback_rate = float(rate) if isinstance(rate, (int, float)) and rate > 0 else 1.0

        updated_utc = self._to_utc_datetime(getattr(timeline, "last_updated_time", None))
        if updated_utc is not None:
            age = (now_utc - updated_utc).total_seconds()
            if age < -5.0 or age > 21600.0:
                updated_utc = None

        with self._lock:
            was_playing = self._is_playing
            self._is_playing = is_playing
            self._playback_rate = playback_rate
            if duration > 0:
                self._duration = duration

            # Chrome 유튜브 Seek/정지 시 실제 위치 직후 0.00s 스파이크가 따라오는 브라우저 버그 방어
            if raw_pos < 0.05 and self._base_pos > 3.0:
                return

            pos_changed = abs(raw_pos - self._last_raw_pos) > 0.05
            time_changed = updated_utc != self._last_raw_updated

            if force_sync or pos_changed or time_changed:
                self._last_raw_pos = raw_pos
                self._last_raw_updated = updated_utc
                self._base_pos = raw_pos
                # 일시정지->재생 전환 시 과거 last_updated_time이 남아있으면 현재 시각으로 기준 보정
                if is_playing and not was_playing and not time_changed:
                    self._base_time_utc = now_utc
                elif is_playing and updated_utc is not None:
                    self._base_time_utc = updated_utc
                else:
                    self._base_time_utc = now_utc
            elif is_playing and not was_playing:
                # 정지 상태에서 재생 재개 시 현재까지 보간 위치에서 이어서 재생
                self._base_time_utc = now_utc
            elif not is_playing:
                self._base_pos = raw_pos
                self._base_time_utc = now_utc

    def _on_timeline_changed(self, sender, args):
        self._update_from_session(sender, force_sync=True)

    def _on_playback_changed(self, sender, args):
        self._update_from_session(sender, force_sync=False)

    def _bind_session(self, session):
        app_id = ""
        if session is not None:
            try:
                app_id = session.source_app_user_model_id or ""
            except Exception:
                app_id = ""

        if session is not None and self._bound_session is not None and app_id == self._bound_app_id:
            return

        if self._bound_session is not None:
            try:
                if self._timeline_token is not None:
                    self._bound_session.remove_timeline_properties_changed(self._timeline_token)
                if self._playback_token is not None:
                    self._bound_session.remove_playback_info_changed(self._playback_token)
            except Exception:
                pass
            self._timeline_token = None
            self._playback_token = None

        self._bound_session = session
        self._bound_app_id = app_id
        if session is not None:
            try:
                self._timeline_token = session.add_timeline_properties_changed(self._on_timeline_changed)
                self._playback_token = session.add_playback_info_changed(self._on_playback_changed)
            except Exception:
                pass

    async def get_current_track(self) -> Optional[TrackInfo]:
        try:
            if self._manager is None:
                self._manager = await MediaManager.request_async()

            session = self._manager.get_current_session()
            if session is None:
                self._bind_session(None)
                return None

            try:
                app_id = session.source_app_user_model_id or ""
            except Exception:
                app_id = ""

            media_props = await session.try_get_media_properties_async()
            title = (media_props.title or "").strip()
            artist = (media_props.artist or "").strip()
            if not title:
                return None

            if should_ignore_browser_non_music(app_id, title, artist):
                self._bind_session(None)
                return None

            self._bind_session(session)

            current_key = f"{artist.lower()}::{title.lower()}"
            track_changed = current_key != self._last_track_key
            if track_changed:
                with self._lock:
                    self._last_track_key = current_key
                    self._last_raw_pos = -1.0
                    self._last_raw_updated = None
                    self._base_pos = 0.0
                    self._duration = 0.0

            # 이벤트 누락 보완을 위해 폴링 시에도 최신 타임라인 확인
            self._update_from_session(session, force_sync=track_changed)

            now_utc = datetime.now(timezone.utc)
            with self._lock:
                if self._is_playing:
                    elapsed = max(0.0, (now_utc - self._base_time_utc).total_seconds())
                    estimated_pos = self._base_pos + elapsed * self._playback_rate
                else:
                    estimated_pos = self._base_pos
                is_playing = self._is_playing
                duration = self._duration

            return TrackInfo(
                title=title,
                artist=artist,
                position=max(0.0, estimated_pos),
                is_playing=is_playing,
                duration=duration,
            )
        except Exception as e:
            self._logger.debug("SMTC 조회 실패: %s", e)
            return None
