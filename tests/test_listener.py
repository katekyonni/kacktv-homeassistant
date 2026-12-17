"""The TV's live updates (/api/events) survive bad messages and failures."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.kacktv.api import KackTVAuthError, KackTVClient, _dispatch
from homeassistant.config_entries import SOURCE_REAUTH
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from .conftest import STATE


def text(data: str) -> SimpleNamespace:
    return SimpleNamespace(type=aiohttp.WSMsgType.TEXT, data=data)


class FakeSocket:
    """An events socket: sends its messages, then raises `end` (or closes)."""

    def __init__(self, messages: list, end: BaseException | None = None) -> None:
        self.messages, self.end = messages, end

    async def __aenter__(self) -> FakeSocket:
        return self

    async def __aexit__(self, *exc) -> None:
        return None

    def __aiter__(self) -> FakeSocket:
        return self

    async def __anext__(self) -> SimpleNamespace:
        if self.messages:
            return self.messages.pop(0)
        if self.end:
            raise self.end
        raise StopAsyncIteration


def client_with(*sockets: FakeSocket) -> KackTVClient:
    session = MagicMock()
    session.ws_connect = MagicMock(side_effect=list(sockets))
    return KackTVClient(session, "192.0.2.1", 8642, "secret")


async def run_until(client: KackTVClient, done: asyncio.Event, **callbacks) -> None:
    """Runs client.listen until `done` is set, then stops it."""
    task = asyncio.create_task(client.listen(**callbacks))
    try:
        await asyncio.wait_for(done.wait(), 5)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


def test_dispatch_skips_malformed_messages(caplog: pytest.LogCaptureFixture) -> None:
    on_state, on_event = MagicMock(), MagicMock()
    for bad in ("{not json", "[1, 2]", '"text"', "null"):
        _dispatch(bad, on_state, on_event)
    on_state.assert_not_called()
    on_event.assert_not_called()
    assert caplog.text.count("malformed message") == 4


def test_dispatch_routes_states_and_events() -> None:
    on_state, on_event = MagicMock(), MagicMock()
    _dispatch('{"app": "youtube"}', on_state, on_event)
    _dispatch('{"event": "notification_action", "action": "yes"}', on_state, on_event)
    _dispatch('{"event": "notification_action"}', on_state, None)  # older callers: no on_event
    on_state.assert_called_once_with({"app": "youtube"})
    on_event.assert_called_once_with({"event": "notification_action", "action": "yes"})


def test_dispatch_survives_a_failing_callback(caplog: pytest.LogCaptureFixture) -> None:
    _dispatch('{"app": "youtube"}', MagicMock(side_effect=KeyError("apps")), None)
    assert "cannot handle" in caplog.text


async def test_listen_continues_after_bad_messages() -> None:
    client = client_with(FakeSocket([text("{broken"), text("[]"), text('{"app": "a"}'),
                                     text('{"event": "notification_action"}'), text('{"app": "b"}')]))
    states: list[dict] = []
    done = asyncio.Event()

    def on_state(state: dict) -> None:
        states.append(state)
        if state["app"] == "a":
            raise ValueError("a bug in a callback")
        done.set()

    on_event = MagicMock()
    await run_until(client, done, on_state=on_state, on_connection=MagicMock(), on_event=on_event)
    assert states == [{"app": "a"}, {"app": "b"}]
    on_event.assert_called_once()


async def test_listen_reconnects_after_an_unexpected_error(caplog: pytest.LogCaptureFixture) -> None:
    client = client_with(FakeSocket([text('{"app": "a"}')], end=RuntimeError("boom")),
                         FakeSocket([text('{"app": "b"}')], end=None))
    connections: list[bool] = []
    done = asyncio.Event()

    def on_connection(up: bool) -> None:
        connections.append(up)
        if connections == [True, False]:
            client.retry_now()  # skip the first backoff

    def on_state(state: dict) -> None:
        if state["app"] == "b":
            done.set()

    await run_until(client, done, on_state=on_state, on_connection=on_connection)
    assert connections[:3] == [True, False, True]
    assert "reconnecting" in caplog.text


async def test_listen_stops_when_the_token_is_rejected() -> None:
    session = MagicMock()
    session.ws_connect = MagicMock(side_effect=aiohttp.WSServerHandshakeError(
        MagicMock(), (), status=401, message="Unauthorized"))
    client = KackTVClient(session, "192.0.2.1", 8642, "secret")
    on_connection = MagicMock()
    with pytest.raises(KackTVAuthError):
        await client.listen(MagicMock(), on_connection)
    on_connection.assert_called_with(False)


def remote_entity(hass: HomeAssistant, entry: MockConfigEntry) -> str:
    return next(e.entity_id for e in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
                if e.domain == "remote")


class TestDeadListener:
    """The listening task dies: unavailable, then it starts again."""

    @pytest.fixture
    def release(self) -> asyncio.Event:
        return asyncio.Event()

    @pytest.fixture
    def listen(self, release: asyncio.Event) -> AsyncMock:
        """The first time connects and dies; the next time connects once released."""

        async def first(on_state, on_connection, on_event=None) -> None:
            on_connection(True)
            on_state({**STATE, "app": {"id": "youtube", "name": "YouTube"}})
            raise RuntimeError("listener bug")

        async def again(on_state, on_connection, on_event=None) -> None:
            await release.wait()
            on_connection(True)
            await asyncio.Event().wait()

        mock = AsyncMock()

        async def side_effect(*args) -> None:
            await (first if mock.call_count == 1 else again)(*args)

        mock.side_effect = side_effect
        return mock

    async def test_unavailable_then_restarted(self, hass: HomeAssistant, tv: MockConfigEntry,
                                              listen: AsyncMock, release: asyncio.Event,
                                              caplog: pytest.LogCaptureFixture) -> None:
        await hass.async_block_till_done()
        entity_id = remote_entity(hass, tv)
        assert hass.states.get(entity_id).state == STATE_UNAVAILABLE
        assert listen.call_count == 2
        assert any("stopped, restarting" in record.getMessage()
                   for record in caplog.get_records("setup") + caplog.records)  # it died while the TV was set up

        release.set()
        for _ in range(5):  # the listening is a background task: block_till_done does not wait for it
            await asyncio.sleep(0)
        assert hass.states.get(entity_id).state != STATE_UNAVAILABLE


class TestRejectedToken:
    """The TV rejects the token while listening: reauthentication, no restart."""

    @pytest.fixture
    def listen(self) -> AsyncMock:
        return AsyncMock(side_effect=KackTVAuthError("token rejected"))

    async def test_reauth(self, hass: HomeAssistant, tv: MockConfigEntry, listen: AsyncMock) -> None:
        await hass.async_block_till_done()
        assert listen.call_count == 1
        assert hass.states.get(remote_entity(hass, tv)).state == STATE_UNAVAILABLE
        assert any(flow["context"]["source"] == SOURCE_REAUTH
                   for flow in hass.config_entries.flow.async_progress())
