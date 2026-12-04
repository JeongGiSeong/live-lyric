import ctypes
import ctypes.wintypes
import logging
from typing import List

from PyQt6.QtCore import QAbstractNativeEventFilter


class GlobalHotkeyFilter(QAbstractNativeEventFilter):
    """Win32 네이티브 전역 단축키 필터 (충돌 감지 포함)."""

    WM_HOTKEY = 0x0312
    MOD_ALT = 0x0001
    MOD_CONTROL = 0x0002

    HOTKEY_SPECS = [
        (1, 0x4C, "Ctrl+Alt+L"),
        (2, 0xDB, "Ctrl+Alt+["),
        (3, 0xDD, "Ctrl+Alt+]"),
        (4, 0x48, "Ctrl+Alt+H"),
        (5, 0x51, "Ctrl+Alt+Q"),
        (6, 0x52, "Ctrl+Alt+R"),
        (7, 0x54, "Ctrl+Alt+T"),
    ]

    def __init__(self, callbacks: dict[int, callable]):
        super().__init__()
        self._logger = logging.getLogger("live_lyric.hotkeys")
        self._callbacks = callbacks
        self._registered_ids: List[int] = []
        self.failed_hotkeys: List[str] = []

    def register_all(self) -> List[str]:
        user32 = ctypes.windll.user32
        mods = self.MOD_CONTROL | self.MOD_ALT
        self.failed_hotkeys = []
        self._registered_ids = []

        for hk_id, vk, label in self.HOTKEY_SPECS:
            ok = user32.RegisterHotKey(None, hk_id, mods, vk)
            if ok:
                self._registered_ids.append(hk_id)
            else:
                self.failed_hotkeys.append(label)
                self._logger.warning("전역 단축키 등록 실패 (다른 프로그램과 충돌 가능): %s", label)
        return list(self.failed_hotkeys)

    def unregister_all(self):
        user32 = ctypes.windll.user32
        for hk_id in self._registered_ids:
            user32.UnregisterHotKey(None, hk_id)
        self._registered_ids.clear()

    def nativeEventFilter(self, eventType, message):
        if eventType == b"windows_generic_MSG":
            msg = ctypes.wintypes.MSG.from_address(int(message))
            if msg.message == self.WM_HOTKEY:
                cb = self._callbacks.get(msg.wParam)
                if cb:
                    cb()
                return True, 0
        return False, 0
