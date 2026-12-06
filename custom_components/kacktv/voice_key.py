"""Enters the TV's voice assistant encryption key in Home Assistant.

The voice assistant on the TV is an ESPHome device whose API is encrypted
with a key the TV generates (44 characters). Instead of the user typing it,
this answers the ESPHome flows that ask for it - adding the device (step
"encryption_key") and re-authenticating it after encryption was turned on
("reauth_confirm") - with the key from the TV's API. Only flows for the
device with the voice assistant's MAC address are touched, each once.
"""
from __future__ import annotations

import logging
import time
from datetime import timedelta

from homeassistant.core import HomeAssistant, callback
from homeassistant.data_entry_flow import UnknownFlow
from homeassistant.helpers.device_registry import format_mac
from homeassistant.helpers.event import async_track_time_interval

from .api import KackTVClient, KackTVError

_LOGGER = logging.getLogger(__name__)

ESPHOME = "esphome"
KEY_STEPS = {"encryption_key", "reauth_confirm"}
CHECK_INTERVAL = timedelta(seconds=5)
INFO_MAX_AGE = 60  # seconds


@callback
def async_track_voice_key(hass: HomeAssistant, client: KackTVClient, tv_name: str):
    """Watches ESPHome flows; returns the function that stops it."""
    answered: set[str] = set()
    cached: dict = {"info": None, "at": 0.0}

    async def voice_info() -> dict | None:
        if cached["info"] is None or time.monotonic() - cached["at"] > INFO_MAX_AGE:
            try:
                cached["info"] = await client.voice()
            except KackTVError as err:
                _LOGGER.debug("Cannot get the voice assistant key from %s: %s", tv_name, err)
                return None
            cached["at"] = time.monotonic()
        return cached["info"]

    def flow_mac(flow) -> str | None:
        context = flow.get("context", {})
        if context.get("source") == "reauth":
            entry = hass.config_entries.async_get_entry(context.get("entry_id", ""))
            return format_mac(entry.unique_id) if entry and entry.unique_id else None
        unique_id = context.get("unique_id")
        return format_mac(unique_id) if unique_id else None

    async def check(_now=None) -> None:
        waiting = [flow for flow in hass.config_entries.flow.async_progress_by_handler(ESPHOME)
                   if flow.get("step_id") in KEY_STEPS and flow["flow_id"] not in answered]
        if not waiting:
            return
        info = await voice_info()
        if not info or not info.get("encryption_key") or not info.get("mac"):
            return
        mac = format_mac(info["mac"])
        for flow in waiting:
            if flow_mac(flow) != mac:
                continue
            answered.add(flow["flow_id"])
            try:
                result = await hass.config_entries.flow.async_configure(
                    flow["flow_id"], {"noise_psk": info["encryption_key"]})
            except UnknownFlow:
                continue
            if result.get("errors"):
                _LOGGER.warning("ESPHome did not accept the voice assistant key of %s: %s",
                                tv_name, result["errors"])
            else:
                _LOGGER.info("Entered the voice assistant encryption key of %s in ESPHome", tv_name)

    return async_track_time_interval(hass, check, CHECK_INTERVAL)
