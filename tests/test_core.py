import json
import os
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtWidgets import QApplication

from live_lyric_core.audio import AudioRecognizer
from live_lyric_core.bridge import YouTubeBridgeServer
from live_lyric_core.cache import DiskCache
from live_lyric_core.config import (
    DEFAULT_OVERLAY_STYLE,
    ConfigManager,
    dpapi_decrypt,
    dpapi_encrypt,
    normalize_overlay_style,
)
from live_lyric_core.controller import SingleInstanceLock
from live_lyric_core.http_client import HttpClientManager
from live_lyric_core.log_dialog import LogViewerDialog
from live_lyric_core.lyrics import LyricsResolver, PlaylistResolver
from live_lyric_core.media import is_browser_app, should_ignore_browser_non_music
from live_lyric_core.overlay import OverlayWindow, compute_fitted_font_size, resolve_available_font
from live_lyric_core.settings_dialog import OverlaySettingsDialog
from live_lyric_core.sync import SyncEngine
from live_lyric_core.translator import LyricTranslator


def _run_coro_sync(coro):
    """소켓을 생성하는 asyncio 이벤트 루프 없이 단순 await 없는/모킹된 코루틴을 실행한다."""
    try:
        coro.send(None)
    except StopIteration as exc:
        return exc.value
    raise AssertionError("테스트 코루틴이 완료되지 않고 중단되었습니다.")


class TestConfigAndSecurity(unittest.TestCase):
    def test_dpapi_roundtrip(self):
        secret = "AIzaSyTestSecretKey12345"
        enc = dpapi_encrypt(secret)
        self.assertTrue(enc)
        self.assertNotIn(secret, enc)
        self.assertEqual(dpapi_decrypt(enc), secret)

    def test_legacy_migration_removes_plaintext_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            legacy_path = os.path.join(tmp, "legacy_config.json")
            new_path = os.path.join(tmp, "appdata", "config.json")
            with open(legacy_path, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "window_x": 100,
                        "window_y": 200,
                        "foreign_mode": "orig_trans",
                        "gemini_api_key": "plain-secret-key",
                        "gemini_model": "gemini-3.8-flash",
                        "song_offsets": {"artist::song": 0.6},
                    },
                    f,
                )

            cfg = ConfigManager(path=new_path, legacy_path=legacy_path)
            self.assertEqual(cfg.window_x, 100)
            self.assertEqual(cfg.window_y, 200)
            self.assertEqual(cfg.foreign_mode, "orig_trans")
            self.assertEqual(cfg.gemini_api_key, "plain-secret-key")
            self.assertEqual(cfg.get_song_offset("song", "artist"), 0.6)

            with open(new_path, "r", encoding="utf-8") as f:
                saved = json.load(f)
            self.assertNotIn("gemini_api_key", saved)
            self.assertTrue(saved.get("gemini_api_key_dpapi"))

            with open(legacy_path, "r", encoding="utf-8") as f:
                sanitized_legacy = json.load(f)
            self.assertNotIn("gemini_api_key", sanitized_legacy)

            cfg2 = ConfigManager(path=new_path)
            self.assertEqual(cfg2.gemini_api_key, "plain-secret-key")

    def test_overlay_style_normalization_and_persistence(self):
        normalized = normalize_overlay_style({
            "current_font_size": 999,
            "next_font_size": 2,
            "current_color": "invalid",
            "sub_color": "#112233",
            "outline_width": -3,
            "overlay_width": 5000,
            "bg_box_enabled": True,
            "bg_box_alpha": 10,
            "auto_shrink": False,
        })
        self.assertEqual(normalized["current_font_size"], 44)
        self.assertEqual(normalized["next_font_size"], 10)
        self.assertEqual(normalized["current_color"], DEFAULT_OVERLAY_STYLE["current_color"])
        self.assertEqual(normalized["sub_color"], "#112233")
        self.assertEqual(normalized["outline_width"], 0.0)
        self.assertEqual(normalized["overlay_width"], 2200)
        self.assertTrue(normalized["bg_box_enabled"])
        self.assertEqual(normalized["bg_box_alpha"], 30)
        self.assertFalse(normalized["auto_shrink"])

        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "config.json")
            cfg = ConfigManager(path=path)
            cfg.set_overlay_style(normalized)
            cfg2 = ConfigManager(path=path)
            self.assertEqual(cfg2.overlay_style["sub_color"], "#112233")
            self.assertTrue(cfg2.overlay_style["bg_box_enabled"])
            cfg2.reset_overlay_style()
            self.assertEqual(cfg2.overlay_style, DEFAULT_OVERLAY_STYLE)

    def test_first_run_flag_detection(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "config.json")
            cfg = ConfigManager(path=path)
            self.assertTrue(cfg.is_first_run)
            cfg.save()
            cfg2 = ConfigManager(path=path)
            self.assertFalse(cfg2.is_first_run)

    def test_bridge_and_pause_flags_persistence(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "config.json")
            cfg = ConfigManager(path=path)
            self.assertFalse(cfg.youtube_bridge_only)
            self.assertFalse(cfg.detection_paused)
            cfg.set_youtube_bridge_only(True)
            cfg.set_detection_paused(True)

            cfg2 = ConfigManager(path=path)
            self.assertTrue(cfg2.youtube_bridge_only)
            self.assertTrue(cfg2.detection_paused)


class TestYouTubeBridge(unittest.TestCase):
    def test_multi_tab_priority_interpolation_and_expiry(self):
        bridge = YouTubeBridgeServer()
        bridge.update_from_payload(
            {
                "tab_id": "tab_paused",
                "url": "https://www.youtube.com/watch?v=aaaaaaaaaaa",
                "title": "일시정지 영상",
                "artist": "채널A",
                "position": 50.0,
                "duration": 300.0,
                "is_playing": False,
            },
            now_mono=100.0,
        )
        bridge.update_from_payload(
            {
                "tab_id": "tab_playing",
                "url": "https://www.youtube.com/watch?v=bbbbbbbbbbb",
                "title": "재생 중 노래",
                "artist": "채널B",
                "position": 10.0,
                "duration": 200.0,
                "is_playing": True,
                "playback_rate": 1.0,
            },
            now_mono=100.0,
        )

        # 재생 중인 탭이 우선 선택되고 2.5초 경과분만큼 보간되어야 함
        track = bridge.get_current_track(now_mono=102.5)
        self.assertIsNotNone(track)
        self.assertEqual(track.title, "재생 중 노래")
        self.assertEqual(track.video_url, "https://www.youtube.com/watch?v=bbbbbbbbbbb")
        self.assertAlmostEqual(track.position, 12.5, places=2)

        # 재생 탭 종료 시 남은 일시정지 탭으로 전환
        bridge.update_from_payload({"tab_id": "tab_playing", "closed": True}, now_mono=103.0)
        track2 = bridge.get_current_track(now_mono=103.0)
        self.assertIsNotNone(track2)
        self.assertEqual(track2.title, "일시정지 영상")
        self.assertFalse(track2.is_playing)

        # 만료 시간(3.5초) 초과 시 즉시 None 반환
        self.assertIsNone(bridge.get_current_track(now_mono=104.0))

    def test_embedded_userscript_and_browser_non_music_filter(self):
        bridge = YouTubeBridgeServer(host="127.0.0.1", port=27272)
        code = bridge.get_userscript_code()
        self.assertIn("// ==UserScript==", code)
        self.assertIn("http://127.0.0.1:27272/media", code)
        self.assertEqual(bridge.install_url, "http://127.0.0.1:27272/live_lyric_youtube.user.js")
        self.assertEqual(bridge.install_page_url, "http://127.0.0.1:27272/install")
        html = bridge.get_install_page_html()
        self.assertIn("http://127.0.0.1:27272/live_lyric_youtube.user.js", html)
        self.assertIn("Violentmonkey", html)

        # 일반 브라우저의 아티스트 없는 드라마/다시보기 영상은 무시
        self.assertTrue(is_browser_app("firefox.exe"))
        self.assertFalse(is_browser_app("Spotify.exe"))
        self.assertTrue(should_ignore_browser_non_music("firefox.exe", "메리 베리 러브 다시보기 - 후후티비", ""))
        # 채널명(아티스트)이 있으면 허용
        self.assertFalse(should_ignore_browser_non_music("firefox.exe", "[Playlist] 3초만 들어도 알걸", "차가운 국물"))
        # 아티스트가 비어 있어도 음악/플리 힌트가 있으면 예외 허용
        self.assertFalse(should_ignore_browser_non_music("firefox.exe", "[Playlist] 드라이브 노래 모음", ""))
        # 음악 전용 앱은 아티스트가 비어 있어도 무시하지 않음
        self.assertFalse(should_ignore_browser_non_music("Spotify.exe", "Unknown Track", ""))


class TestDiskCache(unittest.TestCase):
    def test_set_get_and_ttl_expiry(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, "cache.sqlite3")
            cache = DiskCache(db_path=db_path)
            try:
                cache.set("lyrics", "k1", [[1.0, "첫 줄"], [3.5, "둘째 줄"]])
                loaded = cache.get("lyrics", "k1")
                self.assertEqual(loaded, [[1.0, "첫 줄"], [3.5, "둘째 줄"]])

                with patch("live_lyric_core.cache.time.time", return_value=10**12):
                    self.assertIsNone(cache.get("lyrics", "k1", ttl_sec=60))
            finally:
                cache.close()


class TestLyricsAndPlaylist(unittest.TestCase):
    def test_clean_metadata_and_parse_lrc_alsong_style(self):
        resolver = LyricsResolver()
        title, artist = resolver.clean_metadata(
            "IU - Blueming [Official MV] (4K)",
            "IU - Topic",
        )
        self.assertEqual(title, "Blueming")
        self.assertEqual(artist, "IU")

        lrc = "[00:10.00]첫째 줄\n[00:10.00]둘째 줄\n[00:16.00]셋째 줄\n"
        parsed = resolver.parse_lrc(lrc)
        self.assertEqual(len(parsed), 3)
        self.assertEqual(parsed[0], (10.0, "첫째 줄"))
        self.assertEqual(parsed[1][1], "둘째 줄")
        self.assertGreater(parsed[1][0], 10.0)
        self.assertLess(parsed[1][0], 16.0)
        self.assertEqual(parsed[2], (16.0, "셋째 줄"))

    def test_parse_description_timestamps(self):
        resolver = LyricsResolver()
        pl = PlaylistResolver(resolver)
        desc = (
            "01. 00:00 IU - Palette\n"
            "02. 03:37 Crush - Beautiful\n"
            "03. 07:15 Charlie Puth - Dangerously\n"
        )
        tracks = pl.parse_description_timestamps(desc, total_duration=600.0)
        self.assertEqual(len(tracks), 3)
        self.assertEqual((tracks[0].artist, tracks[0].title, tracks[0].start_time, tracks[0].end_time), ("IU", "Palette", 0.0, 217.0))
        self.assertEqual((tracks[2].artist, tracks[2].title, tracks[2].end_time), ("Charlie Puth", "Dangerously", 600.0))

    def test_playlist_hint_and_search_query_cleaning(self):
        self.assertTrue(PlaylistResolver.looks_like_playlist("Playlist 🌃 일단 틀어봐 | 드라이브 팝송 · 야경플리"))
        self.assertTrue(PlaylistResolver.looks_like_playlist("감성 힙합 플레이리스트 모음"))
        self.assertTrue(PlaylistResolver.looks_like_playlist("𝐏𝐋𝐀𝐘𝐋𝐈𝐒𝐓 작업이고 뭐고 무조건 극락 가는 팝송 🎧🔥"))
        self.assertFalse(PlaylistResolver.looks_like_playlist("IU - Blueming"))
        cleaned = PlaylistResolver.clean_search_query("터닝포인트뮤직 Playlist 🌃 일단 틀어봐, 창밖이 뉴욕이니까 ✌ | 드라이브 팝송 · 야경플리")
        self.assertEqual(cleaned, "터닝포인트뮤직 Playlist 일단 틀어봐 창밖이 뉴욕이니까 드라이브 팝송 야경플리")
        cleaned_fancy = PlaylistResolver.clean_search_query("주인장 𝐏𝐋𝐀𝐘𝐋𝐈𝐒𝐓 작업이고 뭐고 🎧🔥")
        self.assertEqual(cleaned_fancy, "주인장 PLAYLIST 작업이고 뭐고")

    def test_direct_youtube_url_skips_search(self):
        resolver = LyricsResolver()
        pl = PlaylistResolver(resolver)
        called_urls = []

        class _FakeYDL:
            def __init__(self, opts):
                self.opts = opts

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def extract_info(self, url, download=False):
                called_urls.append(url)
                return {
                    "duration": 600.0,
                    "chapters": [
                        {"title": "IU - Palette", "start_time": 0.0, "end_time": 217.0},
                        {"title": "Crush - Beautiful", "start_time": 217.0, "end_time": 600.0},
                    ],
                }

        with patch("live_lyric_core.lyrics.yt_dlp.YoutubeDL", _FakeYDL):
            tracks = pl._fetch_chapters_sync(
                "[Playlist] 테스트",
                "채널",
                600.0,
                video_url="https://music.youtube.com/watch?v=dQw4w9WgXcQ&list=RD123",
            )
        self.assertEqual(called_urls, ["https://www.youtube.com/watch?v=dQw4w9WgXcQ"])
        self.assertEqual(len(tracks), 2)
        self.assertEqual((tracks[0].artist, tracks[0].title), ("IU", "Palette"))

    def test_playlist_candidate_validation_rejects_mismatched_videos(self):
        ok_bad, _ = PlaylistResolver._is_candidate_match(
            "메리 베리 러브 다시보기 - 후후티비",
            "",
            2820.0,
            "새벽 감성 인디 모음집 Playlist",
            3600.0,
        )
        self.assertFalse(ok_bad)

        ok_good, _ = PlaylistResolver._is_candidate_match(
            "[Playlist] 3초만 들어도 알걸",
            "차가운 국물",
            10185.5,
            "차가운 국물 [Playlist] 3초만 들어도 알걸",
            10186.0,
        )
        self.assertTrue(ok_good)

    def test_prefers_hangul_lyrics_over_romanized_and_refreshes_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = DiskCache(db_path=os.path.join(tmp, "cache.sqlite3"))
            try:
                # 이전에 로마자 가사가 잘못 캐시된 상황을 시뮬레이션
                cache.set(
                    "lyrics",
                    "선미::가시나::180",
                    [[10.0, "eojjae galsurok na yakhajana"]],
                )
                fake_http = MagicMock()
                fake_http.get_session.return_value = MagicMock()
                resolver = LyricsResolver(http_client=fake_http, disk_cache=cache)

                romanized = [(10.0, "eojjae galsurok na yakhajana")]
                korean = [(10.0, "어째 갈수록 나만 약해지잖아")]

                async def _fake_query(session, queries, duration, prefer_hangul=False):
                    self.assertTrue(prefer_hangul)
                    return [
                        (resolver._score_candidate(romanized, 180.2, duration, 0), romanized),
                        (resolver._score_candidate(korean, 182.0, duration, 1), korean),
                    ]

                with patch.object(resolver, "_query_candidates", side_effect=_fake_query):
                    res = _run_coro_sync(resolver.fetch_lyrics("가시나", "선미", 180.0))

                self.assertEqual(res, korean)
                # 디스크 캐시도 한글 원문으로 덮어쓰기 되었는지 확인
                self.assertEqual(cache.get("lyrics", "선미::가시나::180"), [[10.0, "어째 갈수록 나만 약해지잖아"]])
            finally:
                cache.close()

    def test_jpop_chapter_cleaning_and_netease_fallback(self):
        resolver = LyricsResolver()
        pl = PlaylistResolver(resolver)

        # 모음집 챕터 앞 숫자, 일본어-한국어 병기, 공백 없는 하이픈 정제 검증
        ch1 = pl._build_chapter_track(0.0, 200.0, "3 好きになってよ")
        self.assertEqual((ch1.artist, ch1.title), ("", "好きになってよ"))

        ch2 = pl._build_chapter_track(0.0, 200.0, "倦怠期 — 권태기")
        self.assertEqual((ch2.artist, ch2.title), ("", "倦怠期"))

        ch3 = pl._build_chapter_track(0.0, 200.0, "Sondia-어른")
        self.assertEqual((ch3.artist, ch3.title), ("Sondia", "어른"))

        ch4 = pl._build_chapter_track(0.0, 219.0, "UNIS(유니스) | 하늘땅 별땅")
        self.assertEqual((ch4.artist, ch4.title), ("UNIS(유니스)", "하늘땅 별땅"))

        # 영문 복합 하이픈은 오분리되지 않아야 함
        t_keep, a_keep = resolver.clean_metadata("OOH-AHH하게", "TWICE")
        self.assertEqual((a_keep, t_keep), ("TWICE", "OOH-AHH하게"))

        # LRCLIB 실패 시 NetEase 2차 폴백 동작 검증
        fake_http = MagicMock()
        fake_http.get_session.return_value = MagicMock()
        resolver_ne = LyricsResolver(http_client=fake_http)
        ne_expected = [(12.0, "夜に駆ける"), (16.0, "沈むように溶けてゆくように"), (20.0, "二人だけの空が広がる夜に")]

        with patch.object(resolver_ne, "_query_candidates", AsyncMock(return_value=[])), patch.object(
            resolver_ne, "_query_netease_fallback", AsyncMock(return_value=ne_expected)
        ) as mock_ne:
            res = _run_coro_sync(resolver_ne.fetch_lyrics("夜に駆ける", "YOASOBI", 260.0))

        self.assertEqual(res, ne_expected)
        mock_ne.assert_awaited_once()


class TestTranslatorAndSync(unittest.TestCase):
    def test_detect_language_and_romaji(self):
        self.assertEqual(LyricTranslator.detect_language(["오늘 밤 너에게", "전하고 싶은 말"]), "ko")
        self.assertEqual(LyricTranslator.detect_language(["夢灯籠", "君の名は希望だよ"]), "ja")
        self.assertEqual(LyricTranslator.detect_language(["Hello darkness my old friend"]), "other")
        self.assertEqual(LyricTranslator.romaji_to_korean("konnichiwa"), "콘니치와")
        self.assertEqual(LyricTranslator.romaji_to_korean("kitte"), "킷테")

    def test_parse_gemini_response(self):
        raw = '```json\n[{"i": 0, "ko": "안녕", "romaji": "konnichiwa"}, {"i": 1, "ko": "세계", "romaji": "sekai"}]\n```'
        res = LyricTranslator.parse_gemini_response(raw, 2, [0, 1], "ja")
        self.assertIsNotNone(res)
        trans, prons = res
        self.assertEqual(trans, ["안녕", "세계"])
        self.assertEqual(prons, ["콘니치와", "세카이"])

        wrapped = 'Here is the translation:\n[{"i": 0, "ko": "가사"}]\nDone.'
        res2 = LyricTranslator.parse_gemini_response(wrapped, 1, [0], "other")
        self.assertIsNotNone(res2)
        self.assertEqual(res2[0], ["가사"])

    def test_sync_engine_four_line_and_offset(self):
        sync = SyncEngine()
        sync.set_lyrics([(1.0, "Hello"), (5.0, "World")], initial_offset=0.5)
        sync.set_annotations("other", ["안녕", "세상"], ["", ""])
        cur, cur_sub, nxt, nxt_sub = sync.get_display_lines(0.6, foreign_mode="orig_trans")
        self.assertEqual((cur, cur_sub, nxt, nxt_sub), ("Hello", "안녕", "World", "세상"))
        self.assertEqual(sync.adjust_offset(0.2), 0.7)

    def test_sync_engine_hides_long_intro_interlude_and_outro(self):
        sync = SyncEngine()
        sync.set_lyrics([(15.0, "첫 소절"), (45.0, "이절 시작")])

        # 전주: 첫 가사 8초 전보다 일찍이면 숨김, 8초 이내면 다음 줄 예고
        self.assertEqual(sync.get_display_lines(2.0), ("", "", "", ""))
        self.assertEqual(sync.get_display_lines(9.0), ("", "", "첫 소절", ""))

        # 간주(15s -> 45s): 9초 이상 경과 + 다음 가사까지 8초 초과 남았으면 완전 숨김
        self.assertEqual(sync.get_display_lines(18.0), ("첫 소절", "", "이절 시작", ""))
        self.assertEqual(sync.get_display_lines(26.0), ("", "", "", ""))
        self.assertEqual(sync.get_display_lines(39.0), ("", "", "이절 시작", ""))

        # 아웃트로(45s 이후 10초 이상 경과 시 숨김)
        self.assertEqual(sync.get_display_lines(48.0), ("이절 시작", "", "", ""))
        self.assertEqual(sync.get_display_lines(56.0), ("", "", "", ""))

    def test_gemini_model_fallback_and_ignores_google_fallback_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = DiskCache(db_path=os.path.join(tmp, "cache.sqlite3"))
            try:
                # 이전에 잘못 저장된 Google(폴백) 캐시가 있어도 무시하고 Gemini 재시도해야 함
                cache.set(
                    "translations",
                    "song_k::gemini:gemini-3.8-flash",
                    {
                        "lang": "other",
                        "translations": ["기계번역"],
                        "pronunciations": [""],
                        "engine": "Google(폴백)",
                    },
                )
                fake_http = MagicMock()
                fake_http.get_session.return_value = MagicMock()
                translator = LyricTranslator(http_client=fake_http, disk_cache=cache)

                called_models = []

                async def _fake_post(session, model, api_key, payload, timeout_sec=14.0):
                    called_models.append(model)
                    if model == "gemini-3.8-flash":
                        return None, True
                    return {
                        "candidates": [{"content": {"parts": [{"text": '[{"i": 0, "ko": "네온 불빛 아래"}]'}]}}]
                    }, False

                with patch.object(translator, "_post_gemini", side_effect=_fake_post):
                    lang, trans, prons, engine = _run_coro_sync(
                        translator.translate_lyrics(
                            "song_k",
                            ["Under the neon lights"],
                            api_key="test-key",
                            model="gemini-3.8-flash",
                        )
                    )
                self.assertEqual(lang, "other")
                self.assertEqual(trans, ["네온 불빛 아래"])
                self.assertEqual(called_models, ["gemini-3.8-flash", "gemini-3.1-flash-lite"])
                self.assertIn("gemini-3.1-flash-lite 폴백", engine)
            finally:
                cache.close()

    def test_kpop_heavy_english_and_korean_line_skip(self):
        # 영어 글자가 80%를 넘더라도 가사 줄의 25% 이상이 한국어면 한국어 곡으로 판별
        kpop_lines = [
            "We go up high into the sky tonight baby",
            "Yeah dancing under the bright neon lights",
            "Can you feel the rhythm inside my heart right now",
            "오늘 밤 너와 나",
            "끝없이 달려가",
        ]
        self.assertEqual(LyricTranslator.detect_language(kpop_lines), "ko")

        # 외국어 곡이라도 한국어 줄은 번역 대상에서 제외
        self.assertTrue(LyricTranslator._is_korean_line("오늘 밤 우리 둘이"))
        self.assertFalse(LyricTranslator._is_korean_line("Under the neon lights"))

        translator = LyricTranslator()
        called_payloads = []

        async def _fake_gemini(lines, indices, lang, api_key, model):
            called_payloads.append(indices)
            trans = [""] * len(lines)
            for idx in indices:
                trans[idx] = "네온 불빛 아래"
            return trans, [""] * len(lines), model

        with patch.object(translator, "_translate_with_gemini", side_effect=_fake_gemini):
            lang, trans, _, _ = _run_coro_sync(
                translator.translate_lyrics(
                    "mixed_song",
                    [
                        "Under the neon lights",
                        "Dancing through the midnight sky",
                        "Feel the beat inside",
                        "Never let you go tonight",
                        "오늘 밤 우리 둘이",
                    ],
                    api_key="test-key",
                    model="gemini-3.1-flash-lite",
                )
            )
        self.assertEqual(lang, "other")
        self.assertEqual(called_payloads, [[0, 1, 2, 3]])
        self.assertEqual(trans, ["네온 불빛 아래", "네온 불빛 아래", "네온 불빛 아래", "네온 불빛 아래", ""])

    def test_sync_engine_scroll_window_and_interlude(self):
        sync = SyncEngine()
        sync.set_lyrics([
            (10.0, "첫 줄"),
            (14.0, "둘째 줄"),
            (18.0, "셋째 줄"),
            (48.0, "긴 간주 뒤"),
        ])
        # 전주 임박
        pre = sync.get_scroll_window(4.0)
        self.assertIsNotNone(pre)
        self.assertAlmostEqual(pre["focus_pos"], -0.85)
        self.assertEqual(pre["items"][0][0], 0)

        # 가창 중 (과거·현재·미래 모두 포함)
        mid = sync.get_scroll_window(15.0)
        self.assertIsNotNone(mid)
        self.assertEqual(mid["focus_pos"], 1.0)
        self.assertEqual([it[0] for it in mid["items"]], [0, 1, 2, 3])

        # 긴 간주 중 숨김 후 끝 무렵 다음 줄 예고만 복원
        self.assertIsNone(sync.get_scroll_window(30.0))
        near_next = sync.get_scroll_window(42.0)
        self.assertIsNotNone(near_next)
        self.assertEqual([it[0] for it in near_next["items"]], [3])


class TestOverlayAndSettingsUI(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        cls._app = QApplication.instance() or QApplication([])

    def test_auto_shrink_reduces_font_size(self):
        short_sz = compute_fitted_font_size("짧은 가사", 800, "Malgun Gothic", 24, True)
        long_sz = compute_fitted_font_size("아주 긴 외국어 가사가 한 줄에 표시될 때 폭을 초과하는 경우입니다" * 2, 320, "Malgun Gothic", 24, True)
        self.assertEqual(short_sz, 24)
        self.assertLess(long_sz, 24)
        self.assertGreaterEqual(long_sz, 9)

    def test_font_fallback_when_preferred_missing(self):
        resolved = resolve_available_font(
            "Noto Sans KR",
            available_families=["Arial", "Malgun Gothic", "Segoe UI"],
        )
        self.assertEqual(resolved, "Malgun Gothic")
        exact = resolve_available_font(
            "Noto Sans KR",
            available_families=["Noto Sans KR", "Malgun Gothic"],
        )
        self.assertEqual(exact, "Noto Sans KR")

    def test_lock_toggle_invokes_callback(self):
        states = []
        win = OverlayWindow(on_lock_changed=states.append)
        try:
            win.toggle_lock()
            win.toggle_lock()
            self.assertEqual(states, [False, True])
        finally:
            win.close()

    def test_top_edge_four_line_mode_does_not_drift_down(self):
        # 상단 가장자리(y=3) 배치 시 4줄 <-> 2줄 전환을 여러 번 반복해도 위치가 내려가지 않아야 함
        win_top = OverlayWindow(initial_pos=(406, 3))
        try:
            for _ in range(10):
                win_top.set_four_line_mode(True)
                self.assertEqual(win_top.y(), 3)
                win_top.set_four_line_mode(False)
                self.assertEqual(win_top.y(), 3)
                self.assertEqual(win_top._base_y(), 3)
        finally:
            win_top.close()

        # 하단 배치 시에도 4줄 <-> 2줄 반복 후 정확히 원래 2줄 기준 y로 복귀해야 함
        win_low = OverlayWindow(initial_pos=(406, 500))
        try:
            for _ in range(10):
                win_low.set_four_line_mode(True)
                self.assertLess(win_low.y(), 500)
                win_low.set_four_line_mode(False)
                self.assertEqual(win_low.y(), 500)
                self.assertEqual(win_low._base_y(), 500)
        finally:
            win_low.close()

    def test_persistent_badge_and_toast_restoration(self):
        win = OverlayWindow()
        try:
            win.set_persistent_badge("번역 중...")
            self.assertEqual(win.status_badge.text(), "번역 중...")

            win.show_toast("싱크 오프셋: +0.2초", duration_ms=100)
            self.assertEqual(win.status_badge.text(), "싱크 오프셋: +0.2초")

            win._on_toast_timeout()
            self.assertEqual(win.status_badge.text(), "번역 중...")

            win.clear_persistent_badge("번역 중...")
            self.assertEqual(win.status_badge.text(), "")
        finally:
            win.close()

    def test_settings_dialog_preview_and_cancel_reverts(self):
        previewed = []
        saved = []
        cancelled = []
        dlg = OverlaySettingsDialog(
            current_style=DEFAULT_OVERLAY_STYLE,
            on_preview=previewed.append,
            on_save=saved.append,
            on_cancel=cancelled.append,
        )
        try:
            dlg.cur_size_spin.setValue(30)
            dlg.bg_box_chk.setChecked(True)
            simple_idx = dlg.display_style_combo.findData("simple")
            dlg.display_style_combo.setCurrentIndex(simple_idx)
            self.assertTrue(previewed)
            self.assertEqual(previewed[-1]["current_font_size"], 30)
            self.assertTrue(previewed[-1]["bg_box_enabled"])
            self.assertEqual(previewed[-1]["display_style"], "simple")

            dlg._reject_and_revert()
            self.assertEqual(len(saved), 0)
            self.assertEqual(len(cancelled), 1)
            self.assertEqual(cancelled[0]["current_font_size"], DEFAULT_OVERLAY_STYLE["current_font_size"])
            self.assertEqual(cancelled[0]["display_style"], DEFAULT_OVERLAY_STYLE["display_style"])

            # 원클릭 프리셋 적용 확인
            dlg._preset_buttons["게임 고대비"].click()
            self.assertEqual(previewed[-1]["current_color"], "#FFF066")
            self.assertEqual(previewed[-1]["outline_width"], 5.5)
        finally:
            dlg.close()

    def test_scroll_mode_canvas_animation_and_snap(self):
        win = OverlayWindow(style_settings={**DEFAULT_OVERLAY_STYLE, "display_style": "scroll"})
        try:
            self.assertTrue(win.scroll_canvas.isVisible())
            self.assertFalse(win._simple_container.isVisible())

            state1 = {"focus_pos": 1.0, "next_gap": 4.0, "items": [(0, "과거", ""), (1, "현재", ""), (2, "미래", "")]}
            win.set_scroll_lyrics(state1, four_line=False)
            self.assertEqual(win.scroll_canvas._visual_pos, 1.0)
            self.assertTrue(win._has_visible_content())

            # 한 줄 전진 시 애니메이션 시작 및 실제 렌더링 경로 검증
            state2 = {"focus_pos": 2.0, "next_gap": 4.0, "items": [(0, "과거", ""), (1, "과거2", ""), (2, "현재", ""), (3, "미래", "")]}
            win.set_scroll_lyrics(state2, four_line=False)
            self.assertTrue(win.scroll_canvas._anim_timer.isActive())
            self.assertEqual(win.scroll_canvas._anim_target_pos, 2.0)
            win.scroll_canvas._on_anim_tick()
            pix = win.scroll_canvas.grab()
            self.assertFalse(pix.isNull())

            # 여러 줄 Seek 점프 시 즉시 스냅
            state_jump = {"focus_pos": 10.0, "next_gap": 4.0, "items": [(9, "a", ""), (10, "b", ""), (11, "c", "")]}
            win.set_scroll_lyrics(state_jump, four_line=False)
            self.assertFalse(win.scroll_canvas._anim_timer.isActive())
            self.assertEqual(win.scroll_canvas._visual_pos, 10.0)

            win.set_scroll_lyrics(None, four_line=False)
            self.assertFalse(win.scroll_canvas.has_content())
        finally:
            win.close()

    def test_log_viewer_dialog_reads_tail(self):
        with tempfile.TemporaryDirectory() as tmp:
            log_file = os.path.join(tmp, "live_lyric.log")
            with open(log_file, "w", encoding="utf-8") as f:
                f.write("line1\nline2\n싱크 가사 없음\n")
            dlg = LogViewerDialog(log_file)
            try:
                txt = dlg.editor.toPlainText()
                self.assertIn("싱크 가사 없음", txt)
            finally:
                dlg.close()


class TestRuntimeSafety(unittest.TestCase):
    def test_single_instance_mutex(self):
        name = "Local\\LiveLyricUnitTestMutex_456ba7e7"
        lock1 = SingleInstanceLock(name)
        lock2 = SingleInstanceLock(name)
        self.assertTrue(lock1.acquire())
        self.assertFalse(lock2.acquire())
        lock1.release()
        self.assertTrue(lock2.acquire())
        lock2.release()

    def test_http_client_lifecycle(self):
        fake_session = MagicMock()
        fake_session.closed = False

        async def _fake_close():
            fake_session.closed = True

        fake_session.close = AsyncMock(side_effect=_fake_close)

        with patch("live_lyric_core.http_client.aiohttp.TCPConnector", return_value=MagicMock()), patch(
            "live_lyric_core.http_client.aiohttp.ClientSession", return_value=fake_session
        ):
            mgr = HttpClientManager()
            s1 = mgr.get_session()
            s2 = mgr.get_session()
            self.assertIs(s1, s2)
            self.assertFalse(s1.closed)
            _run_coro_sync(mgr.close())
            self.assertTrue(s1.closed)

    def test_audio_normalization_and_jp_locale_fallback(self):
        import numpy as np

        # 무음은 None, 작은 볼륨은 ~0.85 피크로 정규화
        self.assertIsNone(AudioRecognizer._normalize_mono(np.zeros(100, dtype=np.float32)))
        quiet = np.array([0.05, -0.1, 0.08], dtype=np.float32)
        norm = AudioRecognizer._normalize_mono(quiet)
        self.assertIsNotNone(norm)
        self.assertAlmostEqual(float(np.max(np.abs(norm))), 0.85, places=2)

        # KR 실패 시 같은 녹음 데이터로 JP 엔드포인트 폴백 확인
        rec = AudioRecognizer()
        called_locales = []

        async def _fake_locale(wav_bytes, language, country):
            called_locales.append((language, country))
            if country == "KR":
                return None
            return {
                "matches": [{"offset": 30.0}],
                "track": {"title": "夜に駆ける", "subtitle": "YOASOBI"},
            }

        with patch("live_lyric_core.audio.asyncio.to_thread", AsyncMock(return_value=b"RIFF_FAKE")), patch.object(
            rec, "_recognize_with_locale", side_effect=_fake_locale
        ):
            match = _run_coro_sync(rec.recognize_current_audio())

        self.assertEqual(called_locales, [("ko-KR", "KR"), ("ja-JP", "JP")])
        self.assertIsNotNone(match)
        self.assertEqual((match.artist, match.title), ("YOASOBI", "夜に駆ける"))


if __name__ == "__main__":
    unittest.main()
