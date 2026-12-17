"""A camera's stream for the TV (its command camera, which shows it full
screen).

Sources:
- "auto": Home Assistant's HLS stream of the camera, else its MJPEG proxy.
  Both carry a short-lived token instead of the camera's password and point
  at Home Assistant's own (internal) address, which the TV reaches.
- "direct": the camera's own stream (its stream source, usually RTSP): the
  least delay. For Frigate cameras it is Frigate's go2rtc restream
  (rtsp://<frigate>:8554/<camera>). It may hold the camera's login.
- "frigate_boxes": Frigate's live view with what it detects drawn in
  (Frigate cameras only), through Home Assistant (FrigateBoxesView, which
  logs in to Frigate like the Frigate integration does).

Frigate event clips (frigate_clip): the last event of a camera (optionally of
a label such as "person"), played through the Frigate integration's
notification proxy.
"""
from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any

from aiohttp import ClientError, ClientTimeout, web
from homeassistant.components.camera import async_get_stream_source, async_request_stream
from homeassistant.components.http import HomeAssistantView
from homeassistant.components.http.auth import async_sign_path
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.network import NoURLAvailableError, get_url
from homeassistant.util import dt as dt_util

_LOGGER = logging.getLogger(__name__)

SOURCES = ["auto", "direct", "frigate_boxes"]
FRIGATE = "frigate"
SIGNED_FOR = timedelta(hours=6)  # checked when the TV connects, not while it plays
BOXES_PATH = "/api/kacktv/frigate/{entry_id}/{camera}"


class CameraStreamError(HomeAssistantError):
    """No address of the camera that the TV could play."""


class NotFrigateCameraError(CameraStreamError):
    """The camera does not belong to the Frigate integration."""


class NoFrigateEventError(CameraStreamError):
    """Frigate has recorded no (such) event at the camera."""


def _base_url(hass: HomeAssistant) -> str:
    try:
        return get_url(hass, prefer_external=False, allow_cloud=False)
    except NoURLAvailableError as err:
        raise CameraStreamError("Home Assistant has no address the TV could reach "
                                "(Settings › System › Network)") from err


def _signed(hass: HomeAssistant, path: str) -> str:
    return _base_url(hass) + async_sign_path(hass, path, SIGNED_FOR, use_content_user=True)


def _camera(hass: HomeAssistant, entity_id: str):
    state = hass.states.get(entity_id)
    if state is None or not entity_id.startswith("camera."):
        raise CameraStreamError(f"{entity_id} is not a camera")
    return state


def frigate_camera(hass: HomeAssistant, entity_id: str) -> tuple[str, str, str]:
    """(Frigate integration's entry id, Frigate's camera name, its client id)
    of a Frigate camera entity."""
    state = _camera(hass, entity_id)
    entry = er.async_get(hass).async_get(entity_id)
    camera = state.attributes.get("camera_name")
    if not entry or entry.platform != FRIGATE or not camera or not entry.config_entry_id:
        raise NotFrigateCameraError(f"{state.name} is not a Frigate camera")
    if entry.config_entry_id not in hass.data.get(FRIGATE, {}):
        raise CameraStreamError("Frigate is not loaded")
    return entry.config_entry_id, camera, str(state.attributes.get("client_id") or FRIGATE)


async def async_stream_url(hass: HomeAssistant, entity_id: str, source: str = "auto") -> str:
    """The address of the camera's live stream for the TV."""
    state = _camera(hass, entity_id)
    if source == "direct":
        url = await async_get_stream_source(hass, entity_id)
        if not url:
            raise CameraStreamError(f"{state.name} has no stream of its own")
        return url
    if source == "frigate_boxes":
        entry_id, camera, _ = frigate_camera(hass, entity_id)
        return _signed(hass, BOXES_PATH.format(entry_id=entry_id, camera=camera))
    base = _base_url(hass)
    try:
        path = await async_request_stream(hass, entity_id, fmt="hls")
    except HomeAssistantError as err:  # no stream (e.g. a still-image camera)
        _LOGGER.debug("No HLS stream for %s (%s), using the MJPEG proxy", entity_id, err)
    else:
        return base + path
    token = state.attributes.get("access_token")
    if not token:
        raise CameraStreamError(f"{entity_id} is not available")
    return f"{base}/api/camera_proxy_stream/{entity_id}?token={token}"


def _frigate_client(hass: HomeAssistant, entry_id: str) -> Any:
    return hass.data[FRIGATE][entry_id]["client"]


async def async_frigate_clip(hass: HomeAssistant, entity_id: str, label: str | None = None,
                             event_id: str | None = None) -> tuple[str, str]:
    """(address, title) of a Frigate event's clip: the given event, else the
    camera's last one (of the label, if given)."""
    entry_id, camera, client_id = frigate_camera(hass, entity_id)
    name = _camera(hass, entity_id).name
    event: dict = {"id": event_id} if event_id else {}
    if not event_id:
        try:
            events = await _frigate_client(hass, entry_id).async_get_events(
                cameras=[camera], labels=[label] if label else None, limit=1, has_clip=True)
        except Exception as err:  # Frigate cannot be reached, …
            raise CameraStreamError(f"Frigate: {err}") from err
        if not events:
            raise NoFrigateEventError(f"No {label or 'event'} recorded at {name}")
        event = events[0]
    title = name
    if event.get("label"):
        title += f" · {event['label']}"
    if isinstance(event.get("start_time"), (int, float)):
        start = dt_util.as_local(dt_util.utc_from_timestamp(event["start_time"]))
        title += f" · {start:%H:%M}"
    # Signed: also when the notification proxy wants a login (or has expired).
    return _signed(hass, f"/api/frigate/{client_id}/notifications/{event['id']}/clip.mp4"), title


class FrigateBoxesView(HomeAssistantView):
    """Frigate's live MJPEG view with its detections drawn in, for the TV
    (a signed address, see async_stream_url), logged in to Frigate."""

    url = BOXES_PATH
    name = "api:kacktv:frigate_boxes"
    requires_auth = True

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass

    async def get(self, request: web.Request, entry_id: str, camera: str) -> web.StreamResponse:
        if entry_id not in self.hass.data.get(FRIGATE, {}) or "/" in camera:
            raise web.HTTPNotFound()
        client = _frigate_client(self.hass, entry_id)
        url = f"{str(client._host).rstrip('/')}/api/{camera}"  # noqa: SLF001  the Frigate address
        headers = await client.get_auth_headers()
        session = async_get_clientsession(self.hass, verify_ssl=False)
        try:
            upstream = await session.get(url, params={"bbox": "1", "fps": "5", "height": "720"},
                                         headers=headers, timeout=ClientTimeout(connect=10, sock_read=30))
        except ClientError as err:
            raise web.HTTPBadGateway(text=f"Frigate: {err}") from err
        if upstream.status != 200:
            upstream.release()
            raise web.HTTPBadGateway(text=f"Frigate answered {upstream.status}")
        response = web.StreamResponse(headers={"Content-Type": upstream.headers.get(
            "Content-Type", "multipart/x-mixed-replace;boundary=frame")})
        await response.prepare(request)
        try:
            async for chunk in upstream.content.iter_any():
                await response.write(chunk)
        except (ClientError, ConnectionResetError):
            pass  # the TV closed the camera
        finally:
            upstream.release()
        return response
