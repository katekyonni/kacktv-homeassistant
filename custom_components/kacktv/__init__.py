"""KackTV: the TV operating system as media player, remote and notification target."""
from __future__ import annotations

import asyncio
import base64
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import voluptuous as vol

from homeassistant.components.camera import async_get_image
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_PORT, Platform
from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse, callback
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryNotReady,
    HomeAssistantError,
    ServiceValidationError,
)
from homeassistant.helpers import config_validation as cv, device_registry as dr
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import KackTVAuthError, KackTVClient, KackTVError
from .assist import async_setup_assist
from .camera_stream import SOURCES, FrigateBoxesView, async_frigate_clip, async_stream_url
from .const import CONF_TOKEN, CONF_WAKE_ON_LAN, DOMAIN
from .voice_key import async_track_voice_key

PLATFORMS = [Platform.MEDIA_PLAYER, Platform.NOTIFY, Platform.REMOTE, Platform.UPDATE]

SHOW_CAMERA_SCHEMA = vol.Schema({
    vol.Required("device_id"): cv.string,
    vol.Optional("camera_entity"): cv.entity_id,
    vol.Optional("url"): cv.string,
    vol.Optional("title"): cv.string,
    vol.Optional("duration", default=60): vol.All(vol.Coerce(int), vol.Range(min=0, max=3600)),
    vol.Optional("turn_on", default=False): cv.boolean,
    vol.Optional("source", default="auto"): vol.In(SOURCES),
    vol.Optional("corner", default=False): cv.boolean,
})
SHOW_FRIGATE_CLIP_SCHEMA = vol.Schema({
    vol.Required("device_id"): cv.string,
    vol.Required("camera_entity"): cv.entity_id,
    vol.Optional("label"): cv.string,
    vol.Optional("event_id"): cv.string,
    vol.Optional("turn_on", default=False): cv.boolean,
})
CLOSE_CAMERA_SCHEMA = vol.Schema({vol.Required("device_id"): cv.string})

SLEEP_TIMER_SCHEMA = vol.Schema({
    vol.Required("device_id"): cv.string,
    vol.Required("minutes"): vol.All(vol.Coerce(int), vol.Range(min=0, max=240)),
})

SEND_NOTIFICATION_SCHEMA = vol.Schema({
    vol.Required("device_id"): cv.string,
    vol.Optional("title", default=""): cv.string,
    vol.Required("message"): cv.string,
    vol.Optional("image_url"): cv.url,
    vol.Optional("camera_entity"): cv.entity_id,
    vol.Optional("duration", default=0): vol.All(vol.Coerce(int), vol.Range(min=0, max=600)),
    # Buttons: the event kacktv_notification_action tells which was chosen
    # (with the tag as "notification").
    vol.Optional("actions"): vol.All(cv.ensure_list, vol.Length(max=3), [vol.Schema({
        vol.Required("action"): cv.string, vol.Required("title"): cv.string})]),
    vol.Optional("tag"): cv.string,
})
EVENT_NOTIFICATION_ACTION = "kacktv_notification_action"
LISTEN_RESTART = 30  # seconds before following a TV again after the listening died

_LOGGER = logging.getLogger(__name__)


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
    wake_on_lan: dict | None = None  # {mac, broadcast} while it is on at the TV
    on_wake_change: Callable[[dict | None], None] | None = None

    @callback
    def update(self, state: dict) -> None:
        self.state = state
        wake = state.get("wake_on_lan") if isinstance(state.get("wake_on_lan"), dict) else None
        if wake != self.wake_on_lan:
            self.wake_on_lan = wake
            if self.on_wake_change:
                self.on_wake_change(wake)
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
    wake = entry.data.get(CONF_WAKE_ON_LAN)
    try:
        state = await client.state()
        available = True
    except KackTVAuthError as err:
        raise ConfigEntryAuthFailed("The TV no longer accepts the token") from err
    except KackTVError as err:
        # Asleep or off: with Wake on LAN it can still be turned on.
        if not wake:
            raise ConfigEntryNotReady(f"Cannot reach the TV: {err}") from err
        state, available = {}, False

    data = KackTVData(client=client, device_id=entry.unique_id or entry.entry_id, state=state,
                      available=available, wake_on_lan=wake)
    if available:
        data.update(state)
    entry.runtime_data = data

    @callback
    def remember_wake(wake: dict | None) -> None:
        """Keeps how to wake the TV (or forgets it when Wake on LAN is off)."""
        new = {k: v for k, v in entry.data.items() if k != CONF_WAKE_ON_LAN}
        if wake:
            new[CONF_WAKE_ON_LAN] = wake
        if new != dict(entry.data):
            hass.config_entries.async_update_entry(entry, data=new)

    data.on_wake_change = remember_wake
    if available:
        remember_wake(data.wake_on_lan)

    @callback
    def on_event(event: dict) -> None:
        """A button of a notification chosen on the TV (action None: closed
        with Back or timed out): the event kacktv_notification_action."""
        if event.get("event") != "notification_action":
            return
        device = dr.async_get(hass).async_get_device(identifiers={(DOMAIN, data.device_id)})
        hass.bus.async_fire(EVENT_NOTIFICATION_ACTION, {
            "device_id": device.id if device else None, "tv": entry.title,
            "notification": event.get("notification"), "action": event.get("action")})

    async def listen() -> None:
        """Follows the TV until unloaded. Should the listening end anyway,
        its entities become unavailable (not stale) and it starts again."""
        while True:
            try:
                await client.listen(data.update, data.connection, on_event)
            except KackTVAuthError:
                data.connection(False)
                entry.async_start_reauth(hass)
                return
            except Exception:
                _LOGGER.exception("KackTV events of %s stopped, restarting", entry.title)
            data.connection(False)
            await asyncio.sleep(LISTEN_RESTART)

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

    def tv_entry(device_id: str) -> KackTVConfigEntry:
        device = dr.async_get(hass).async_get(device_id)
        entry = next((e for e in hass.config_entries.async_loaded_entries(DOMAIN)
                      if device and e.entry_id in device.config_entries), None)
        if entry is None:
            raise ServiceValidationError("Not a KackTV device that is set up")
        return entry

    async def show_camera(call: ServiceCall) -> ServiceResponse:
        entry = tv_entry(call.data["device_id"])
        camera = call.data.get("camera_entity")
        url = call.data.get("url")
        if not camera and not url:
            raise ServiceValidationError("Give a camera or a stream address")
        if not url:
            url = await async_stream_url(hass, camera, call.data["source"])
        title = call.data.get("title")
        if not title and camera and (state := hass.states.get(camera)):
            title = state.name
        try:
            answer = await entry.runtime_data.client.command(
                "camera", url=url, title=title or "", seconds=call.data["duration"],
                turn_on=call.data["turn_on"], corner=call.data["corner"])
        except KackTVError as err:
            raise HomeAssistantError(f"KackTV: {err}") from err
        return {"shown": bool(answer.get("shown")), "reason": answer.get("reason", "")}

    async def show_frigate_clip(call: ServiceCall) -> ServiceResponse:
        entry = tv_entry(call.data["device_id"])
        url, title = await async_frigate_clip(hass, call.data["camera_entity"], call.data.get("label"),
                                              call.data.get("event_id"))
        try:
            answer = await entry.runtime_data.client.command(
                "camera", url=url, title=title, seconds=0, turn_on=call.data["turn_on"], live=False)
        except KackTVError as err:
            raise HomeAssistantError(f"KackTV: {err}") from err
        return {"shown": bool(answer.get("shown")), "reason": answer.get("reason", ""), "title": title}

    async def close_camera(call: ServiceCall) -> None:
        entry = tv_entry(call.data["device_id"])
        try:
            await entry.runtime_data.client.command("camera_close")
        except KackTVError as err:
            raise HomeAssistantError(f"KackTV: {err}") from err

    hass.services.async_register(DOMAIN, "show_camera", show_camera, SHOW_CAMERA_SCHEMA,
                                 supports_response=SupportsResponse.OPTIONAL)
    hass.services.async_register(DOMAIN, "show_frigate_clip", show_frigate_clip, SHOW_FRIGATE_CLIP_SCHEMA,
                                 supports_response=SupportsResponse.OPTIONAL)
    hass.services.async_register(DOMAIN, "close_camera", close_camera, CLOSE_CAMERA_SCHEMA)

    async def sleep_timer(call: ServiceCall) -> None:
        entry = tv_entry(call.data["device_id"])
        try:
            await entry.runtime_data.client.command("sleep_timer", minutes=call.data["minutes"])
        except KackTVError as err:
            raise HomeAssistantError(f"KackTV: {err}") from err

    hass.services.async_register(DOMAIN, "sleep_timer", sleep_timer, SLEEP_TIMER_SCHEMA)
    # Frigate's live view with boxes, for the TV (source "frigate_boxes").
    hass.http.register_view(FrigateBoxesView(hass))

    async def send_notification(call: ServiceCall) -> None:
        entry = tv_entry(call.data["device_id"])
        extra: dict[str, Any] = {"duration": call.data["duration"]}
        if call.data.get("actions"):
            extra["actions"] = call.data["actions"]
        if call.data.get("tag"):
            extra["tag"] = call.data["tag"]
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
