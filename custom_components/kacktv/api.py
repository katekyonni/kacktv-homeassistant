"""Client for the KackTV API (kacktvd on the TV)."""
from __future__ import annotations

import asyncio
import json
import logging
import socket
from collections.abc import Callable
from typing import Any

import aiohttp

_LOGGER = logging.getLogger(__name__)


class KackTVError(Exception):
    """Request failed."""


class KackTVAuthError(KackTVError):
    """The token is missing or no longer valid."""


def magic_packet(mac: str) -> bytes:
    """A Wake on LAN packet: six 0xFF, then the MAC address 16 times."""
    raw = bytes.fromhex(mac.replace(":", "").replace("-", ""))
    if len(raw) != 6:
        raise ValueError(f"not a MAC address: {mac}")
    return b"\xff" * 6 + raw * 16


def send_magic_packet(mac: str, broadcast: str | None = None) -> None:
    """Sends it to the network's broadcast address and to everyone (ports 9 and 7)."""
    packet = magic_packet(mac)
    targets = {address for address in (broadcast, "255.255.255.255") if address}
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        for address in targets:
            for port in (9, 7):
                try:
                    sock.sendto(packet, (address, port))
                except OSError as err:
                    _LOGGER.debug("Wake on LAN to %s:%s: %s", address, port, err)


class KackTVClient:
    """Talks to one TV."""

    def __init__(self, session: aiohttp.ClientSession, host: str, port: int, token: str | None = None) -> None:
        self._session = session
        if ":" in host and not host.startswith("["):  # IPv6 address
            host = f"[{host}]"
        self.base = f"http://{host}:{port}/api"
        self.token = token
        self._retry = asyncio.Event()  # reconnect now (the TV was just woken)

    def retry_now(self) -> None:
        self._retry.set()

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token}"} if self.token else {}

    async def _request(self, method: str, path: str, body: dict | None = None) -> Any:
        try:
            async with self._session.request(
                method, self.base + path, json=body, headers=self._headers(),
                timeout=aiohttp.ClientTimeout(total=10),
            ) as response:
                if response.status == 401:
                    raise KackTVAuthError(await response.text())
                if response.status >= 400:
                    raise KackTVError(f"{response.status}: {await response.text()}")
                if response.content_type == "application/json":
                    return await response.json()
                return await response.read()
        except (aiohttp.ClientError, asyncio.TimeoutError) as err:
            raise KackTVError(str(err)) from err

    async def info(self) -> dict:
        return await self._request("GET", "/info")

    async def pair_start(self, client: str) -> dict:
        return await self._request("POST", "/pair/start", {"client": client})

    async def pair_finish(self, code: str) -> dict:
        return await self._request("POST", "/pair/finish", {"code": code})

    async def state(self) -> dict:
        return await self._request("GET", "/state")

    async def command(self, command: str, **args: Any) -> dict:
        """Runs a command on the TV; its answer ({"ok": true, …})."""
        result = await self._request("POST", "/command", {"command": command, **args})
        return result if isinstance(result, dict) else {}

    async def notify(self, **args: Any) -> None:
        await self._request("POST", "/notify", args)

    async def voice(self) -> dict:
        """The voice assistant's ESPHome MAC and encryption key."""
        return await self._request("GET", "/voice")

    async def art(self) -> tuple[bytes, str]:
        """Cover of what is playing when it is a local file on the TV."""
        try:
            async with self._session.get(self.base + "/art", headers=self._headers(),
                                         timeout=aiohttp.ClientTimeout(total=10)) as response:
                if response.status >= 400:
                    raise KackTVError(f"{response.status}")
                return await response.read(), response.content_type
        except (aiohttp.ClientError, asyncio.TimeoutError) as err:
            raise KackTVError(str(err)) from err

    async def listen(self, on_state: Callable[[dict], None], on_connection: Callable[[bool], None],
                     on_event: Callable[[dict], None] | None = None) -> None:
        """Follows /api/events until cancelled, reconnecting with backoff.
        Messages with "event" (a notification's button chosen) go to on_event;
        TVs before them ignore ?events=1 and send only states."""
        delay = 2
        while True:
            try:
                async with self._session.ws_connect(
                    self.base + "/events?events=1", headers=self._headers(), heartbeat=30,
                ) as ws:
                    delay = 2
                    on_connection(True)
                    async for msg in ws:
                        if msg.type == aiohttp.WSMsgType.TEXT:
                            message = json.loads(msg.data)
                            if "event" in message:
                                if on_event:
                                    on_event(message)
                            else:
                                on_state(message)
                        elif msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                            break
            except aiohttp.WSServerHandshakeError as err:
                if err.status == 401:
                    on_connection(False)
                    raise KackTVAuthError("token rejected") from err
                _LOGGER.debug("KackTV events: %s", err)
            except (aiohttp.ClientError, asyncio.TimeoutError, ConnectionError) as err:
                _LOGGER.debug("KackTV events: %s", err)
            on_connection(False)
            try:
                await asyncio.wait_for(self._retry.wait(), delay)
                delay = 2
            except asyncio.TimeoutError:
                delay = min(delay * 2, 60)
            self._retry.clear()
