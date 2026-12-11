import asyncio
import logging
import re
import unicodedata
from typing import List, Optional, Tuple

import aiohttp
import yt_dlp

from .cache import DiskCache
from .http_client import HttpClientManager
from .models import ChapterTrack


class LyricsResolver:
    """1단계: 제목 정제 + LRCLIB 싱크 가사 조회 (메모리 + 디스크 캐시)."""

    API_URL = "https://lrclib.net/api/search"
    HEADERS = {"User-Agent": "LiveLyricOverlay/0.2 (Python/aiohttp)"}
    LRC_LINE_RE = re.compile(r"\[(\d{1,2}):(\d{2})(?:\.(\d{1,3}))?\]")

    # 유튜브/음원 제목 노이즈 제거용 정규식
    NOISE_PATTERNS = [
        r"\[.*?\]",
        r"\((?:official|mv|m/v|audio|video|lyrics|가사|live|ver\.?|feat\.?|ft\.?|hd|4k).*?\)",
        r"(?i)\b(?:official\s+music\s+video|official\s+video|official\s+audio|m/v|mv|lyrics|4k|hd)\b",
    ]

    def __init__(
        self,
        http_client: Optional[HttpClientManager] = None,
        disk_cache: Optional[DiskCache] = None,
    ):
        self._logger = logging.getLogger("live_lyric.lyrics")
        self._http_client = http_client
        self._disk_cache = disk_cache
        self._memory_cache: dict[str, List[Tuple[float, str]]] = {}

    def clean_metadata(self, title: str, artist: str) -> Tuple[str, str]:
        cleaned_title = title
        for pattern in self.NOISE_PATTERNS:
            cleaned_title = re.sub(pattern, "", cleaned_title, flags=re.IGNORECASE)
        cleaned_title = re.sub(r"\s+", " ", cleaned_title).strip(" -–—|")

        cleaned_artist = re.sub(r"\s*-\s*Topic$", "", artist, flags=re.IGNORECASE).strip()

        # 유튜브 등에서 "가수 - 곡명" 형태로 제목에 합쳐진 경우 분리
        if " - " in cleaned_title:
            parts = [p.strip() for p in cleaned_title.split(" - ", 1)]
            if len(parts) == 2 and parts[0] and parts[1]:
                cleaned_artist, cleaned_title = parts[0], parts[1]

        return cleaned_title, cleaned_artist

    @classmethod
    def parse_lrc(cls, lrc_text: str) -> List[Tuple[float, str]]:
        raw_entries: List[Tuple[float, str]] = []
        for raw_line in lrc_text.splitlines():
            matches = list(cls.LRC_LINE_RE.finditer(raw_line))
            if not matches:
                continue
            text = cls.LRC_LINE_RE.sub("", raw_line).strip()
            for m in matches:
                mins = int(m.group(1))
                secs = int(m.group(2))
                frac_str = m.group(3) or "0"
                frac = int(frac_str) / (10 ** len(frac_str))
                timestamp = mins * 60 + secs + frac
                raw_entries.append((timestamp, text))

        if not raw_entries:
            return []

        # 타임스탬프 순서를 유지하되, 같은 타임스탬프에 여러 줄(알송 스타일 LRC)이 묶여 있으면 그룹화
        raw_entries.sort(key=lambda x: x[0])
        groups: List[Tuple[float, List[str]]] = []
        for ts, txt in raw_entries:
            if groups and abs(groups[-1][0] - ts) < 1e-4:
                groups[-1][1].append(txt)
            else:
                groups.append((ts, [txt]))

        result: List[Tuple[float, str]] = []
        for idx, (ts, texts) in enumerate(groups):
            non_empty = [t for t in texts if t]
            if not non_empty:
                result.append((ts, ""))
                continue

            if len(non_empty) == 1:
                result.append((ts, non_empty[0]))
                continue

            # 같은 타임스탬프에 여러 줄이 있으면 다음 타임스탬프까지 균등 분할해 모든 줄을 표시
            if idx + 1 < len(groups):
                gap = max(0.5, groups[idx + 1][0] - ts)
            else:
                gap = 4.0 * len(non_empty)
            step = min(gap / len(non_empty), 4.5)
            for sub_i, line_txt in enumerate(non_empty):
                result.append((round(ts + sub_i * step, 3), line_txt))

        return result

    @staticmethod
    def _has_hangul(text: str) -> bool:
        return any("\uac00" <= ch <= "\ud7a3" for ch in (text or ""))

    @staticmethod
    def _lyrics_have_hangul(parsed: List[Tuple[float, str]]) -> bool:
        hangul_chars = 0
        for _, line in parsed:
            for ch in line:
                if "\uac00" <= ch <= "\ud7a3":
                    hangul_chars += 1
                    if hangul_chars >= 3:
                        return True
        return False

    @classmethod
    def _score_candidate(
        cls,
        parsed: List[Tuple[float, str]],
        item_dur,
        duration: float,
        idx: int,
    ) -> Tuple[int, float, int]:
        """후보 가사 정렬 키를 계산한다. 합리적 길이 오차 내에서는 한글 원문 가사를 로마자보다 우선한다."""
        has_ko = cls._lyrics_have_hangul(parsed)
        has_dur = duration > 0 and isinstance(item_dur, (int, float)) and item_dur > 0
        dur_diff = abs(float(item_dur) - duration) if has_dur else (10000.0 + idx)
        reasonable_dur = (duration <= 0) or (has_dur and dur_diff <= 15.0)

        if has_ko and reasonable_dur:
            tier = 0
        elif (not has_ko) and reasonable_dur:
            tier = 1
        elif has_ko:
            tier = 2
        else:
            tier = 3
        return (tier, dur_diff, idx)

    async def _query_candidates(
        self,
        session: aiohttp.ClientSession,
        queries: List[dict],
        duration: float,
        prefer_hangul: bool = False,
    ) -> List[Tuple[Tuple[int, float, int], List[Tuple[float, str]]]]:
        candidates: List[Tuple[Tuple[int, float, int], List[Tuple[float, str]]]] = []
        for params in queries:
            try:
                async with session.get(
                    self.API_URL,
                    params=params,
                    headers=self.HEADERS,
                    timeout=aiohttp.ClientTimeout(total=6),
                ) as resp:
                    if resp.status != 200:
                        continue
                    data = await resp.json()
                    found_exact_any = False
                    found_exact_ko = False
                    for idx, item in enumerate(data):
                        synced = item.get("syncedLyrics")
                        if not synced:
                            continue
                        parsed = self.parse_lrc(synced)
                        if not parsed:
                            continue
                        item_dur = item.get("duration")
                        score_key = self._score_candidate(parsed, item_dur, duration, idx)
                        tier, dur_diff, _ = score_key
                        is_exact = (duration <= 0) or (dur_diff <= 5.0)
                        if is_exact:
                            found_exact_any = True
                            if tier == 0:
                                found_exact_ko = True
                        candidates.append((score_key, parsed))
                    # 한글 곡은 한글 원문 정확 매칭을 찾았을 때만 조기 종료, 아니면 나머지 쿼리까지 탐색
                    if candidates:
                        if prefer_hangul:
                            if found_exact_ko:
                                break
                        elif duration <= 0 or found_exact_any:
                            break
            except Exception as e:
                self._logger.debug("LRCLIB 쿼리 실패(%s): %s", params, e)
                continue
        return candidates

    async def fetch_lyrics(self, title: str, artist: str, duration: float = 0.0) -> List[Tuple[float, str]]:
        cache_key = f"{artist.lower()}::{title.lower()}::{int(round(duration))}"
        prefer_hangul = self._has_hangul(title) or self._has_hangul(artist)

        if cache_key in self._memory_cache:
            return self._memory_cache[cache_key]

        cached_fallback: List[Tuple[float, str]] = []
        if self._disk_cache is not None:
            cached = self._disk_cache.get("lyrics", cache_key)
            if isinstance(cached, list) and cached:
                parsed_cached = [(float(ts), str(txt)) for ts, txt in cached]
                # 한글 곡인데 로마자 가사가 캐시돼 있으면 재조회해 한글 원문으로 교체 시도
                if prefer_hangul and not self._lyrics_have_hangul(parsed_cached):
                    cached_fallback = parsed_cached
                else:
                    self._memory_cache[cache_key] = parsed_cached
                    return parsed_cached

        c_title, c_artist = self.clean_metadata(title, artist)
        short_title = re.sub(r"\(.*?\)", "", c_title).strip()
        short_artist = re.sub(r"\(.*?\)", "", c_artist).strip()

        queries = []
        if c_artist:
            queries.append({"track_name": c_title, "artist_name": c_artist})
            queries.append({"q": f"{c_artist} {c_title}"})
        if short_artist and short_title and (short_artist != c_artist or short_title != c_title):
            queries.append({"q": f"{short_artist} {short_title}"})
        queries.append({"q": c_title})
        if short_title and short_title != c_title:
            queries.append({"q": short_title})

        if self._http_client is not None:
            session = self._http_client.get_session()
            candidates = await self._query_candidates(session, queries, duration, prefer_hangul=prefer_hangul)
        else:
            async with aiohttp.ClientSession(headers=self.HEADERS) as session:
                candidates = await self._query_candidates(session, queries, duration, prefer_hangul=prefer_hangul)

        parsed_best: List[Tuple[float, str]] = []
        if candidates:
            candidates.sort(key=lambda x: x[0])
            parsed_best = candidates[0][1]
        elif cached_fallback:
            parsed_best = cached_fallback

        self._memory_cache[cache_key] = parsed_best
        if parsed_best and self._disk_cache is not None:
            self._disk_cache.set("lyrics", cache_key, [[ts, txt] for ts, txt in parsed_best])
        return parsed_best


class PlaylistResolver:
    """2단계: yt-dlp 모음집 챕터/설명란 타임스탬프 파싱."""

    TIMESTAMP_RE = re.compile(r"[\[\(]?((?:\d{1,2}:)?\d{1,2}:\d{2})[\]\)]?")
    LEADING_INDEX_RE = re.compile(r"^\s*(?:#?\d{1,3}[\.\)\]]\s*|\[\d{1,3}\]\s*)")
    PLAYLIST_HINT_RE = re.compile(
        r"(?i)\b(?:playlist|mix|medley|compilation|ost)\b|플레이리스트|플리|모음집|모음|메들리|노동요|드라이브\s*(?:팝송|노래|음악)|[0-9]+\s*(?:시간|hours?|hr)"
    )

    def __init__(self, lyrics_resolver: LyricsResolver, disk_cache: Optional[DiskCache] = None):
        self._logger = logging.getLogger("live_lyric.playlist")
        self._lyrics_resolver = lyrics_resolver
        self._disk_cache = disk_cache
        self._cache: dict[str, List[ChapterTrack]] = {}

    @classmethod
    def looks_like_playlist(cls, title: str) -> bool:
        normalized = unicodedata.normalize("NFKC", title or "")
        return bool(cls.PLAYLIST_HINT_RE.search(normalized))

    @staticmethod
    def clean_search_query(text: str) -> str:
        """유니코드 장식 문자(NFKC) 정규화 및 이모지·구분자·특수기호 제거."""
        normalized = unicodedata.normalize("NFKC", text or "")
        cleaned = "".join(
            " " if unicodedata.category(ch).startswith(("S", "P", "C")) else ch
            for ch in normalized
        )
        return re.sub(r"\s+", " ", cleaned).strip()

    @staticmethod
    def _parse_hms(ts_str: str) -> float:
        parts = [int(p) for p in ts_str.split(":")]
        if len(parts) == 2:
            return parts[0] * 60.0 + parts[1]
        if len(parts) == 3:
            return parts[0] * 3600.0 + parts[1] * 60.0 + parts[2]
        return 0.0

    def _build_chapter_track(self, start: float, end: float, raw_title: str) -> ChapterTrack:
        c_title, c_artist = self._lyrics_resolver.clean_metadata(raw_title, "")
        return ChapterTrack(
            start_time=start,
            end_time=end,
            title=c_title or raw_title.strip(),
            artist=c_artist,
        )

    def parse_chapters(self, chapters: list, total_duration: float) -> List[ChapterTrack]:
        tracks: List[ChapterTrack] = []
        for idx, ch in enumerate(chapters):
            raw_title = (ch.get("title") or "").strip()
            start = float(ch.get("start_time") or 0.0)
            end = float(ch.get("end_time") or 0.0)
            if end <= start:
                if idx + 1 < len(chapters):
                    end = float(chapters[idx + 1].get("start_time") or start + 180.0)
                else:
                    end = total_duration if total_duration > start else start + 180.0
            if raw_title:
                tracks.append(self._build_chapter_track(start, end, raw_title))
        return tracks if len(tracks) >= 2 else []

    def parse_description_timestamps(self, description: str, total_duration: float) -> List[ChapterTrack]:
        if not description:
            return []

        raw_items: List[Tuple[float, str]] = []
        for line in description.splitlines():
            m = self.TIMESTAMP_RE.search(line)
            if not m:
                continue
            ts = self._parse_hms(m.group(1))
            before = line[:m.start()]
            after = line[m.end():]
            before_clean = self.LEADING_INDEX_RE.sub("", before).strip(" -–—|:")
            after_clean = after.strip(" -–—|:")
            label = after_clean if after_clean else before_clean
            label = self.LEADING_INDEX_RE.sub("", label).strip(" -–—|")
            if not label:
                continue
            if raw_items and ts < raw_items[-1][0]:
                continue
            if raw_items and abs(ts - raw_items[-1][0]) < 1.0:
                continue
            raw_items.append((ts, label))

        if len(raw_items) < 2:
            return []

        tracks: List[ChapterTrack] = []
        for idx, (start, label) in enumerate(raw_items):
            if idx + 1 < len(raw_items):
                end = raw_items[idx + 1][0]
            else:
                end = total_duration if total_duration > start else start + 240.0
            tracks.append(self._build_chapter_track(start, end, label))
        return tracks

    @staticmethod
    def _normalize_youtube_url(video_url: str) -> str:
        raw = (video_url or "").strip()
        if not raw:
            return ""
        m = re.search(r"(?:[?&]v=|youtu\.be/)([A-Za-z0-9_-]{11})", raw)
        if m:
            return f"https://www.youtube.com/watch?v={m.group(1)}"
        return ""

    @classmethod
    def _is_candidate_match(
        cls,
        query_title: str,
        query_artist: str,
        target_duration: float,
        cand_title: str,
        cand_duration,
    ) -> Tuple[bool, float]:
        """유튜브 검색 후보가 원본 영상의 길이·제목과 부합하는지 검증한다."""
        diff = 99999.0
        if target_duration > 0 and isinstance(cand_duration, (int, float)) and cand_duration > 0:
            diff = abs(float(cand_duration) - target_duration)
            max_allowed = max(60.0, target_duration * 0.20)
            if diff > max_allowed:
                return False, diff

        c_clean = cls.clean_search_query(cand_title or "").lower()
        q_raw = f"{query_artist} {query_title}".strip() if query_artist else query_title
        q_clean = cls.clean_search_query(q_raw).lower()
        t_clean = cls.clean_search_query(query_title).lower()

        if not c_clean or not q_clean:
            return False, diff

        if t_clean in c_clean or c_clean in q_clean:
            return True, diff

        q_tokens = [tok for tok in q_clean.split() if len(tok) >= 2]
        c_tokens = [tok for tok in c_clean.split() if len(tok) >= 2]
        if not q_tokens or not c_tokens:
            return False, diff

        matched = sum(1 for qt in q_tokens if any(qt in ct or ct in qt for ct in c_tokens))
        min_required = 1 if len(q_tokens) <= 2 else max(2, len(q_tokens) // 3)
        if matched < min_required:
            return False, diff

        return True, diff

    def _fetch_chapters_sync(
        self,
        title: str,
        artist: str,
        duration: float,
        video_url: str = "",
    ) -> List[ChapterTrack]:
        direct_url = self._normalize_youtube_url(video_url)
        target_url = direct_url

        if not target_url:
            raw_full = f"{artist} {title}".strip() if artist else title.strip()
            clean_full = self.clean_search_query(raw_full)
            clean_title = self.clean_search_query(title)
            queries: List[str] = []
            for q in (clean_full, clean_title, raw_full):
                if q and q not in queries:
                    queries.append(q)

            flat_opts = {
                "quiet": True,
                "no_warnings": True,
                "skip_download": True,
                "extract_flat": "in_playlist",
                "ignoreerrors": True,
            }
            entries = []
            for query in queries:
                try:
                    with yt_dlp.YoutubeDL(flat_opts) as ydl:
                        search_res = ydl.extract_info(f"ytsearch5:{query}", download=False)
                    entries = [e for e in (search_res or {}).get("entries", []) if e]
                    if entries:
                        break
                except Exception as e:
                    self._logger.debug("yt-dlp 검색 실패(%s): %s", query, e)

            if not entries:
                return []

            valid_scored = []
            for idx, entry in enumerate(entries):
                e_title = entry.get("title") or ""
                e_dur = entry.get("duration")
                ok, diff = self._is_candidate_match(title, artist, duration, e_title, e_dur)
                if ok:
                    score = diff if duration > 0 and isinstance(e_dur, (int, float)) and e_dur > 0 else 99999.0 + idx
                    valid_scored.append((score, entry))

            if not valid_scored:
                self._logger.debug("유튜브 검색 결과 중 길이/제목이 일치하는 모음집 후보 없음: %s", title)
                return []

            valid_scored.sort(key=lambda x: x[0])
            if duration <= 0 and self.looks_like_playlist(title):
                long_entries = [
                    entry for _, entry in valid_scored
                    if isinstance(entry.get("duration"), (int, float)) and float(entry["duration"]) >= 240.0
                ]
                best_entry = long_entries[0] if long_entries else valid_scored[0][1]
            else:
                best_entry = valid_scored[0][1]

            target_url = best_entry.get("url") or best_entry.get("id") or ""
            if not target_url:
                return []
            if not str(target_url).startswith("http"):
                target_url = f"https://www.youtube.com/watch?v={target_url}"

        detail_opts = {
            "quiet": True,
            "no_warnings": True,
            "skip_download": True,
            "ignoreerrors": True,
        }
        try:
            with yt_dlp.YoutubeDL(detail_opts) as ydl:
                info = ydl.extract_info(target_url, download=False)
        except Exception as e:
            self._logger.debug("yt-dlp 상세 조회 실패: %s", e)
            return []

        if not info:
            return []

        total_dur = float(info.get("duration") or duration or 0.0)
        if not direct_url:
            ok_detail, _ = self._is_candidate_match(
                title,
                artist,
                duration,
                info.get("title") or "",
                total_dur,
            )
            if not ok_detail:
                return []
        chapters = info.get("chapters") or []
        if chapters:
            parsed = self.parse_chapters(chapters, total_dur)
            if parsed:
                return parsed

        description = info.get("description") or ""
        return self.parse_description_timestamps(description, total_dur)

    async def fetch_chapters(
        self,
        title: str,
        artist: str,
        duration: float = 0.0,
        video_url: str = "",
    ) -> List[ChapterTrack]:
        direct_url = self._normalize_youtube_url(video_url)
        if direct_url:
            cache_key = f"url::{direct_url}"
        else:
            cache_key = f"{artist.lower()}::{title.lower()}::{int(round(duration))}"

        if cache_key in self._cache:
            return self._cache[cache_key]

        if self._disk_cache is not None:
            cached = self._disk_cache.get("chapters", cache_key)
            if isinstance(cached, list) and cached:
                restored = [
                    ChapterTrack(
                        start_time=float(item["start_time"]),
                        end_time=float(item["end_time"]),
                        title=str(item["title"]),
                        artist=str(item["artist"]),
                    )
                    for item in cached
                ]
                self._cache[cache_key] = restored
                return restored

        tracks = await asyncio.to_thread(self._fetch_chapters_sync, title, artist, duration, direct_url)
        self._cache[cache_key] = tracks
        if tracks and self._disk_cache is not None:
            serialized = [
                {
                    "start_time": t.start_time,
                    "end_time": t.end_time,
                    "title": t.title,
                    "artist": t.artist,
                }
                for t in tracks
            ]
            self._disk_cache.set("chapters", cache_key, serialized)
        return tracks
