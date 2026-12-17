"""Shared fixtures: a TV set up in Home Assistant, without a real TV."""
from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from unittest.mock import AsyncMock, patch

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.kacktv.const import CONF_TOKEN, DOMAIN
from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component

TV_NAME = "Living Room"
STATE = {
    "app": None,  # the app in front: {"id", "name"}
    "apps": [
        {"id": "youtube", "name": "YouTube", "installed": True},
        {"id": "plex-htpc", "name": "Plex HTPC", "installed": True},
        {"id": "spotify-tv", "name": "Spotify", "installed": True},
    ],
    "screen_on": True,
    "voice_boost": False,
}


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations: None) -> None:
    """Lets Home Assistant load custom_components/kacktv."""


@pytest.fixture
def listen() -> AsyncMock:
    """KackTVClient.listen: by default connects and then waits until cancelled."""

    async def connected(on_state, on_connection, on_event=None) -> None:
        on_connection(True)
        await asyncio.Event().wait()

    return AsyncMock(side_effect=connected)


@pytest.fixture
def command() -> AsyncMock:
    """KackTVClient.command: answers {"ok": True} unless a test says else."""
    return AsyncMock(return_value={"ok": True})


@pytest.fixture
async def tv(hass: HomeAssistant, listen: AsyncMock, command: AsyncMock) -> AsyncGenerator[MockConfigEntry]:
    """A TV set up and connected (its client patched)."""
    assert await async_setup_component(hass, "homeassistant", {})  # conversation needs it
    entry = MockConfigEntry(domain=DOMAIN, title=TV_NAME, unique_id="tv-1",
                            data={CONF_HOST: "192.0.2.1", CONF_PORT: 8642, CONF_TOKEN: "secret"})
    entry.add_to_hass(hass)
    client = "custom_components.kacktv.api.KackTVClient"
    with (
        patch(f"{client}.state", AsyncMock(return_value=dict(STATE))),
        patch(f"{client}.listen", listen),
        patch(f"{client}.command", command),
        patch(f"{client}.pair_start", AsyncMock(return_value={"expires_in": 60})),  # reauthentication
        patch("custom_components.kacktv.LISTEN_RESTART", 0),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        yield entry
        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
