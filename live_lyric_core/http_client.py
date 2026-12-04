import socket
from typing import Optional

import aiohttp


class HttpClientManager:
    """앱 수명주기 동안 재사용하는 공용 aiohttp.ClientSession 관리자."""

    def __init__(self, headers: Optional[dict[str, str]] = None):
        self._headers = headers or {}
        self._session: Optional[aiohttp.ClientSession] = None

    def get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            connector = aiohttp.TCPConnector(family=socket.AF_INET)
            timeout = aiohttp.ClientTimeout(total=20, connect=5)
            self._session = aiohttp.ClientSession(
                connector=connector,
                timeout=timeout,
                headers=self._headers,
            )
        return self._session

    async def close(self):
        if self._session is not None and not self._session.closed:
            try:
                await self._session.close()
            except Exception:
                pass
        self._session = None
