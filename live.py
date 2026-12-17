"""Live updates: every open dashboard gets all tables (GV accounts and clients) whenever one changes.

Message: {"type": "snapshot", "accounts": [...], "clients": [...]}.
Changes are noticed two ways: the API routes call `changed()` right after they write, and a
watcher checks the data files once a second, so edits made outside the web app (for example
a script that adds rows) reach every browser too.
"""
from __future__ import annotations

import asyncio
import json
from urllib.parse import urlsplit

from fastapi import WebSocket

from auth import COOKIE_NAME, token_user

CLOSE_LOGIN_REQUIRED = 4401  # the browser goes to the login page when it sees this
CLOSE_BAD_ORIGIN = 4403
WATCH_SECONDS = 1.0
REAUTH_EVERY = 15  # watcher ticks between session re-checks (password changed, user removed, expired)


def same_origin(websocket: WebSocket) -> bool:
    """Refuse connections opened by pages on other sites (cross-site WebSocket hijacking)."""
    origin = websocket.headers.get("origin")
    if not origin:
        return True  # not a browser; the session cookie is still required
    return urlsplit(origin).netloc.lower() == (websocket.headers.get("host") or "").lower()


class LiveHub:
    def __init__(self, stores: dict) -> None:
        self.stores = stores  # name in the message -> RowStore
        self.clients: dict[WebSocket, str] = {}  # socket -> session token it connected with
        self._seen_mtime: tuple[int, ...] | None = None
        self._lock = asyncio.Lock()

    def _mtime(self) -> tuple[int, ...]:
        stamps = []
        for store in self.stores.values():
            try:
                stamps.append(store.path.stat().st_mtime_ns)
            except FileNotFoundError:
                stamps.append(0)
        return tuple(stamps)

    def _snapshot(self) -> str:
        payload = {"type": "snapshot", **{name: store.all() for name, store in self.stores.items()}}
        return json.dumps(payload, ensure_ascii=False)

    async def serve(self, websocket: WebSocket) -> None:
        await websocket.accept()
        token = websocket.cookies.get(COOKIE_NAME)
        if not same_origin(websocket):
            await websocket.close(code=CLOSE_BAD_ORIGIN)
            return
        if token_user(token) is None:
            await websocket.close(code=CLOSE_LOGIN_REQUIRED)
            return
        self.clients[websocket] = token
        try:
            await websocket.send_text(self._snapshot())
            while True:  # the browser only sends keep-alive pings; nothing to do with them
                await websocket.receive_text()
        except Exception:
            pass
        finally:
            self.clients.pop(websocket, None)

    async def _drop_signed_out(self) -> None:
        for websocket, token in list(self.clients.items()):
            if token_user(token) is None:
                self.clients.pop(websocket, None)
                try:
                    await websocket.close(code=CLOSE_LOGIN_REQUIRED)
                except Exception:
                    pass

    async def changed(self) -> None:
        """Send the current account list to every signed-in browser."""
        async with self._lock:
            self._seen_mtime = self._mtime()
            await self._drop_signed_out()
            if not self.clients:
                return
            payload = self._snapshot()
            for websocket in list(self.clients):
                try:
                    await websocket.send_text(payload)
                except Exception:
                    self.clients.pop(websocket, None)

    async def watch(self) -> None:
        self._seen_mtime = self._mtime()
        tick = 0
        while True:
            await asyncio.sleep(WATCH_SECONDS)
            tick += 1
            if self._mtime() != self._seen_mtime:
                await self.changed()
            elif tick % REAUTH_EVERY == 0:
                async with self._lock:
                    await self._drop_signed_out()
