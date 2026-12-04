from .audio import AudioRecognizer
from .cache import DiskCache
from .config import (
    DEFAULT_OVERLAY_STYLE,
    ConfigManager,
    dpapi_decrypt,
    dpapi_encrypt,
    get_app_data_dir,
    normalize_overlay_style,
    setup_logging,
)
from .controller import LiveLyricApp, SingleInstanceLock, main
from .hotkeys import GlobalHotkeyFilter
from .http_client import HttpClientManager
from .lyrics import LyricsResolver, PlaylistResolver
from .media import SMTCWatcher
from .models import AudioMatch, ChapterTrack, TrackInfo
from .overlay import (
    OutlinedLabel,
    OverlayWindow,
    ScrollingLyricCanvas,
    StatusBadge,
    compute_fitted_font_size,
    resolve_available_font,
)
from .settings_dialog import OverlaySettingsDialog
from .sync import SyncEngine
from .translator import LyricTranslator

__all__ = [
    "AudioMatch",
    "AudioRecognizer",
    "ChapterTrack",
    "ConfigManager",
    "DEFAULT_OVERLAY_STYLE",
    "DiskCache",
    "GlobalHotkeyFilter",
    "HttpClientManager",
    "LiveLyricApp",
    "LyricTranslator",
    "LyricsResolver",
    "OutlinedLabel",
    "OverlaySettingsDialog",
    "OverlayWindow",
    "PlaylistResolver",
    "SMTCWatcher",
    "ScrollingLyricCanvas",
    "SingleInstanceLock",
    "StatusBadge",
    "SyncEngine",
    "TrackInfo",
    "compute_fitted_font_size",
    "dpapi_decrypt",
    "dpapi_encrypt",
    "get_app_data_dir",
    "main",
    "normalize_overlay_style",
    "resolve_available_font",
    "setup_logging",
]
