import bisect
from typing import List, Optional, Tuple


class SyncEngine:
    """타임라인 대조 및 오프셋·번역 주석·긴 간주 숨김·스크롤 윈도우 관리."""

    INTERLUDE_HIDE_AFTER_SEC = 9.0
    INTERLUDE_MIN_GAP_SEC = 11.0
    NEXT_LINE_PREVIEW_SEC = 8.0
    OUTRO_HIDE_AFTER_SEC = 10.0

    def __init__(self):
        self.lyrics: List[Tuple[float, str]] = []
        self._timestamps: List[float] = []
        self.offset: float = 0.0  # 초 단위 (+면 가사가 빨리 나옴)
        self.detected_lang: str = "ko"
        self.translations: List[str] = []
        self.pronunciations: List[str] = []
        self.has_valid_translations: bool = False

    def set_lyrics(self, lyrics: List[Tuple[float, str]], initial_offset: float = 0.0):
        self.lyrics = lyrics
        self._timestamps = [ts for ts, _ in lyrics]
        self.offset = round(initial_offset, 2)
        self.detected_lang = "ko"
        self.translations = []
        self.pronunciations = []
        self.has_valid_translations = False

    def set_annotations(self, lang: str, translations: List[str], pronunciations: List[str]):
        self.detected_lang = lang
        self.translations = translations
        self.pronunciations = pronunciations
        self.has_valid_translations = any(t.strip() for t in translations)

    def adjust_offset(self, delta: float) -> float:
        self.offset = round(self.offset + delta, 2)
        return self.offset

    def _format_line_at(self, line_idx: int, use_foreign: bool, foreign_mode: str) -> Tuple[str, str]:
        if line_idx < 0 or line_idx >= len(self.lyrics):
            return "", ""
        orig = self.lyrics[line_idx][1]
        if not orig.strip() or not use_foreign:
            return orig, ""
        trans = self.translations[line_idx] if line_idx < len(self.translations) else ""
        pron = self.pronunciations[line_idx] if line_idx < len(self.pronunciations) else ""
        if foreign_mode == "auto" and self.detected_lang == "ja":
            return (pron or orig), trans
        return orig, trans

    def get_display_lines(self, position: float, foreign_mode: str = "auto") -> Tuple[str, str, str, str]:
        """(현재 메인, 현재 번역, 다음 메인, 다음 번역) 4줄 튜플 반환."""
        if not self.lyrics:
            return "", "", "", ""

        target = position + self.offset
        idx = bisect.bisect_right(self._timestamps, target) - 1
        use_foreign = foreign_mode != "off" and self.detected_lang != "ko" and self.has_valid_translations

        # 전주 구간: 첫 가사 시작 임박 시에만 다음 줄 예고 표시
        if idx < 0:
            if (self._timestamps[0] - target) > self.NEXT_LINE_PREVIEW_SEC:
                return "", "", "", ""
            nxt_main, nxt_sub = self._format_line_at(0, use_foreign, foreign_mode)
            return "", "", nxt_main, nxt_sub

        cur_ts = self._timestamps[idx]
        elapsed = target - cur_ts

        # 마지막 줄 이후 아웃트로 구간
        if idx == len(self.lyrics) - 1:
            if elapsed >= self.OUTRO_HIDE_AFTER_SEC:
                return "", "", "", ""
            cur_main, cur_sub = self._format_line_at(idx, use_foreign, foreign_mode)
            return cur_main, cur_sub, "", ""

        nxt_ts = self._timestamps[idx + 1]
        gap = nxt_ts - cur_ts
        remaining = nxt_ts - target

        # 긴 간주 구간: 일정 시간 후 직전 가사를 숨기고 다음 줄 임박 시 예고만 복원
        if gap >= self.INTERLUDE_MIN_GAP_SEC and elapsed >= self.INTERLUDE_HIDE_AFTER_SEC:
            if remaining <= self.NEXT_LINE_PREVIEW_SEC:
                nxt_main, nxt_sub = self._format_line_at(idx + 1, use_foreign, foreign_mode)
                return "", "", nxt_main, nxt_sub
            return "", "", "", ""

        cur_main, cur_sub = self._format_line_at(idx, use_foreign, foreign_mode)
        nxt_main, nxt_sub = self._format_line_at(idx + 1, use_foreign, foreign_mode)
        return cur_main, cur_sub, nxt_main, nxt_sub

    def get_scroll_window(
        self,
        position: float,
        foreign_mode: str = "auto",
        radius: int = 2,
    ) -> Optional[dict]:
        """스크롤 모드용 주변 가사 윈도우와 목표 중심 위치를 반환한다."""
        if not self.lyrics:
            return None

        target = position + self.offset
        idx = bisect.bisect_right(self._timestamps, target) - 1
        use_foreign = foreign_mode != "off" and self.detected_lang != "ko" and self.has_valid_translations

        interlude_preview = False
        if idx < 0:
            if (self._timestamps[0] - target) > self.NEXT_LINE_PREVIEW_SEC:
                return None
            focus_pos = -0.85
            anchor_idx = 0
            next_gap = 4.0
        elif idx == len(self.lyrics) - 1:
            elapsed = target - self._timestamps[idx]
            if elapsed >= self.OUTRO_HIDE_AFTER_SEC:
                return None
            focus_pos = float(idx)
            anchor_idx = idx
            next_gap = 4.0
        else:
            cur_ts = self._timestamps[idx]
            nxt_ts = self._timestamps[idx + 1]
            gap = nxt_ts - cur_ts
            elapsed = target - cur_ts
            remaining = nxt_ts - target

            if gap >= self.INTERLUDE_MIN_GAP_SEC and elapsed >= self.INTERLUDE_HIDE_AFTER_SEC:
                if remaining > self.NEXT_LINE_PREVIEW_SEC:
                    return None
                # 간주 끝 무렵: 지나간 가사는 숨긴 채 다음 가사만 아래에서 예고 표시
                focus_pos = float(idx) + 0.15
                anchor_idx = idx + 1
                interlude_preview = True
            else:
                focus_pos = float(idx)
                anchor_idx = idx
            next_gap = gap

        start_i = anchor_idx if interlude_preview else max(0, anchor_idx - radius - 1)
        end_i = min(len(self.lyrics), anchor_idx + radius + 2)
        items: List[Tuple[int, str, str]] = []
        for i in range(start_i, end_i):
            main_txt, sub_txt = self._format_line_at(i, use_foreign, foreign_mode)
            if main_txt.strip() or sub_txt.strip():
                items.append((i, main_txt, sub_txt))

        if not items:
            return None

        return {
            "focus_pos": focus_pos,
            "next_gap": next_gap,
            "items": items,
        }

    def get_current_and_next(self, position: float, foreign_mode: str = "auto") -> Tuple[str, str]:
        cur_main, cur_sub, nxt_main, _ = self.get_display_lines(position, foreign_mode)
        return cur_main, (cur_sub or nxt_main)
