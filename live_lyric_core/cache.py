import json
import logging
import os
import sqlite3
import time
from typing import Any, Optional

from .config import get_app_data_dir


class DiskCache:
    """SQLite 기반 영구 캐시 (가사 · 유튜브 챕터 · 외국어 번역/발음)."""

    DEFAULT_TTLS = {
        "lyrics": 30 * 86400,
        "chapters": 14 * 86400,
        "translations": 30 * 86400,
    }

    def __init__(self, db_path: Optional[str] = None):
        self._logger = logging.getLogger("live_lyric.cache")
        if db_path is None:
            db_path = os.path.join(get_app_data_dir(), "cache.sqlite3")
        self.db_path = db_path
        self._conn: Optional[sqlite3.Connection] = None
        self._init_db()

    def _init_db(self):
        try:
            parent = os.path.dirname(os.path.abspath(self.db_path))
            if parent:
                os.makedirs(parent, exist_ok=True)
            self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS kv_cache (
                    namespace TEXT NOT NULL,
                    key TEXT NOT NULL,
                    value TEXT NOT NULL,
                    updated_at REAL NOT NULL,
                    PRIMARY KEY (namespace, key)
                )
                """
            )
            self._conn.commit()
        except Exception as e:
            self._logger.warning("디스크 캐시 초기화 실패: %s", e)
            self._conn = None

    def get(self, namespace: str, key: str, ttl_sec: Optional[float] = None) -> Optional[Any]:
        if self._conn is None:
            return None
        ttl = ttl_sec if ttl_sec is not None else self.DEFAULT_TTLS.get(namespace, 30 * 86400)
        try:
            cur = self._conn.execute(
                "SELECT value, updated_at FROM kv_cache WHERE namespace = ? AND key = ?",
                (namespace, key),
            )
            row = cur.fetchone()
            if row is None:
                return None
            raw_val, updated_at = row
            if ttl > 0 and (time.time() - float(updated_at)) > ttl:
                self._conn.execute(
                    "DELETE FROM kv_cache WHERE namespace = ? AND key = ?",
                    (namespace, key),
                )
                self._conn.commit()
                return None
            return json.loads(raw_val)
        except Exception as e:
            self._logger.debug("디스크 캐시 조회 실패(%s): %s", namespace, e)
            return None

    def set(self, namespace: str, key: str, value: Any):
        if self._conn is None:
            return
        try:
            raw_val = json.dumps(value, ensure_ascii=False)
            self._conn.execute(
                """
                INSERT INTO kv_cache (namespace, key, value, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(namespace, key) DO UPDATE SET
                    value = excluded.value,
                    updated_at = excluded.updated_at
                """,
                (namespace, key, raw_val, time.time()),
            )
            self._conn.commit()
        except Exception as e:
            self._logger.debug("디스크 캐시 저장 실패(%s): %s", namespace, e)

    def close(self):
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                pass
            self._conn = None
