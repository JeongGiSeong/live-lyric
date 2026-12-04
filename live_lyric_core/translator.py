import asyncio
import json
import logging
import re
import socket
import unicodedata
from typing import Callable, List, Optional, Tuple

import aiohttp

from .cache import DiskCache
from .http_client import HttpClientManager


class LyricTranslator:
    """외국어 가사 감지 + Gemini/Google 번역 + 일본어 한글 발음 변환."""

    TRANSLATE_URL = "https://translate.googleapis.com/translate_a/single"
    GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta"
    GEMINI_FALLBACK_MODELS = [
        "gemini-3.1-flash-lite",
        "gemini-3.5-flash-lite",
        "gemini-3.1-flash-lite-preview",
    ]
    HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}

    _CHOSUNG = ["ㄱ", "ㄲ", "ㄴ", "ㄷ", "ㄸ", "ㄹ", "ㅁ", "ㅂ", "ㅃ", "ㅅ", "ㅆ", "ㅇ", "ㅈ", "ㅉ", "ㅊ", "ㅋ", "ㅌ", "ㅍ", "ㅎ"]
    _JUNGSUNG = ["ㅏ", "ㅐ", "ㅑ", "ㅒ", "ㅓ", "ㅔ", "ㅕ", "ㅖ", "ㅗ", "ㅘ", "ㅙ", "ㅚ", "ㅛ", "ㅜ", "ㅝ", "ㅞ", "ㅟ", "ㅠ", "ㅡ", "ㅢ", "ㅣ"]
    _JONGSUNG = ["", "ㄱ", "ㄲ", "ㄳ", "ㄴ", "ㄵ", "ㄶ", "ㄷ", "ㄹ", "ㄺ", "ㄻ", "ㄼ", "ㄽ", "ㄾ", "ㄿ", "ㅀ", "ㅁ", "ㅂ", "ㅄ", "ㅅ", "ㅆ", "ㅇ", "ㅈ", "ㅊ", "ㅋ", "ㅌ", "ㅍ", "ㅎ"]

    _ROMAJI_MAP = {
        "kya": "캬", "kyu": "큐", "kyo": "쿄",
        "gya": "갸", "gyu": "규", "gyo": "교",
        "sha": "샤", "shu": "슈", "she": "셰", "sho": "쇼",
        "sya": "샤", "syu": "슈", "syo": "쇼",
        "ja": "자", "ju": "주", "je": "제", "jo": "조",
        "jya": "쟈", "jyu": "쥬", "jyo": "죠",
        "cha": "챠", "chu": "츄", "che": "체", "cho": "쵸",
        "tya": "챠", "tyu": "츄", "tyo": "쵸",
        "nya": "냐", "nyu": "뉴", "nyo": "뇨",
        "hya": "햐", "hyu": "휴", "hyo": "효",
        "bya": "뱌", "byu": "뷰", "byo": "뵤",
        "pya": "퍄", "pyu": "퓨", "pyo": "표",
        "mya": "먀", "myu": "뮤", "myo": "묘",
        "rya": "랴", "ryu": "류", "ryo": "료",
        "shi": "시", "chi": "치", "tsu": "츠",
        "dji": "지", "dzu": "즈",
        "ka": "카", "ki": "키", "ku": "쿠", "ke": "케", "ko": "코",
        "ga": "가", "gi": "기", "gu": "구", "ge": "게", "go": "고",
        "sa": "사", "si": "시", "su": "스", "se": "세", "so": "소",
        "za": "자", "zi": "지", "ji": "지", "zu": "즈", "ze": "제", "zo": "조",
        "ta": "타", "ti": "티", "tu": "츠", "te": "테", "to": "토",
        "da": "다", "di": "디", "du": "두", "de": "데", "do": "도",
        "na": "나", "ni": "니", "nu": "누", "ne": "네", "no": "노",
        "ha": "하", "hi": "히", "hu": "후", "fu": "후", "he": "헤", "ho": "호",
        "fa": "파", "fi": "피", "fe": "페", "fo": "포",
        "ba": "바", "bi": "비", "bu": "부", "be": "베", "bo": "보",
        "pa": "파", "pi": "피", "pu": "푸", "pe": "페", "po": "포",
        "ma": "마", "mi": "미", "mu": "무", "me": "메", "mo": "모",
        "ya": "야", "yi": "이", "yu": "유", "ye": "예", "yo": "요",
        "ra": "라", "ri": "리", "ru": "루", "re": "레", "ro": "로",
        "la": "라", "li": "리", "lu": "루", "le": "레", "lo": "로",
        "wa": "와", "wi": "위", "we": "웨", "wo": "오",
        "va": "바", "vi": "비", "vu": "부", "ve": "베", "vo": "보",
        "a": "아", "i": "이", "u": "우", "e": "에", "o": "오",
    }
    _SORTED_ROMAJI_KEYS = sorted(_ROMAJI_MAP.keys(), key=len, reverse=True)

    def __init__(
        self,
        http_client: Optional[HttpClientManager] = None,
        disk_cache: Optional[DiskCache] = None,
    ):
        self._logger = logging.getLogger("live_lyric.translator")
        self._http_client = http_client
        self._disk_cache = disk_cache
        self._cache: dict[str, Tuple[str, List[str], List[str], str]] = {}

    @staticmethod
    def detect_language(lines: List[str]) -> str:
        joined = " ".join(lines)
        ko_cnt = len(re.findall(r"[가-힣]", joined))
        ja_kana_cnt = len(re.findall(r"[\u3040-\u309f\u30a0-\u30ff]", joined))
        alpha_cnt = len(re.findall(r"[A-Za-z\u4e00-\u9fff]", joined))
        total = ko_cnt + ja_kana_cnt + alpha_cnt
        if total == 0:
            return "ko"

        non_empty = [ln for ln in lines if ln.strip()]
        ko_lines = sum(1 for ln in non_empty if re.search(r"[가-힣]", ln))
        ko_line_ratio = ko_lines / max(1, len(non_empty))

        if (ko_cnt >= 5 and (ko_cnt / total) >= 0.2) or (ko_cnt >= 8 and ko_line_ratio >= 0.3):
            return "ko"
        if ja_kana_cnt >= 3:
            return "ja"
        return "other"

    @staticmethod
    def _is_korean_line(line: str) -> bool:
        """개별 가사 줄이 한국어 중심이면 불필요한 번역/중복 표시를 건너뛴다."""
        ko = len(re.findall(r"[가-힣]", line))
        if ko == 0:
            return False
        ja = len(re.findall(r"[\u3040-\u309f\u30a0-\u30ff]", line))
        if ja > 0:
            return False
        other = len(re.findall(r"[A-Za-z\u4e00-\u9fff]", line))
        return other == 0 or (ko / (ko + other)) >= 0.35

    @classmethod
    def _attach_jongsung(cls, out: List[str], jamo: str) -> bool:
        if not out:
            return False
        last = out[-1]
        code = ord(last)
        if not (0xAC00 <= code <= 0xD7A3):
            return False
        offset = code - 0xAC00
        jong = offset % 28
        if jong != 0:
            return False
        jong_idx = cls._JONGSUNG.index(jamo)
        out[-1] = chr(code + jong_idx)
        return True

    @classmethod
    def romaji_to_korean(cls, text: str) -> str:
        if not text:
            return ""
        norm = unicodedata.normalize("NFKD", text)
        clean = "".join(ch for ch in norm if unicodedata.category(ch) != "Mn")
        s = clean.lower()

        out: List[str] = []
        i = 0
        n_len = len(s)
        sokuon_cons = {"k", "s", "t", "p", "c", "g", "z", "d", "b"}

        while i < n_len:
            ch = s[i]
            if not ("a" <= ch <= "z"):
                if ch != "'":
                    out.append(clean[i])
                i += 1
                continue

            if i + 1 < n_len and ch in sokuon_cons:
                nxt = s[i + 1]
                is_sokuon = (nxt == ch and ch != "n") or (ch == "t" and s[i:i + 3] == "tch") or (ch == "c" and s[i:i + 3] == "cch")
                if is_sokuon:
                    jong = "ㄱ" if ch == "k" else "ㅅ"
                    cls._attach_jongsung(out, jong)
                    i += 1
                    continue

            if ch == "n":
                nxt = s[i + 1] if i + 1 < n_len else ""
                if nxt == "'":
                    if not cls._attach_jongsung(out, "ㄴ"):
                        out.append("응")
                    i += 2
                    continue
                if nxt not in ("a", "i", "u", "e", "o", "y"):
                    if not cls._attach_jongsung(out, "ㄴ"):
                        out.append("응")
                    i += 1
                    continue

            if ch == "m" and i + 1 < n_len and s[i + 1] in ("b", "p", "m"):
                if not cls._attach_jongsung(out, "ㅁ"):
                    out.append("음")
                i += 1
                continue

            matched = False
            for key in cls._SORTED_ROMAJI_KEYS:
                if s.startswith(key, i):
                    out.append(cls._ROMAJI_MAP[key])
                    i += len(key)
                    matched = True
                    break

            if not matched:
                out.append(ch)
                i += 1

        return re.sub(r"\s+", " ", "".join(out)).strip()

    async def _request_single(
        self,
        session: aiohttp.ClientSession,
        text: str,
        sl: str,
    ) -> Tuple[str, str]:
        params = [
            ("client", "gtx"),
            ("sl", sl),
            ("tl", "ko"),
            ("dt", "t"),
            ("dt", "rm"),
            ("q", text),
        ]
        try:
            async with session.get(
                self.TRANSLATE_URL,
                params=params,
                headers=self.HEADERS,
                timeout=aiohttp.ClientTimeout(total=8),
            ) as resp:
                if resp.status != 200:
                    return "", ""
                data = await resp.json(content_type=None)
        except Exception:
            return "", ""

        if not isinstance(data, list) or not data or not isinstance(data[0], list):
            return "", ""

        trans_parts: List[str] = []
        romaji_parts: List[str] = []
        for seg in data[0]:
            if not isinstance(seg, list):
                continue
            if len(seg) >= 1 and isinstance(seg[0], str):
                trans_parts.append(seg[0])
            if len(seg) >= 4 and isinstance(seg[3], str) and seg[3].strip():
                romaji_parts.append(seg[3])

        return "".join(trans_parts).strip(), "".join(romaji_parts).strip()

    @classmethod
    def parse_gemini_response(
        cls,
        raw_text: str,
        total_len: int,
        non_empty_indices: List[int],
        lang: str,
    ) -> Optional[Tuple[List[str], List[str]]]:
        cleaned = raw_text.strip()
        if cleaned.startswith("```"):
            cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", cleaned, flags=re.IGNORECASE | re.DOTALL).strip()
        try:
            parsed = json.loads(cleaned)
        except Exception:
            arr_match = re.search(r"\[.*\]", cleaned, flags=re.DOTALL)
            if not arr_match:
                return None
            try:
                parsed = json.loads(arr_match.group(0))
            except Exception:
                return None

        if isinstance(parsed, dict):
            parsed = parsed.get("items") or parsed.get("lines") or []
        if not isinstance(parsed, list):
            return None

        translations = [""] * total_len
        pronunciations = [""] * total_len
        filled = 0

        for item in parsed:
            if not isinstance(item, dict):
                continue
            idx_val = item.get("i")
            if not isinstance(idx_val, int) or not (0 <= idx_val < len(non_empty_indices)):
                continue
            orig_idx = non_empty_indices[idx_val]
            ko = str(item.get("ko") or "").strip()
            if ko:
                translations[orig_idx] = ko
                filled += 1
            if lang == "ja":
                romaji = str(item.get("romaji") or "").strip()
                if romaji:
                    pronunciations[orig_idx] = cls.romaji_to_korean(romaji)

        if filled == 0 or filled < max(1, int(len(non_empty_indices) * 0.5)):
            return None
        return translations, pronunciations

    async def _post_gemini(
        self,
        session: aiohttp.ClientSession,
        model: str,
        api_key: str,
        payload: dict,
        timeout_sec: float = 14.0,
    ) -> Tuple[Optional[dict], bool]:
        """(응답 JSON, 다른 모델 폴백 재시도 가능 여부)를 반환한다."""
        url = f"{self.GEMINI_API_BASE}/models/{model}:generateContent"
        timeout = aiohttp.ClientTimeout(total=timeout_sec, connect=5)
        try:
            async with session.post(url, params={"key": api_key}, json=payload, timeout=timeout) as resp:
                if resp.status == 400:
                    # thinkingConfig 미지원 모델(예: gemini-3.5-flash-lite)은 제거 후 1회 재시도
                    retry_payload = {
                        **payload,
                        "generationConfig": {
                            k: v for k, v in payload["generationConfig"].items() if k != "thinkingConfig"
                        },
                    }
                    async with session.post(url, params={"key": api_key}, json=retry_payload, timeout=timeout) as resp2:
                        if resp2.status != 200:
                            err_txt = (await resp2.text())[:200]
                            self._logger.warning("[Gemini %s 오류 %s] %s", model, resp2.status, err_txt)
                            return None, resp2.status not in (401, 403)
                        return await resp2.json(), False
                if resp.status in (401, 403):
                    err_txt = (await resp.text())[:200]
                    self._logger.warning("[Gemini API 인증/권한 오류 %s] %s", resp.status, err_txt)
                    return None, False
                if resp.status != 200:
                    err_txt = (await resp.text())[:200]
                    self._logger.warning("[Gemini %s 오류 %s] %s", model, resp.status, err_txt)
                    return None, True
                return await resp.json(), False
        except Exception as e:
            err_msg = f"{type(e).__name__}: {e}".strip(": ")
            self._logger.warning("[Gemini %s 연결 실패: %s]", model, err_msg)
            return None, True

    async def _translate_with_gemini_model(
        self,
        session: aiohttp.ClientSession,
        lines: List[str],
        non_empty_indices: List[int],
        lang: str,
        api_key: str,
        model: str,
        payload: dict,
        timeout_sec: float,
    ) -> Tuple[Optional[Tuple[List[str], List[str]]], bool]:
        data, retryable = await self._post_gemini(session, model, api_key, payload, timeout_sec=timeout_sec)
        if not data:
            return None, retryable

        try:
            candidates = data.get("candidates") or []
            cand0 = candidates[0]
            finish_reason = cand0.get("finishReason", "")
            parts = cand0["content"]["parts"]
            raw_text = "".join(p.get("text", "") for p in parts)
        except Exception:
            self._logger.warning("[Gemini %s 응답 구조 예외] %s", model, str(data)[:160])
            return None, True

        res = self.parse_gemini_response(raw_text, len(lines), non_empty_indices, lang)
        if res is None:
            snippet = re.sub(r"\s+", " ", raw_text)[:120]
            self._logger.warning("[Gemini %s 응답 파싱 실패] finish=%s sample=%s", model, finish_reason, snippet)
            return None, True
        return res, False

    async def _translate_with_gemini(
        self,
        lines: List[str],
        non_empty_indices: List[int],
        lang: str,
        api_key: str,
        model: str,
    ) -> Optional[Tuple[List[str], List[str], str]]:
        items_in = [{"i": i, "text": lines[orig_idx]} for i, orig_idx in enumerate(non_empty_indices)]
        if lang == "ja":
            instruction = (
                "You are a professional Japanese-to-Korean song lyric translator.\n"
                "Translate each line into natural, poetic Korean song lyrics matching the song's tone (no stiff literal translation).\n"
                "Also provide accurate context-aware Hepburn romaji pronunciation for singing.\n"
                "Return ONLY a JSON array of objects: [{\"i\": <int>, \"ko\": <Korean lyrics>, \"romaji\": <romaji>}].\n"
                "Keep the exact index 'i' for every input item."
            )
        else:
            instruction = (
                "You are a professional song lyric translator.\n"
                "Translate each line into natural, poetic Korean song lyrics matching the song's tone.\n"
                "Return ONLY a JSON array of objects: [{\"i\": <int>, \"ko\": <Korean lyrics>}].\n"
                "Keep the exact index 'i' for every input item."
            )

        payload = {
            "contents": [
                {
                    "parts": [
                        {"text": f"{instruction}\n\nInput:\n{json.dumps(items_in, ensure_ascii=False)}"}
                    ]
                }
            ],
            "generationConfig": {
                "responseMimeType": "application/json",
                "temperature": 0.3,
                "thinkingConfig": {"thinkingBudget": 0},
            },
            "safetySettings": [
                {"category": "HARM_CATEGORY_HARASSMENT", "threshold": "BLOCK_NONE"},
                {"category": "HARM_CATEGORY_HATE_SPEECH", "threshold": "BLOCK_NONE"},
                {"category": "HARM_CATEGORY_SEXUALLY_EXPLICIT", "threshold": "BLOCK_NONE"},
                {"category": "HARM_CATEGORY_DANGEROUS_CONTENT", "threshold": "BLOCK_NONE"},
            ],
        }
        candidate_models = [model] + [m for m in self.GEMINI_FALLBACK_MODELS if m != model]

        async def _run_candidates(session: aiohttp.ClientSession) -> Optional[Tuple[List[str], List[str], str]]:
            for idx, cand_model in enumerate(candidate_models):
                if idx > 0:
                    self._logger.info("    -> Gemini 폴백 모델 시도: %s", cand_model)
                t_sec = 14.0 if idx == 0 else 12.0
                res, retryable = await self._translate_with_gemini_model(
                    session, lines, non_empty_indices, lang, api_key, cand_model, payload, t_sec
                )
                if res is not None:
                    translations, pronunciations = res
                    label = cand_model if idx == 0 else f"{cand_model} 폴백"
                    return translations, pronunciations, label
                if not retryable:
                    break
            return None

        if self._http_client is not None:
            result = await _run_candidates(self._http_client.get_session())
        else:
            connector = aiohttp.TCPConnector(family=socket.AF_INET)
            async with aiohttp.ClientSession(connector=connector) as session:
                result = await _run_candidates(session)

        if result is None:
            self._logger.warning("    -> [Gemini 전체 후보 실패] Google 번역으로 폴백")
        return result

    @classmethod
    async def list_gemini_models(
        cls,
        api_key: str,
        http_client: Optional[HttpClientManager] = None,
    ) -> List[str]:
        logger = logging.getLogger("live_lyric.translator")
        if not api_key.strip():
            return []
        url = f"{cls.GEMINI_API_BASE}/models"
        timeout = aiohttp.ClientTimeout(total=10, connect=5)

        async def _fetch(session: aiohttp.ClientSession) -> Optional[dict]:
            try:
                async with session.get(url, params={"key": api_key.strip()}, timeout=timeout) as resp:
                    if resp.status != 200:
                        err_txt = (await resp.text())[:200]
                        logger.warning("[Gemini 모델 조회 오류 %s] %s", resp.status, err_txt)
                        return None
                    return await resp.json()
            except Exception as e:
                logger.warning("[Gemini 모델 조회 실패] %s: %s", type(e).__name__, e)
                return None

        if http_client is not None:
            data = await _fetch(http_client.get_session())
        else:
            connector = aiohttp.TCPConnector(family=socket.AF_INET)
            async with aiohttp.ClientSession(connector=connector, timeout=timeout) as session:
                data = await _fetch(session)

        if not data:
            return []

        models: List[str] = []
        for item in data.get("models") or []:
            methods = item.get("supportedGenerationMethods") or []
            name = str(item.get("name") or "")
            if "generateContent" in methods and name.startswith("models/gemini-"):
                models.append(name.removeprefix("models/"))
        return models

    async def _translate_with_google(
        self,
        session: aiohttp.ClientSession,
        lines: List[str],
        non_empty_indices: List[int],
        lang: str,
    ) -> Tuple[List[str], List[str]]:
        sl = "ja" if lang == "ja" else "auto"
        translations = [""] * len(lines)
        pronunciations = [""] * len(lines)
        chunk_size = 15
        sem = asyncio.Semaphore(4)

        for start in range(0, len(non_empty_indices), chunk_size):
            chunk_idx = non_empty_indices[start:start + chunk_size]
            chunk_texts = [lines[idx] for idx in chunk_idx]
            joined_q = "\n".join(chunk_texts)
            t_block, r_block = await self._request_single(session, joined_q, sl)

            t_lines = [s.strip() for s in t_block.splitlines()] if t_block else []
            r_lines = [s.strip() for s in r_block.splitlines()] if r_block else []

            if len(t_lines) == len(chunk_idx) and (lang != "ja" or len(r_lines) == len(chunk_idx)):
                for pos_i, orig_idx in enumerate(chunk_idx):
                    translations[orig_idx] = t_lines[pos_i]
                    if lang == "ja":
                        pronunciations[orig_idx] = self.romaji_to_korean(r_lines[pos_i])
            else:
                async def _fetch_one(orig_idx: int, txt: str):
                    async with sem:
                        t_one, r_one = await self._request_single(session, txt, sl)
                        translations[orig_idx] = t_one
                        if lang == "ja" and r_one:
                            pronunciations[orig_idx] = self.romaji_to_korean(r_one)

                await asyncio.gather(*(_fetch_one(i, lines[i]) for i in chunk_idx))
        return translations, pronunciations

    async def _run_google_translation(
        self,
        lines: List[str],
        target_indices: List[int],
        lang: str,
    ) -> Tuple[List[str], List[str]]:
        if self._http_client is not None:
            return await self._translate_with_google(
                self._http_client.get_session(),
                lines,
                target_indices,
                lang,
            )
        connector = aiohttp.TCPConnector(family=socket.AF_INET)
        async with aiohttp.ClientSession(headers=self.HEADERS, connector=connector) as session:
            return await self._translate_with_google(
                session,
                lines,
                target_indices,
                lang,
            )

    def _save_translation_cache(
        self,
        full_cache_key: str,
        lang: str,
        translations: List[str],
        pronunciations: List[str],
        engine_name: str,
        persist_disk: bool = True,
    ) -> Tuple[str, List[str], List[str], str]:
        res = (lang, translations, pronunciations, engine_name)
        self._cache[full_cache_key] = res
        if persist_disk and self._disk_cache is not None and any(t.strip() for t in translations):
            self._disk_cache.set(
                "translations",
                full_cache_key,
                {
                    "lang": lang,
                    "translations": translations,
                    "pronunciations": pronunciations,
                    "engine": engine_name,
                },
            )
        return res

    async def translate_lyrics(
        self,
        cache_key: str,
        lines: List[str],
        api_key: str = "",
        model: str = "gemini-3.1-flash-lite",
        on_partial: Optional[Callable[[str, List[str], List[str], str], None]] = None,
    ) -> Tuple[str, List[str], List[str], str]:
        lang = self.detect_language(lines)
        engine_tag = f"gemini:{model}" if api_key.strip() else "google"
        full_cache_key = f"{cache_key}::{engine_tag}"
        if full_cache_key in self._cache:
            return self._cache[full_cache_key]

        if lang == "ko" or not lines:
            res = (lang, [""] * len(lines), [""] * len(lines), "none")
            self._cache[full_cache_key] = res
            return res

        # 이미 한국어가 중심인 개별 줄은 번역 대상에서 제외해 원문만 표시
        translatable_indices = [
            idx for idx, txt in enumerate(lines) if txt.strip() and not self._is_korean_line(txt)
        ]
        if not translatable_indices:
            res = ("ko", [""] * len(lines), [""] * len(lines), "none")
            self._cache[full_cache_key] = res
            return res

        if self._disk_cache is not None:
            cached = self._disk_cache.get("translations", full_cache_key)
            if (
                isinstance(cached, dict)
                and str(cached.get("engine") or "") != "Google(폴백)"
                and len(cached.get("translations") or []) == len(lines)
                and len(cached.get("pronunciations") or []) == len(lines)
            ):
                res = (
                    str(cached.get("lang") or lang),
                    [str(x) for x in cached["translations"]],
                    [str(x) for x in cached["pronunciations"]],
                    f"{cached.get('engine', engine_tag)}(캐시)",
                )
                self._cache[full_cache_key] = res
                return res

        has_key = bool(api_key.strip())
        if has_key and on_partial is not None:
            # 1차 Google 번역을 먼저 화면에 띄우고, 백그라운드 Gemini API 완료 시 고품질 번역으로 교체
            google_task = asyncio.create_task(
                self._run_google_translation(lines, translatable_indices, lang)
            )
            gemini_task = asyncio.create_task(
                self._translate_with_gemini(lines, translatable_indices, lang, api_key.strip(), model)
            )
            google_result: Optional[Tuple[List[str], List[str]]] = None
            try:
                done, _ = await asyncio.wait(
                    {google_task, gemini_task},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if gemini_task in done:
                    gem_res = gemini_task.result()
                    if gem_res is not None:
                        google_task.cancel()
                        translations, pronunciations, used_model_label = gem_res
                        return self._save_translation_cache(
                            full_cache_key, lang, translations, pronunciations, f"Gemini({used_model_label})"
                        )
                    google_result = await google_task
                else:
                    google_result = google_task.result()
                    if any(t.strip() for t in google_result[0]):
                        try:
                            on_partial(lang, google_result[0], google_result[1], "Google(초기)")
                        except Exception:
                            pass
                    gem_res = await gemini_task
                    if gem_res is not None:
                        translations, pronunciations, used_model_label = gem_res
                        return self._save_translation_cache(
                            full_cache_key, lang, translations, pronunciations, f"Gemini({used_model_label})"
                        )
            finally:
                for task in (google_task, gemini_task):
                    if not task.done():
                        task.cancel()

            g_trans, g_prons = google_result
            return self._save_translation_cache(
                full_cache_key, lang, g_trans, g_prons, "Google(폴백)", persist_disk=False
            )

        if has_key:
            gem_res = await self._translate_with_gemini(lines, translatable_indices, lang, api_key.strip(), model)
            if gem_res is not None:
                translations, pronunciations, used_model_label = gem_res
                return self._save_translation_cache(
                    full_cache_key, lang, translations, pronunciations, f"Gemini({used_model_label})"
                )

        translations, pronunciations = await self._run_google_translation(lines, translatable_indices, lang)
        used_engine = "Google(폴백)" if has_key else "Google"
        return self._save_translation_cache(
            full_cache_key, lang, translations, pronunciations, used_engine, persist_disk=not has_key
        )
