"""KackTV: the TV operating system as media player, remote and notification target."""
from __future__ import annotations

import asyncio
import base64
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import voluptuous as vol

from homeassistant.components.camera import async_get_image
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_PORT, Platform
from homeassistant.core import HomeAssistant, ServiceCall, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady, ServiceValidationError
from homeassistant.helpers import config_validation as cv, device_registry as dr
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import KackTVAuthError, KackTVClient, KackTVError
from .assist import async_setup_assist
from .const import CONF_TOKEN, DOMAIN
from .voice_key import async_track_voice_key

PLATFORMS = [Platform.MEDIA_PLAYER, Platform.NOTIFY, Platform.REMOTE]

SEND_NOTIFICATION_SCHEMA = vol.Schema({
    vol.Required("device_id"): cv.string,
    vol.Optional("title", default=""): cv.string,
    vol.Required("message"): cv.string,
    vol.Optional("image_url"): cv.url,
    vol.Optional("camera_entity"): cv.entity_id,
    vol.Optional("duration", default=0): vol.All(vol.Coerce(int), vol.Range(min=0, max=600)),
})


@dataclass
class KackTVData:
    """A TV: its client, the latest state and who wants to hear about changes."""

    client: KackTVClient
    device_id: str
    state: dict = field(default_factory=dict)
    available: bool = False
    listeners: list[Callable[[], None]] = field(default_factory=list)
    task: asyncio.Task | None = None
    notify: Any = None  # the notify entity, set when it is added

    @callback
    def update(self, state: dict) -> None:
        self.state = state
        self._notify()

    @callback
    def connection(self, up: bool) -> None:
        self.available = up
        self._notify()

    def _notify(self) -> None:
        for listener in list(self.listeners):
            listener()


type KackTVConfigEntry = ConfigEntry[KackTVData]


async def async_setup_entry(hass: HomeAssistant, entry: KackTVConfigEntry) -> bool:
    client = KackTVClient(async_get_clientsession(hass), entry.data[CONF_HOST],
                          entry.data[CONF_PORT], entry.data[CONF_TOKEN])
    try:
        state = await client.state()
    except KackTVAuthError as err:
        raise ConfigEntryAuthFailed("The TV no longer accepts the token") from err
    except KackTVError as err:
        raise ConfigEntryNotReady(f"Cannot reach the TV: {err}") from err

    data = KackTVData(client=client, device_id=entry.unique_id or entry.entry_id, state=state, available=True)
    entry.runtime_data = data

    async def listen() -> None:
        try:
            await client.listen(data.update, data.connection)
        except KackTVAuthError:
            entry.async_start_reauth(hass)

    data.task = entry.async_create_background_task(hass, listen(), f"{DOMAIN} events")
    # The TV's voice assistant (ESPHome): enter its encryption key for the user.
    entry.async_on_unload(async_track_voice_key(hass, client, entry.title))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    _register_services(hass)
    # Voice control (Assist): search YouTube, open apps, play music.
    await async_setup_assist(hass)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: KackTVConfigEntry) -> bool:
    if entry.runtime_data.task:
        entry.runtime_data.task.cancel()
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


def _register_services(hass: HomeAssistant) -> None:
    if hass.services.has_service(DOMAIN, "send_notification"):
        return

    async def send_notification(call: ServiceCall) -> None:
        device = dr.async_get(hass).async_get(call.data["device_id"])
        entry = next((e for e in hass.config_entries.async_loaded_entries(DOMAIN)
                      if device and e.entry_id == device.config_entry_id), None)
        if entry is None:
            raise ServiceValidationError("Not a KackTV device that is set up")
        extra: dict[str, Any] = {"duration": call.data["duration"]}
        if camera := call.data.get("camera_entity"):
            image = await async_get_image(hass, camera)
            extra["image"] = base64.b64encode(image.content).decode()
        elif url := call.data.get("image_url"):
            extra["image_url"] = url
        notify = entry.runtime_data.notify
        if notify is None:
            raise ServiceValidationError("The notification entity of this TV is not available")
        await notify.async_send_rich(call.data["message"], call.data["title"], **extra)

    hass.services.async_register(DOMAIN, "send_notification", send_notification, SEND_NOTIFICATION_SCHEMA)
