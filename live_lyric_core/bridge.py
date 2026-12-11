import json
import logging
import time
from dataclasses import dataclass
from typing import Dict, Optional

from aiohttp import web

from .models import TrackInfo

_USERSCRIPT_TEMPLATE = """// ==UserScript==
// @name         Live-Lyric YouTube Bridge
// @namespace    https://github.com/live-lyric
// @version      1.1.0
// @description  유튜브 및 유튜브 뮤직 재생 정보를 Live-Lyric 로컬 가사 오버레이로 전송합니다.
// @match        https://www.youtube.com/*
// @match        https://music.youtube.com/*
// @grant        GM_xmlhttpRequest
// @grant        GM.xmlHttpRequest
// @connect      127.0.0.1
// @connect      localhost
// @run-at       document-idle
// ==/UserScript==

(function () {
  "use strict";

  const ENDPOINT = "__ENDPOINT__";
  const TAB_ID = "yt_" + Math.random().toString(36).slice(2, 10) + "_" + Date.now();
  const IS_YT_MUSIC = location.hostname === "music.youtube.com";

  const gmRequest =
    typeof GM_xmlhttpRequest === "function"
      ? GM_xmlhttpRequest
      : typeof GM !== "undefined" && typeof GM.xmlHttpRequest === "function"
      ? GM.xmlHttpRequest
      : null;

  let boundVideo = null;
  let lastSentAt = 0;
  let lastPathname = location.pathname;
  let wasActive = false;

  function sendPayload(payload) {
    const body = JSON.stringify(payload);
    if (payload.closed && typeof navigator !== "undefined" && typeof navigator.sendBeacon === "function") {
      try {
        navigator.sendBeacon(ENDPOINT, new Blob([body], { type: "text/plain;charset=UTF-8" }));
      } catch (_) {}
    }
    if (gmRequest) {
      try {
        gmRequest({
          method: "POST",
          url: ENDPOINT,
          headers: { "Content-Type": "application/json" },
          data: body,
          timeout: 1500,
          onerror: () => {},
          ontimeout: () => {},
        });
      } catch (_) {}
      return;
    }
    try {
      fetch(ENDPOINT, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body,
        keepalive: Boolean(payload.closed),
      }).catch(() => {});
    } catch (_) {}
  }

  function sendClosedIfNeeded(force = false) {
    if (!force && !wasActive) return;
    wasActive = false;
    sendPayload({ tab_id: TAB_ID, closed: true });
    lastSentAt = Date.now();
  }

  function isAdPlaying() {
    return Boolean(
      document.querySelector(".html5-video-player.ad-showing, .html5-video-player.ad-interrupting")
    );
  }

  function extractVideoUrl() {
    try {
      const u = new URL(location.href);
      const v = u.searchParams.get("v");
      if (v) {
        return `https://www.youtube.com/watch?v=${v}`;
      }
    } catch (_) {}

    if (IS_YT_MUSIC) {
      const link = document.querySelector("ytmusic-player-bar a[href*='watch?v=']");
      if (link && link.href) {
        return link.href;
      }
      return location.href;
    }
    return "";
  }

  function extractMetadata() {
    const ms = navigator.mediaSession && navigator.mediaSession.metadata;

    if (IS_YT_MUSIC) {
      let title = (ms && ms.title ? ms.title : "").trim();
      let artist = (ms && ms.artist ? ms.artist : "").trim();
      if (!title) {
        const tEl = document.querySelector("ytmusic-player-bar .title");
        title = tEl ? tEl.textContent.trim() : "";
      }
      if (!artist) {
        const aEl = document.querySelector("ytmusic-player-bar .byline");
        artist = aEl ? aEl.textContent.split("•")[0].trim() : "";
      }
      return { title, artist };
    }

    const domTitleEl = document.querySelector(
      "ytd-watch-metadata h1 yt-formatted-string, h1.ytd-watch-metadata yt-formatted-string"
    );
    const domArtistEl = document.querySelector(
      "ytd-watch-metadata ytd-channel-name a, #owner #channel-name a"
    );

    let title = domTitleEl ? domTitleEl.textContent.trim() : "";
    let artist = domArtistEl ? domArtistEl.textContent.trim() : "";

    if (!title && ms && ms.title) {
      title = ms.title.trim();
    }
    if (!title) {
      title = (document.title || "").replace(/^\\(\\d+\\)\\s*/, "").replace(/\\s*-\\s*YouTube$/i, "").trim();
    }
    if (!artist && ms && ms.artist) {
      artist = ms.artist.trim();
    }
    return { title, artist };
  }

  function findActiveVideo() {
    const videos = Array.from(document.querySelectorAll("video"));
    if (!videos.length) return null;
    const playing = videos.find((v) => !v.paused && !v.ended && v.readyState >= 2);
    if (playing) return playing;
    return videos.find((v) => v.readyState >= 1) || videos[0];
  }

  function pushState(force = false) {
    const now = Date.now();
    if (!force && now - lastSentAt < 250) return;

    if (!IS_YT_MUSIC && location.pathname !== "/watch") {
      sendClosedIfNeeded(true);
      return;
    }

    if (isAdPlaying()) {
      sendClosedIfNeeded();
      return;
    }

    const video = findActiveVideo();
    if (!video) {
      sendClosedIfNeeded();
      return;
    }

    const { title, artist } = extractMetadata();
    if (!title) {
      sendClosedIfNeeded();
      return;
    }

    const duration = Number.isFinite(video.duration) && video.duration > 0 ? video.duration : 0;
    const position = Number.isFinite(video.currentTime) && video.currentTime >= 0 ? video.currentTime : 0;
    const isPlaying = !video.paused && !video.ended && video.readyState >= 2;
    const playbackRate = Number.isFinite(video.playbackRate) && video.playbackRate > 0 ? video.playbackRate : 1.0;

    wasActive = true;
    sendPayload({
      tab_id: TAB_ID,
      url: extractVideoUrl(),
      title,
      artist,
      position,
      duration,
      is_playing: isPlaying,
      playback_rate: playbackRate,
      closed: false,
    });
    lastSentAt = now;
  }

  function ensureVideoListeners() {
    const video = findActiveVideo();
    if (!video || video === boundVideo) return;
    boundVideo = video;
    ["play", "pause", "seeked", "ratechange", "loadedmetadata", "ended"].forEach((ev) => {
      video.addEventListener(ev, () => pushState(true), { passive: true });
    });
    ["emptied", "abort"].forEach((ev) => {
      video.addEventListener(ev, () => sendClosedIfNeeded(), { passive: true });
    });
  }

  window.addEventListener("yt-navigate-start", () => {
    if (!IS_YT_MUSIC) {
      sendClosedIfNeeded();
    }
  });

  window.addEventListener("yt-navigate-finish", () => {
    lastPathname = location.pathname;
    if (!IS_YT_MUSIC && location.pathname !== "/watch") {
      sendClosedIfNeeded(true);
      return;
    }
    setTimeout(() => {
      ensureVideoListeners();
      pushState(true);
    }, 250);
  });

  const handleUnload = () => {
    sendClosedIfNeeded(true);
  };
  window.addEventListener("pagehide", handleUnload);
  window.addEventListener("beforeunload", handleUnload);

  setInterval(() => {
    if (location.pathname !== lastPathname) {
      lastPathname = location.pathname;
      if (!IS_YT_MUSIC && location.pathname !== "/watch") {
        sendClosedIfNeeded(true);
        return;
      }
    }
    ensureVideoListeners();
    const video = findActiveVideo();
    const playing = Boolean(video && !video.paused && !video.ended);
    const intervalMs = playing ? 1000 : 2500;
    if (Date.now() - lastSentAt >= intervalMs) {
      pushState(true);
    }
  }, 500);
})();
"""


_INSTALL_PAGE_HTML = """<!doctype html>
<html lang="ko">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Live-Lyric 유튜브 연동 스크립트 설치</title>
  <style>
    * { box-sizing: border-box; }
    body {
      margin: 0;
      min-height: 100vh;
      display: flex;
      align-items: center;
      justify-content: center;
      background: #0f141d;
      color: #e6edf3;
      font-family: "Noto Sans KR", "Malgun Gothic", "Segoe UI", sans-serif;
      padding: 24px;
    }
    .card {
      width: 100%;
      max-width: 560px;
      background: #161d2b;
      border: 1px solid #283548;
      border-radius: 14px;
      padding: 28px;
      box-shadow: 0 18px 40px rgba(0, 0, 0, 0.45);
    }
    h1 {
      margin: 0 0 8px;
      font-size: 22px;
      color: #f8fafc;
    }
    .subtitle {
      margin: 0 0 22px;
      font-size: 14px;
      color: #94a3b8;
      line-height: 1.5;
    }
    .step {
      background: #111723;
      border: 1px solid #243043;
      border-radius: 10px;
      padding: 16px 18px;
      margin-bottom: 14px;
    }
    .step-title {
      font-size: 15px;
      font-weight: 700;
      margin: 0 0 8px;
      color: #38bdf8;
    }
    .step p {
      margin: 0 0 12px;
      font-size: 13.5px;
      color: #cbd5e1;
      line-height: 1.55;
    }
    .btn-row {
      display: flex;
      flex-wrap: wrap;
      gap: 10px;
    }
    .btn {
      display: inline-block;
      text-decoration: none;
      padding: 9px 15px;
      border-radius: 8px;
      font-size: 13.5px;
      font-weight: 600;
      transition: background 0.15s, border-color 0.15s;
    }
    .btn-primary {
      background: #00b4e6;
      color: #06131c;
    }
    .btn-primary:hover {
      background: #38bdf8;
    }
    .btn-secondary {
      background: #1e293b;
      color: #e2e8f0;
      border: 1px solid #334155;
    }
    .btn-secondary:hover {
      border-color: #38bdf8;
      background: #273549;
    }
    .tip {
      margin-top: 14px;
      font-size: 12.5px;
      color: #94a3b8;
      line-height: 1.55;
    }
  </style>
</head>
<body>
  <main class="card">
    <h1>♪ Live-Lyric 유튜브 연동 설정</h1>
    <p class="subtitle">
      유튜브와 유튜브 뮤직 주소에서만 가사를 감지하고, 모음집(플리) 챕터를 더 정확하게 가져옵니다.
    </p>

    <section class="step">
      <div class="step-title">1단계. 유저스크립트 확장 설치 (이미 있으면 건너뛰기)</div>
      <p>사용 중인 브라우저에 Violentmonkey(또는 Tampermonkey)를 설치해 주세요.</p>
      <div class="btn-row">
        <a class="btn btn-secondary" href="https://addons.mozilla.org/firefox/addon/violentmonkey/" target="_blank" rel="noopener">Firefox용 Violentmonkey</a>
        <a class="btn btn-secondary" href="https://chromewebstore.google.com/detail/violentmonkey/jinjaccalgkegednnccohejagnlnfdag" target="_blank" rel="noopener">Chrome / Edge용 Violentmonkey</a>
      </div>
    </section>

    <section class="step">
      <div class="step-title">2단계. 유튜브 연동 스크립트 원클릭 설치</div>
      <p>아래 버튼을 누르면 Violentmonkey 설치 화면이 열립니다. <strong>설치 확인</strong>만 누르면 완료됩니다.</p>
      <div class="btn-row">
        <a class="btn btn-primary" href="__SCRIPT_URL__">유튜브 연동 스크립트 설치</a>
      </div>
    </section>

    <div class="tip">
      • 설치 후 열려 있는 유튜브 탭을 한 번 새로고침(F5)해 주세요.<br />
      • 트레이 메뉴에서 <strong>유튜브 연동만 감지</strong>를 켜면 다른 사이트 동영상은 완전히 무시됩니다.
    </div>
  </main>
</body>
</html>
"""


@dataclass
class _TabState:
    tab_id: str
    title: str
    artist: str
    video_url: str
    base_pos: float
    duration: float
    is_playing: bool
    playback_rate: float
    updated_mono: float


class YouTubeBridgeServer:
    """브라우저 유저스크립트(유튜브/유튜브 뮤직)로부터 재생 상태를 수신하는 로컬 HTTP 브릿지."""

    TAB_EXPIRE_SEC = 3.5
    CORS_HEADERS = {
        "Access-Control-Allow-Origin": "*",
        "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
        "Access-Control-Allow-Headers": "Content-Type",
    }

    def __init__(self, host: str = "127.0.0.1", port: int = 27272):
        self.host = host
        self.port = port
        self._logger = logging.getLogger("live_lyric.bridge")
        self._tabs: Dict[str, _TabState] = {}
        self._runner: Optional[web.AppRunner] = None
        self._site: Optional[web.TCPSite] = None
        self._started = False

    @property
    def is_running(self) -> bool:
        return self._started

    @property
    def install_url(self) -> str:
        return f"http://{self.host}:{self.port}/live_lyric_youtube.user.js"

    @property
    def install_page_url(self) -> str:
        return f"http://{self.host}:{self.port}/install"

    def get_userscript_code(self) -> str:
        endpoint = f"http://{self.host}:{self.port}/media"
        return _USERSCRIPT_TEMPLATE.replace("__ENDPOINT__", endpoint)

    def get_install_page_html(self) -> str:
        return _INSTALL_PAGE_HTML.replace("__SCRIPT_URL__", self.install_url)

    async def start(self) -> bool:
        if self._started:
            return True
        try:
            app = web.Application()
            app.router.add_route("OPTIONS", "/media", self._handle_options)
            app.router.add_get("/health", self._handle_health)
            app.router.add_get("/install", self._handle_install_page)
            app.router.add_get("/live_lyric_youtube.user.js", self._handle_userscript)
            app.router.add_post("/media", self._handle_media)

            runner = web.AppRunner(app, access_log=None)
            await runner.setup()
            site = web.TCPSite(runner, self.host, self.port)
            await site.start()

            self._runner = runner
            self._site = site
            self._started = True
            self._logger.info("유튜브 연동 브릿지 서버 시작: http://%s:%d/media", self.host, self.port)
            return True
        except Exception as e:
            self._logger.warning("유튜브 연동 브릿지 서버 시작 실패 (포트 %d): %s", self.port, e)
            return False

    async def stop(self):
        self._started = False
        if self._runner is not None:
            try:
                await self._runner.cleanup()
            except Exception:
                pass
            self._runner = None
            self._site = None

    async def _handle_options(self, _request: web.Request) -> web.Response:
        return web.Response(status=204, headers=self.CORS_HEADERS)

    async def _handle_health(self, _request: web.Request) -> web.Response:
        return web.json_response({"ok": True}, headers=self.CORS_HEADERS)

    async def _handle_install_page(self, _request: web.Request) -> web.Response:
        return web.Response(
            text=self.get_install_page_html(),
            content_type="text/html",
            charset="utf-8",
        )

    async def _handle_userscript(self, _request: web.Request) -> web.Response:
        return web.Response(
            text=self.get_userscript_code(),
            content_type="application/javascript",
            charset="utf-8",
            headers=self.CORS_HEADERS,
        )

    async def _handle_media(self, request: web.Request) -> web.Response:
        try:
            raw_text = await request.text()
            payload = json.loads(raw_text)
        except Exception:
            return web.json_response({"ok": False, "error": "invalid_json"}, status=400, headers=self.CORS_HEADERS)
        if not isinstance(payload, dict):
            return web.json_response({"ok": False, "error": "invalid_payload"}, status=400, headers=self.CORS_HEADERS)

        self.update_from_payload(payload)
        return web.json_response({"ok": True}, headers=self.CORS_HEADERS)

    def update_from_payload(self, payload: dict, now_mono: Optional[float] = None):
        now = time.monotonic() if now_mono is None else float(now_mono)
        tab_id = str(payload.get("tab_id") or "default").strip() or "default"

        if payload.get("closed"):
            self._tabs.pop(tab_id, None)
            return

        title = str(payload.get("title") or "").strip()
        if not title:
            self._tabs.pop(tab_id, None)
            return

        artist = str(payload.get("artist") or "").strip()
        video_url = str(payload.get("url") or "").strip()

        try:
            pos = max(0.0, float(payload.get("position") or 0.0))
        except Exception:
            pos = 0.0

        try:
            dur = max(0.0, float(payload.get("duration") or 0.0))
        except Exception:
            dur = 0.0

        try:
            rate = float(payload.get("playback_rate") or 1.0)
            if rate <= 0:
                rate = 1.0
        except Exception:
            rate = 1.0

        is_playing = bool(payload.get("is_playing"))

        self._tabs[tab_id] = _TabState(
            tab_id=tab_id,
            title=title,
            artist=artist,
            video_url=video_url,
            base_pos=pos,
            duration=dur,
            is_playing=is_playing,
            playback_rate=rate,
            updated_mono=now,
        )

    def _prune_expired(self, now: float):
        expired = [
            tid for tid, st in self._tabs.items()
            if (now - st.updated_mono) > self.TAB_EXPIRE_SEC
        ]
        for tid in expired:
            self._tabs.pop(tid, None)

    def get_current_track(self, now_mono: Optional[float] = None) -> Optional[TrackInfo]:
        now = time.monotonic() if now_mono is None else float(now_mono)
        self._prune_expired(now)
        if not self._tabs:
            return None

        # 재생 중인 탭을 최우선으로, 같으면 가장 최근 업데이트된 탭 선택
        playing_tabs = [st for st in self._tabs.values() if st.is_playing]
        pool = playing_tabs if playing_tabs else list(self._tabs.values())
        chosen = max(pool, key=lambda st: st.updated_mono)

        if chosen.is_playing:
            elapsed = max(0.0, now - chosen.updated_mono)
            est_pos = chosen.base_pos + elapsed * chosen.playback_rate
            if chosen.duration > 0:
                est_pos = min(est_pos, chosen.duration)
        else:
            est_pos = chosen.base_pos

        return TrackInfo(
            title=chosen.title,
            artist=chosen.artist,
            position=max(0.0, est_pos),
            is_playing=chosen.is_playing,
            duration=chosen.duration,
            video_url=chosen.video_url,
        )
