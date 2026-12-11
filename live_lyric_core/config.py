import base64
import ctypes
import ctypes.wintypes
import json
import logging
import os
import sys
from logging.handlers import RotatingFileHandler
from typing import Optional


class _DATA_BLOB(ctypes.Structure):
    _fields_ = [
        ("cbData", ctypes.wintypes.DWORD),
        ("pbData", ctypes.POINTER(ctypes.c_ubyte)),
    ]


def get_app_data_dir() -> str:
    """사용자 설정·캐시·로그를 저장할 %APPDATA%\\LiveLyric 경로를 반환한다."""
    appdata = os.environ.get("APPDATA") or os.path.join(os.path.expanduser("~"), "AppData", "Roaming")
    target = os.path.join(appdata, "LiveLyric")
    try:
        os.makedirs(target, exist_ok=True)
        return target
    except Exception:
        # 권한 제한 환경에서는 프로젝트 루트로 안전하게 폴백
        fallback = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        os.makedirs(fallback, exist_ok=True)
        return fallback


def get_log_file_path(log_dir: Optional[str] = None) -> str:
    base = log_dir or get_app_data_dir()
    return os.path.join(base, "live_lyric.log")


def setup_logging(log_dir: Optional[str] = None) -> logging.Logger:
    """콘솔과 회전 파일 핸들러를 동시에 설정한다."""
    logger = logging.getLogger("live_lyric")
    if logger.handlers:
        return logger

    logger.setLevel(logging.INFO)
    formatter = logging.Formatter(
        fmt="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    stream_handler = logging.StreamHandler()
    stream_handler.setFormatter(formatter)
    logger.addHandler(stream_handler)

    try:
        base = log_dir or get_app_data_dir()
        os.makedirs(base, exist_ok=True)
        log_path = os.path.join(base, "live_lyric.log")
        file_handler = RotatingFileHandler(
            log_path,
            maxBytes=2 * 1024 * 1024,
            backupCount=3,
            encoding="utf-8",
        )
        file_handler.setFormatter(formatter)
        logger.addHandler(file_handler)
    except Exception:
        pass

    return logger


def dpapi_encrypt(plain_text: str) -> str:
    """Windows DPAPI로 문자열을 현재 사용자 계정 전용 암호문(Base64)으로 보호한다."""
    if not plain_text:
        return ""
    raw = plain_text.encode("utf-8")
    buf = (ctypes.c_ubyte * len(raw)).from_buffer_copy(raw)
    blob_in = _DATA_BLOB(len(raw), buf)
    blob_out = _DATA_BLOB()

    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    if not crypt32.CryptProtectData(
        ctypes.byref(blob_in),
        "LiveLyricAPIKey",
        None,
        None,
        None,
        0,
        ctypes.byref(blob_out),
    ):
        raise OSError("CryptProtectData failed")

    try:
        encrypted = ctypes.string_at(blob_out.pbData, blob_out.cbData)
        return base64.b64encode(encrypted).decode("ascii")
    finally:
        kernel32.LocalFree(blob_out.pbData)


def dpapi_decrypt(cipher_b64: str) -> str:
    """Windows DPAPI 암호문(Base64)을 복호화한다."""
    if not cipher_b64:
        return ""
    raw = base64.b64decode(cipher_b64.encode("ascii"))
    buf = (ctypes.c_ubyte * len(raw)).from_buffer_copy(raw)
    blob_in = _DATA_BLOB(len(raw), buf)
    blob_out = _DATA_BLOB()

    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    if not crypt32.CryptUnprotectData(
        ctypes.byref(blob_in),
        None,
        None,
        None,
        None,
        0,
        ctypes.byref(blob_out),
    ):
        raise OSError("CryptUnprotectData failed")

    try:
        decrypted = ctypes.string_at(blob_out.pbData, blob_out.cbData)
        return decrypted.decode("utf-8")
    finally:
        kernel32.LocalFree(blob_out.pbData)


DEFAULT_OVERLAY_STYLE = {
    "display_style": "scroll",  # "simple" | "scroll"
    "font_family": "Noto Sans KR",
    "current_font_size": 21,
    "next_font_size": 14,
    "current_color": "#FFFFFF",
    "sub_color": "#B8E8FF",
    "next_color": "#DCDCDC",
    "next_alpha": 175,
    "outline_width": 4.0,
    "overlay_width": 1100,
    "bg_box_enabled": False,
    "bg_box_alpha": 140,
    "auto_shrink": True,
}


def _clamp_int(val, default: int, lo: int, hi: int) -> int:
    try:
        return max(lo, min(hi, int(val)))
    except Exception:
        return default


def _clamp_float(val, default: float, lo: float, hi: float) -> float:
    try:
        return round(max(lo, min(hi, float(val))), 2)
    except Exception:
        return default


def _normalize_hex_color(val, default: str) -> str:
    if isinstance(val, str):
        s = val.strip()
        if len(s) == 7 and s.startswith("#"):
            try:
                int(s[1:], 16)
                return s.upper()
            except ValueError:
                pass
    return default


def normalize_overlay_style(raw: Optional[dict]) -> dict:
    """오버레이 스타일 설정값을 검증하고 안전 범위로 정규화한다."""
    src = raw if isinstance(raw, dict) else {}
    display_style = src.get("display_style")
    if display_style not in ("simple", "scroll"):
        display_style = DEFAULT_OVERLAY_STYLE["display_style"]
    font_family = str(src.get("font_family") or DEFAULT_OVERLAY_STYLE["font_family"]).strip()
    if not font_family:
        font_family = DEFAULT_OVERLAY_STYLE["font_family"]

    return {
        "display_style": display_style,
        "font_family": font_family,
        "current_font_size": _clamp_int(src.get("current_font_size"), DEFAULT_OVERLAY_STYLE["current_font_size"], 12, 44),
        "next_font_size": _clamp_int(src.get("next_font_size"), DEFAULT_OVERLAY_STYLE["next_font_size"], 10, 32),
        "current_color": _normalize_hex_color(src.get("current_color"), DEFAULT_OVERLAY_STYLE["current_color"]),
        "sub_color": _normalize_hex_color(src.get("sub_color"), DEFAULT_OVERLAY_STYLE["sub_color"]),
        "next_color": _normalize_hex_color(src.get("next_color"), DEFAULT_OVERLAY_STYLE["next_color"]),
        "next_alpha": _clamp_int(src.get("next_alpha"), DEFAULT_OVERLAY_STYLE["next_alpha"], 60, 255),
        "outline_width": _clamp_float(src.get("outline_width"), DEFAULT_OVERLAY_STYLE["outline_width"], 0.0, 8.0),
        "overlay_width": _clamp_int(src.get("overlay_width"), DEFAULT_OVERLAY_STYLE["overlay_width"], 600, 2200),
        "bg_box_enabled": bool(src.get("bg_box_enabled", DEFAULT_OVERLAY_STYLE["bg_box_enabled"])),
        "bg_box_alpha": _clamp_int(src.get("bg_box_alpha"), DEFAULT_OVERLAY_STYLE["bg_box_alpha"], 30, 230),
        "auto_shrink": bool(src.get("auto_shrink", DEFAULT_OVERLAY_STYLE["auto_shrink"])),
    }


class ConfigManager:
    """오버레이 위치, 스타일, 곡별 싱크 오프셋, DPAPI 암호화 API 키를 영구 저장한다."""

    def __init__(self, path: Optional[str] = None, legacy_path: Optional[str] = None):
        self._logger = logging.getLogger("live_lyric.config")
        if path is None:
            self.path = os.path.join(get_app_data_dir(), "config.json")
            if getattr(sys, "frozen", False):
                project_root = os.path.dirname(os.path.abspath(sys.executable))
            else:
                project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            self._legacy_path = legacy_path or os.path.join(project_root, "config.json")
        else:
            self.path = path
            self._legacy_path = legacy_path

        self.window_x: Optional[int] = None
        self.window_y: Optional[int] = None
        self.foreign_mode: str = "auto"  # "auto" | "orig_trans" | "off"
        self.gemini_api_key: str = ""
        self.gemini_model: str = "gemini-3.1-flash-lite"
        self.song_offsets: dict[str, float] = {}
        self.overlay_style: dict = dict(DEFAULT_OVERLAY_STYLE)
        self.youtube_bridge_only: bool = False
        self.detection_paused: bool = False
        self.is_first_run: bool = False
        self.load()

    @staticmethod
    def _song_key(title: str, artist: str) -> str:
        return f"{artist.strip().lower()}::{title.strip().lower()}"

    def _migrate_from_legacy_if_needed(self) -> bool:
        if os.path.exists(self.path) or not self._legacy_path:
            return False
        if os.path.abspath(self._legacy_path) == os.path.abspath(self.path):
            return False
        if not os.path.exists(self._legacy_path):
            return False

        try:
            with open(self._legacy_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            self._apply_dict(data)
            self.save()
            # 프로젝트 루트 config.json에 평문 API 키가 남아있으면 제거해 노출 위험 차단
            if isinstance(data, dict) and data.get("gemini_api_key"):
                sanitized = dict(data)
                sanitized.pop("gemini_api_key", None)
                with open(self._legacy_path, "w", encoding="utf-8") as f:
                    json.dump(sanitized, f, ensure_ascii=False, indent=2)
            self._logger.info("기존 설정을 %s 로 마이그레이션했습니다.", self.path)
            return True
        except Exception as e:
            self._logger.warning("기존 설정 마이그레이션 실패: %s", e)
            return False

    def _apply_dict(self, data: dict) -> bool:
        """딕셔너리에서 설정을 읽고, 평문 키가 발견되면 True를 반환한다."""
        needs_resave = False
        wx = data.get("window_x")
        wy = data.get("window_y")
        if isinstance(wx, int) and isinstance(wy, int):
            self.window_x, self.window_y = wx, wy

        f_mode = data.get("foreign_mode")
        if f_mode in ("auto", "orig_trans", "off"):
            self.foreign_mode = f_mode

        enc_key = data.get("gemini_api_key_dpapi")
        plain_key = data.get("gemini_api_key")
        if isinstance(enc_key, str) and enc_key.strip():
            try:
                self.gemini_api_key = dpapi_decrypt(enc_key.strip()).strip()
            except Exception as e:
                self._logger.warning("DPAPI API 키 복호화 실패: %s", e)
                self.gemini_api_key = ""
        elif isinstance(plain_key, str) and plain_key.strip():
            # 기존 평문 키를 메모리로 읽은 뒤 DPAPI 암호화 저장으로 자동 전환
            self.gemini_api_key = plain_key.strip()
            needs_resave = True

        g_model = data.get("gemini_model")
        if isinstance(g_model, str) and g_model.strip():
            self.gemini_model = g_model.strip()

        offsets = data.get("song_offsets")
        if isinstance(offsets, dict):
            self.song_offsets = {
                str(k): round(float(v), 2)
                for k, v in offsets.items()
                if isinstance(v, (int, float))
            }

        style = data.get("overlay_style")
        if isinstance(style, dict):
            self.overlay_style = normalize_overlay_style(style)

        if isinstance(data.get("youtube_bridge_only"), bool):
            self.youtube_bridge_only = data["youtube_bridge_only"]
        if isinstance(data.get("detection_paused"), bool):
            self.detection_paused = data["detection_paused"]
        return needs_resave

    def load(self):
        if self._migrate_from_legacy_if_needed():
            return
        if not os.path.exists(self.path):
            self.is_first_run = True
            return
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict) and self._apply_dict(data):
                self.save()
        except Exception as e:
            self._logger.warning("설정 로드 실패: %s", e)

    def save(self):
        enc_key = ""
        if self.gemini_api_key:
            try:
                enc_key = dpapi_encrypt(self.gemini_api_key)
            except Exception as e:
                self._logger.warning("DPAPI 암호화 실패로 API 키 저장 생략: %s", e)

        payload = {
            "window_x": self.window_x,
            "window_y": self.window_y,
            "foreign_mode": self.foreign_mode,
            "gemini_api_key_dpapi": enc_key,
            "gemini_model": self.gemini_model,
            "song_offsets": self.song_offsets,
            "overlay_style": self.overlay_style,
            "youtube_bridge_only": self.youtube_bridge_only,
            "detection_paused": self.detection_paused,
        }
        try:
            parent = os.path.dirname(os.path.abspath(self.path))
            if parent:
                os.makedirs(parent, exist_ok=True)
            with open(self.path, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)
        except Exception as e:
            self._logger.warning("설정 저장 실패: %s", e)

    def set_window_pos(self, x: int, y: int):
        self.window_x = int(x)
        self.window_y = int(y)
        self.save()

    def clear_window_pos(self):
        self.window_x = None
        self.window_y = None
        self.save()

    def set_foreign_mode(self, mode: str):
        if mode in ("auto", "orig_trans", "off"):
            self.foreign_mode = mode
            self.save()

    def set_gemini_api_key(self, api_key: str):
        self.gemini_api_key = api_key.strip()
        self.save()

    def set_gemini_model(self, model: str):
        if model.strip():
            self.gemini_model = model.strip()
            self.save()

    def get_song_offset(self, title: str, artist: str) -> float:
        return self.song_offsets.get(self._song_key(title, artist), 0.0)

    def set_song_offset(self, title: str, artist: str, offset: float):
        key = self._song_key(title, artist)
        rounded = round(offset, 2)
        if abs(rounded) < 1e-6:
            self.song_offsets.pop(key, None)
        else:
            self.song_offsets[key] = rounded
        self.save()

    def set_overlay_style(self, style: dict):
        self.overlay_style = normalize_overlay_style(style)
        self.save()

    def reset_overlay_style(self):
        self.overlay_style = dict(DEFAULT_OVERLAY_STYLE)
        self.save()

    def set_youtube_bridge_only(self, enabled: bool):
        self.youtube_bridge_only = bool(enabled)
        self.save()

    def set_detection_paused(self, paused: bool):
        self.detection_paused = bool(paused)
        self.save()
