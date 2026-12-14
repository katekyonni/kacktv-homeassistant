"""Whether a new KackTV version is out, and installing it: the TV downloads
it and restarts into it at once, unless something plays (then it installs
with the TV's nightly restart). The TV also updates itself at night."""
from __future__ import annotations

from typing import Any

from homeassistant.components.update import UpdateDeviceClass, UpdateEntity, UpdateEntityFeature
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import KackTVConfigEntry
from .api import KackTVError
from .entity import KackTVEntity

RELEASE_URL = "https://github.com/katekyonni/kacktv/commits/main"


async def async_setup_entry(hass: HomeAssistant, entry: KackTVConfigEntry,
                            async_add_entities: AddConfigEntryEntitiesCallback) -> None:
    async_add_entities([KackTVUpdate(entry)])


class KackTVUpdate(KackTVEntity, UpdateEntity):
    _attr_translation_key = "update"
    _attr_device_class = UpdateDeviceClass.FIRMWARE
    _attr_supported_features = UpdateEntityFeature.INSTALL | UpdateEntityFeature.PROGRESS
    _attr_title = "KackTV"
    _attr_release_url = RELEASE_URL

    def __init__(self, entry: KackTVConfigEntry) -> None:
        super().__init__(entry, "update")

    @property
    def _update(self) -> dict | None:
        """{installed, latest, restart, updating, percent} from the TV (newer TVs only)."""
        update = self.data.state.get("update")
        return update if isinstance(update, dict) and update.get("installed") else None

    @property
    def available(self) -> bool:
        return super().available and self._update is not None

    @property
    def installed_version(self) -> str | None:
        return self._update["installed"] if self._update else None

    @property
    def latest_version(self) -> str | None:
        return self._update.get("latest") if self._update else None

    @property
    def in_progress(self) -> bool:
        return bool(self._update and self._update.get("updating"))

    @property
    def update_percentage(self) -> int | None:
        return self._update.get("percent") if self.in_progress else None

    @property
    def release_summary(self) -> str | None:
        if not self._update or self._update.get("latest") == self._update.get("installed"):
            return None
        if self._update.get("restart"):
            return ("Downloaded: installs when the TV restarts. Install restarts it now "
                    "if nothing plays; otherwise the TV restarts into it at night.")
        return ("Install downloads it and restarts the TV if nothing plays. "
                "With automatic updates on, the TV also installs it at night.")

    async def async_install(self, version: str | None, backup: bool, **kwargs: Any) -> None:
        """Starts the update on the TV; its progress comes with the TV's state."""
        try:
            await self.data.client.command("update")
        except KackTVError as err:
            raise HomeAssistantError(f"KackTV: {err}") from err

    def version_is_newer(self, latest_version: str, installed_version: str) -> bool:
        # Versions are build date and commit: the TV only reports a newer one.
        return latest_version != installed_version
