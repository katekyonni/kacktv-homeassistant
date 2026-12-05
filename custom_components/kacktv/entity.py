"""Common base for KackTV entities."""
from __future__ import annotations

from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import Entity

from . import KackTVConfigEntry
from .const import DOMAIN


class KackTVEntity(Entity):
    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, entry: KackTVConfigEntry, key: str) -> None:
        self.data = entry.runtime_data
        self._attr_unique_id = f"{self.data.device_id}-{key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, self.data.device_id)},
            name=entry.title,
            manufacturer="KackTV",
            model="KackTV",
        )

    async def async_added_to_hass(self) -> None:
        self.data.listeners.append(self.async_write_ha_state)
        self.async_on_remove(lambda: self.data.listeners.remove(self.async_write_ha_state))

    @property
    def available(self) -> bool:
        return self.data.available
