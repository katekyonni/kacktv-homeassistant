"""The TV's remote: press keys from Home Assistant."""
from __future__ import annotations

import asyncio
from collections.abc import Iterable
from typing import Any

from homeassistant.components.remote import ATTR_DELAY_SECS, ATTR_NUM_REPEATS, RemoteEntity
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import KackTVConfigEntry
from .api import KackTVError
from .const import KEYS
from .entity import KackTVEntity


async def async_setup_entry(hass: HomeAssistant, entry: KackTVConfigEntry,
                            async_add_entities: AddConfigEntryEntitiesCallback) -> None:
    async_add_entities([KackTVRemote(entry)])


class KackTVRemote(KackTVEntity, RemoteEntity):
    _attr_translation_key = "remote"

    def __init__(self, entry: KackTVConfigEntry) -> None:
        super().__init__(entry, "remote")

    @property
    def is_on(self) -> bool:
        return self.data.state.get("screen_on", True)

    async def async_turn_on(self, activity: str | None = None, **kwargs: Any) -> None:
        await self._send("screen", on=True)

    async def async_turn_off(self, activity: str | None = None, **kwargs: Any) -> None:
        await self._send("screen", on=False)

    async def async_send_command(self, command: Iterable[str], **kwargs: Any) -> None:
        """Commands are key names: up, down, left, right, select, back, home, play_pause."""
        keys = list(command)
        if unknown := [k for k in keys if k not in KEYS]:
            raise HomeAssistantError(f"Unknown keys {unknown}; use {', '.join(KEYS)}")
        delay = kwargs.get(ATTR_DELAY_SECS, 0.4)
        for _ in range(kwargs.get(ATTR_NUM_REPEATS, 1)):
            for key in keys:
                await self._send("key", key=key)
                await asyncio.sleep(delay)

    async def _send(self, command: str, **args: Any) -> None:
        try:
            await self.data.client.command(command, **args)
        except KackTVError as err:
            raise HomeAssistantError(f"KackTV: {err}") from err
