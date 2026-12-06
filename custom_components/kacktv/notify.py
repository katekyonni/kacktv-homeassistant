"""Notifications on the TV screen (top right, like tvOS)."""
from __future__ import annotations

from homeassistant.components.notify import NotifyEntity
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import KackTVConfigEntry
from .api import KackTVError
from .entity import KackTVEntity


async def async_setup_entry(hass: HomeAssistant, entry: KackTVConfigEntry,
                            async_add_entities: AddConfigEntryEntitiesCallback) -> None:
    async_add_entities([KackTVNotify(entry)])


class KackTVNotify(KackTVEntity, NotifyEntity):
    """notify.send_message; kacktv.send_notification also takes images.

    The entity's state is the time of the last notification, for both.
    """

    _attr_translation_key = "notifications"

    def __init__(self, entry: KackTVConfigEntry) -> None:
        super().__init__(entry, "notify")
        self._extra: dict = {}
        entry.runtime_data.notify = self

    async def async_send_message(self, message: str, title: str | None = None) -> None:
        extra, self._extra = self._extra, {}
        try:
            await self.data.client.notify(title=title or "", message=message, **extra)
        except KackTVError as err:
            raise HomeAssistantError(f"KackTV: {err}") from err

    async def async_send_rich(self, message: str, title: str, **extra) -> None:
        """A notification with image or duration (kacktv.send_notification).
        Goes through NotifyEntity so that the entity's state is updated."""
        self._extra = extra
        await self._async_send_message(message=message, title=title)
