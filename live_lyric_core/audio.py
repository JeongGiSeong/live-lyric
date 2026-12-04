import asyncio
import ctypes
import io
import logging
import time
import wave
from typing import Optional

import numpy as np
from shazamio import Shazam

from .models import AudioMatch


class AudioRecognizer:
    """3단계: WASAPI 루프백 오디오 캡처 + Shazam 곡 식별."""

    SAMPLE_RATE = 44100
    CAPTURE_SECONDS = 6.0

    def __init__(self):
        self._logger = logging.getLogger("live_lyric.audio")

    def _record_loopback_wav_sync(self, duration_sec: float = CAPTURE_SECONDS) -> Optional[bytes]:
        import soundcard as sc

        ole32 = ctypes.windll.ole32
        co_hr = ole32.CoInitialize(None)
        try:
            speaker = sc.default_speaker()
            if speaker is None:
                return None
            loopback_mic = sc.get_microphone(id=str(speaker.id), include_loopback=True)
            num_frames = int(self.SAMPLE_RATE * duration_sec)
            with loopback_mic.recorder(samplerate=self.SAMPLE_RATE, channels=2) as rec:
                data = rec.record(numframes=num_frames)
        except Exception as e:
            self._logger.debug("WASAPI 루프백 캡처 실패: %s", e)
            return None
        finally:
            if co_hr in (0, 1):
                ole32.CoUninitialize()

        if data is None or len(data) == 0:
            return None

        mono = data.mean(axis=1) if data.ndim > 1 else data
        if float(np.max(np.abs(mono))) < 1e-4:
            return None

        pcm16 = np.clip(mono * 32767.0, -32768, 32767).astype(np.int16)
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(self.SAMPLE_RATE)
            wf.writeframes(pcm16.tobytes())
        return buf.getvalue()

    async def recognize_current_audio(self, duration_sec: float = CAPTURE_SECONDS) -> Optional[AudioMatch]:
        capture_start = time.monotonic()
        wav_bytes = await asyncio.to_thread(self._record_loopback_wav_sync, duration_sec)
        if not wav_bytes:
            return None

        shazam = Shazam(language="ko-KR", endpoint_country="KR")
        try:
            result = await shazam.recognize(wav_bytes)
        except Exception as e:
            self._logger.debug("Shazam 인식 호출 실패: %s", e)
            return None
        finally:
            try:
                await shazam.http_client.close()
            except Exception:
                pass

        matches = result.get("matches") or []
        track = result.get("track") or {}
        title = (track.get("title") or "").strip()
        artist = (track.get("subtitle") or "").strip()
        if not title or not matches:
            return None

        raw_offset = float(matches[0].get("offset") or 0.0)
        done_mono = time.monotonic()
        current_song_pos = max(0.0, raw_offset + (done_mono - capture_start))
        return AudioMatch(
            title=title,
            artist=artist,
            offset_sec=current_song_pos,
            recognized_at_mono=done_mono,
        )
