// ==UserScript==
// @name         Live-Lyric YouTube Bridge
// @namespace    https://github.com/live-lyric
// @version      1.0.0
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

  const ENDPOINT = "http://127.0.0.1:27272/media";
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

  function sendPayload(payload) {
    const body = JSON.stringify(payload);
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

    // 일반 YouTube (/watch)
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
      title = (document.title || "").replace(/^\(\d+\)\s*/, "").replace(/\s*-\s*YouTube$/i, "").trim();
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

    // 일반 YouTube 홈 화면 자동 미리보기 등은 제외하고 실제 영상 시청 페이지(/watch)만 추적
    if (!IS_YT_MUSIC && location.pathname !== "/watch") {
      sendPayload({ tab_id: TAB_ID, closed: true });
      lastSentAt = now;
      return;
    }

    if (isAdPlaying()) return;

    const video = findActiveVideo();
    if (!video) return;

    const { title, artist } = extractMetadata();
    if (!title) return;

    const duration = Number.isFinite(video.duration) && video.duration > 0 ? video.duration : 0;
    const position = Number.isFinite(video.currentTime) && video.currentTime >= 0 ? video.currentTime : 0;
    const isPlaying = !video.paused && !video.ended && video.readyState >= 2;
    const playbackRate = Number.isFinite(video.playbackRate) && video.playbackRate > 0 ? video.playbackRate : 1.0;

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
  }

  window.addEventListener("yt-navigate-finish", () => {
    setTimeout(() => {
      ensureVideoListeners();
      pushState(true);
    }, 300);
  });

  const handleUnload = () => {
    sendPayload({ tab_id: TAB_ID, closed: true });
  };
  window.addEventListener("pagehide", handleUnload);
  window.addEventListener("beforeunload", handleUnload);

  setInterval(() => {
    ensureVideoListeners();
    const video = findActiveVideo();
    const playing = Boolean(video && !video.paused && !video.ended);
    const intervalMs = playing ? 1000 : 3000;
    if (Date.now() - lastSentAt >= intervalMs) {
      pushState(true);
    }
  }, 500);
})();
