"""The TV as a media player: app in front, what is playing, controls."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from homeassistant.components.media_player import (
    MediaPlayerDeviceClass,
    MediaPlayerEntity,
    MediaPlayerEntityFeature as F,
    MediaPlayerState,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import KackTVConfigEntry
from .api import KackTVError, send_magic_packet
from .entity import KackTVEntity

BASE = (F.TURN_ON | F.TURN_OFF | F.SELECT_SOURCE | F.PLAY | F.PAUSE | F.STOP
        | F.NEXT_TRACK | F.PREVIOUS_TRACK)
STATUS = {"playing": MediaPlayerState.PLAYING, "paused": MediaPlayerState.PAUSED}


async def async_setup_entry(hass: HomeAssistant, entry: KackTVConfigEntry,
                            async_add_entities: AddConfigEntryEntitiesCallback) -> None:
    async_add_entities([KackTVMediaPlayer(entry)])


SOUND_NORMAL = "Normal"
SOUND_BOOST = "Boost voices"


class KackTVMediaPlayer(KackTVEntity, MediaPlayerEntity):
    _attr_name = None  # the device's name
    _attr_device_class = MediaPlayerDeviceClass.TV

    def __init__(self, entry: KackTVConfigEntry) -> None:
        super().__init__(entry, "media_player")

    @property
    def _state(self) -> dict:
        return self.data.state

    @property
    def _media(self) -> dict:
        return self._state.get("media") or {}

    @property
    def available(self) -> bool:
        # Asleep or off, it can still be turned on with Wake on LAN.
        return self.data.available or bool(self.data.wake_on_lan)

    @property
    def state(self) -> MediaPlayerState:
        if not self.data.available or not self._state.get("screen_on", True):
            return MediaPlayerState.OFF
        if status := STATUS.get(self._media.get("status", "")):
            return status
        return MediaPlayerState.ON if self._state.get("app") else MediaPlayerState.IDLE

    @property
    def supported_features(self) -> F:
        features = BASE
        if self._media.get("can_seek"):
            features |= F.SEEK
        if self._state.get("volume"):  # only for headphones and speakers, not HDMI
            features |= F.VOLUME_SET | F.VOLUME_STEP | F.VOLUME_MUTE
        if "voice_boost" in self._state:  # KackTV with boost voices
            features |= F.SELECT_SOUND_MODE
        return features

    # Boost voices: voices clearer, quiet scenes louder, loud scenes quieter.
    @property
    def sound_mode_list(self) -> list[str]:
        return [SOUND_NORMAL, SOUND_BOOST]

    @property
    def sound_mode(self) -> str | None:
        if "voice_boost" not in self._state:
            return None
        return SOUND_BOOST if self._state["voice_boost"] else SOUND_NORMAL

    async def async_select_sound_mode(self, sound_mode: str) -> None:
        if sound_mode not in (SOUND_NORMAL, SOUND_BOOST):
            raise HomeAssistantError(f"Unknown sound mode {sound_mode}")
        await self._command("voice_boost", on=sound_mode == SOUND_BOOST)

    @property
    def source_list(self) -> list[str]:
        # Apps hidden on the TV's home screen are not offered either.
        return [a["name"] for a in self._state.get("apps", [])
                if a.get("installed") and not a.get("hidden")]

    @property
    def source(self) -> str | None:
        app = self._state.get("app")
        return app["name"] if app else None

    @property
    def app_id(self) -> str | None:
        app = self._state.get("app")
        return app["id"] if app else None

    @property
    def app_name(self) -> str | None:
        return self.source

    @property
    def media_title(self) -> str | None:
        return self._media.get("title") or None

    @property
    def media_artist(self) -> str | None:
        return self._media.get("artist") or None

    @property
    def media_album_name(self) -> str | None:
        return self._media.get("album") or None

    @property
    def media_duration(self) -> float | None:
        return self._media.get("duration")

    @property
    def media_position(self) -> float | None:
        return self._media.get("position")

    @property
    def media_position_updated_at(self) -> datetime | None:
        updated = self._media.get("position_updated_at")
        return datetime.fromtimestamp(updated, timezone.utc) if updated else None

    @property
    def media_image_url(self) -> str | None:
        url = self._media.get("art_url") or ""
        if url.startswith(("http://", "https://")):
            return url
        if url == "/api/art":  # a local file on the TV; fetched with the token below
            # Not fetched by URL (see async_get_media_image); a new value per
            # track makes Home Assistant reload the picture.
            return f"kacktv-art:{self._media.get('title', '')}"
        return None

    @property
    def media_image_remotely_accessible(self) -> bool:
        return False

    async def async_get_media_image(self) -> tuple[bytes | None, str | None]:
        if self._media.get("art_url") == "/api/art":
            try:
                return await self.data.client.art()
            except KackTVError:
                return None, None
        return await super().async_get_media_image()

    @property
    def volume_level(self) -> float | None:
        volume = self._state.get("volume")
        return volume["level"] if volume else None

    @property
    def is_volume_muted(self) -> bool | None:
        volume = self._state.get("volume")
        return volume["muted"] if volume else None

    async def _command(self, command: str, **args: Any) -> None:
        try:
            await self.data.client.command(command, **args)
        except KackTVError as err:
            raise HomeAssistantError(f"KackTV: {err}") from err

    async def async_turn_on(self) -> None:
        if not self.data.available:
            wake = self.data.wake_on_lan
            if not wake:
                raise HomeAssistantError("KackTV cannot be reached")
            # The NUC wakes up and turns the TV on; connect again right away.
            await self.hass.async_add_executor_job(send_magic_packet, wake["mac"], wake.get("broadcast"))
            self.data.client.retry_now()
            return
        await self._command("screen", on=True)

    async def async_turn_off(self) -> None:
        await self._command("screen", on=False)

    async def async_select_source(self, source: str) -> None:
        app = next((a for a in self._state.get("apps", []) if a["name"] == source), None)
        if not app:
            raise HomeAssistantError(f"Unknown app {source}")
        await self._command("launch", app=app["id"])

    async def async_media_play(self) -> None:
        await self._command("play")

    async def async_media_pause(self) -> None:
        await self._command("pause")

    async def async_media_stop(self) -> None:
        await self._command("stop")

    async def async_media_next_track(self) -> None:
        await self._command("next")

    async def async_media_previous_track(self) -> None:
        await self._command("previous")

    async def async_media_seek(self, position: float) -> None:
        await self._command("seek", position=position)

    async def async_set_volume_level(self, volume: float) -> None:
        await self._command("volume_set", level=volume)

    async def async_volume_up(self) -> None:
        await self._command("volume_up")

    async def async_volume_down(self) -> None:
        await self._command("volume_down")

    async def async_mute_volume(self, mute: bool) -> None:
        await self._command("mute", muted=mute)
