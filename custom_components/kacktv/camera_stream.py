"""A camera's stream for the TV (its command camera, which shows it full
screen): Home Assistant's HLS stream of the camera, else its MJPEG proxy.
Both addresses carry a short-lived token instead of the camera's password,
and point at Home Assistant's own (internal) address, which the TV reaches.
"""
from __future__ import annotations

import logging

from homeassistant.components.camera import async_request_stream
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.network import NoURLAvailableError, get_url

_LOGGER = logging.getLogger(__name__)


class CameraStreamError(HomeAssistantError):
    """No address of the camera that the TV could play."""


def _base_url(hass: HomeAssistant) -> str:
    try:
        return get_url(hass, prefer_external=False, allow_cloud=False)
    except NoURLAvailableError as err:
        raise CameraStreamError("Home Assistant has no address the TV could reach "
                                "(Settings › System › Network)") from err


async def async_stream_url(hass: HomeAssistant, entity_id: str) -> str:
    """The address of the camera's live stream for the TV."""
    state = hass.states.get(entity_id)
    if state is None or not entity_id.startswith("camera."):
        raise CameraStreamError(f"{entity_id} is not a camera")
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
