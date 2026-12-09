"""A small async REST + websocket client for the test Home Assistant."""

from __future__ import annotations

import asyncio
import json
import time
from collections import deque

import aiohttp


class CommandError(RuntimeError):
    """Home Assistant refused a websocket command. ``code`` and ``reason`` are
    HA's own, e.g. ``invalid_format`` and the key that failed validation."""

    def __init__(self, msg_type: str, error: dict | None):
        error = error if isinstance(error, dict) else {}
        self.code = str(error.get("code") or "error")
        self.reason = str(error.get("message") or "no reason given")
        super().__init__(f"{msg_type} failed ({self.code}): {self.reason}")


class HA:
    def __init__(self, session: aiohttp.ClientSession, url: str, token: str):
        self.session = session
        self.url = url.rstrip("/")
        self.token = token
        self._ws = None
        self._id = 0
        self._events: deque[dict] = deque(maxlen=2000)
        self._listener: asyncio.Task | None = None

    @property
    def headers(self) -> dict:
        return {"Authorization": f"Bearer {self.token}"}

    async def rest(self, method: str, path: str, body=None):
        async with self.session.request(method, f"{self.url}{path}", json=body, headers=self.headers) as resp:
            text = await resp.text()
            if resp.status >= 400:
                raise RuntimeError(f"{method} {path} -> {resp.status}: {text[:300]}")
            return json.loads(text) if text else None

    # Websocket commands -----------------------------------------------------

    async def ws(self, msg_type: str, **payload):
        # One reconnect: HA drops idle connections (e.g. while the model is thinking).
        for attempt in (1, 2):
            try:
                return await self._ws_call(msg_type, payload)
            except (aiohttp.ClientError, ConnectionError, TypeError) as err:
                await self._close_ws()
                if attempt == 2:
                    raise RuntimeError(f"websocket {msg_type} failed after reconnect: {err}") from err

    async def _open(self):
        ws = await self.session.ws_connect(f"{self.url}/api/websocket", heartbeat=20)
        await ws.receive_json()  # auth_required
        await ws.send_json({"type": "auth", "access_token": self.token})
        reply = await ws.receive_json()
        if reply.get("type") != "auth_ok":
            await ws.close()
            raise RuntimeError(f"websocket auth failed: {reply.get('type')}")
        return ws

    async def _ws_call(self, msg_type: str, payload: dict):
        if self._ws is None or self._ws.closed:
            self._ws = await self._open()
        self._id += 1
        await self._ws.send_json({"id": self._id, "type": msg_type, **payload})
        while True:
            reply = await self._ws.receive_json()
            if reply.get("id") == self._id and reply.get("type") == "result":
                if not reply.get("success"):
                    raise CommandError(msg_type, reply.get("error"))
                return reply.get("result")

    async def _close_ws(self):
        if self._ws is not None:
            try:
                await self._ws.close()
            except (aiohttp.ClientError, ConnectionError):
                pass
            self._ws = None

    # Bus events -------------------------------------------------------------

    def start_event_capture(self) -> None:
        """Record every bus event on a connection of its own, reconnecting
        when HA restarts."""
        if self._listener is None:
            self._listener = asyncio.create_task(self._listen())

    async def _listen(self):
        while True:
            try:
                ws = await self._open()
                await ws.send_json({"id": 1, "type": "subscribe_events"})
                async for msg in ws:
                    if msg.type != aiohttp.WSMsgType.TEXT:
                        break
                    data = json.loads(msg.data)
                    if data.get("type") == "event":
                        event = data["event"]
                        self._events.append({"t": time.time(), "event_type": event.get("event_type"),
                                             "data": event.get("data"), "time_fired": event.get("time_fired")})
                await ws.close()
            except asyncio.CancelledError:
                raise
            except Exception:  # HA restarting or not up yet
                pass
            await asyncio.sleep(2)

    def events_since(self, since: float) -> list[dict]:
        return [e for e in self._events if e["t"] >= since]

    # Lifecycle --------------------------------------------------------------

    async def wait_running(self, timeout: float = 240) -> None:
        """Wait until HA answers the API and reports state RUNNING."""
        deadline = time.monotonic() + timeout
        last = None
        while time.monotonic() < deadline:
            try:
                config = await self.rest("GET", "/api/config")
                if config.get("state") == "RUNNING":
                    return
                last = config.get("state")
            except (RuntimeError, aiohttp.ClientError, ConnectionError, asyncio.TimeoutError) as err:
                last = err
            await asyncio.sleep(2)
        raise RuntimeError(f"Home Assistant not running after {timeout:.0f}s (last: {last})")

    async def close(self):
        if self._listener is not None:
            self._listener.cancel()
            try:
                await self._listener
            except (asyncio.CancelledError, Exception):
                pass
            self._listener = None
        await self._close_ws()
