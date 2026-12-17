"""Voice commands: every failure gets a spoken answer."""
from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.kacktv import assist
from custom_components.kacktv.api import KackTVAuthError, KackTVError
from custom_components.kacktv.assist import (
    INTENT_CAMERA_CLOSE,
    INTENT_FRIGATE_CLIP,
    INTENT_MUSIC,
    INTENT_OPEN,
    INTENT_PLEX,
    INTENT_SEARCH,
    TEXTS,
    _run,
    sleep_minutes,
)
from custom_components.kacktv.camera_stream import NoFrigateEventError, NotFrigateCameraError
from homeassistant.components import conversation
from homeassistant.core import Context, HomeAssistant, ServiceCall
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import intent


async def run(hass: HomeAssistant, intent_type: str, slots: dict, language: str = "en") -> str:
    return await _run(hass, intent_type, slots, None, language)


async def test_search(hass: HomeAssistant, tv: MockConfigEntry, command: AsyncMock) -> None:
    assert await run(hass, INTENT_SEARCH, {"query": "cats"}) == "Searching YouTube for cats."
    command.assert_awaited_once_with("search", app="youtube", query="cats")


async def test_intent_answers(hass: HomeAssistant, tv: MockConfigEntry) -> None:
    response = await intent.async_handle(hass, "test", INTENT_OPEN, {"app": {"value": "youtube"}},
                                         language="de")
    assert response.speech["plain"]["speech"] == "Ich öffne YouTube."


async def test_sentence_answers(hass: HomeAssistant, tv: MockConfigEntry) -> None:
    result = await conversation.async_converse(hass, "search youtube for cats", None, Context(), language="en")
    assert result.response.speech["plain"]["speech"] == "Searching YouTube for cats."


@pytest.mark.parametrize(("error", "key"), [
    (KackTVError("Cannot connect"), "failed"),
    (KackTVError("400: no text field is selected", 400), "rejected"),
    (KackTVError("500: oops", 500), "rejected"),
    (KackTVAuthError("401: token"), "auth"),
    (RuntimeError("a bug"), "error"),
])
@pytest.mark.parametrize("language", ["en", "de"])
async def test_tv_errors_are_spoken(hass: HomeAssistant, tv: MockConfigEntry, command: AsyncMock,
                                    error: Exception, key: str, language: str) -> None:
    command.side_effect = error
    assert await run(hass, INTENT_CAMERA_CLOSE, {}, language) == TEXTS[language][key]


async def test_seerr_refused_by_status(hass: HomeAssistant, tv: MockConfigEntry, command: AsyncMock) -> None:
    # Whatever the TV's text, a refusal (400) of a Plex request is about Seerr.
    command.side_effect = KackTVError("400: Seerr answered 502", 400)
    assert await run(hass, INTENT_PLEX, {"query": "Dune"}) == TEXTS["en"]["no_seerr"]


async def test_plex_no_answer(hass: HomeAssistant, tv: MockConfigEntry, command: AsyncMock) -> None:
    command.side_effect = KackTVError("timeout")
    assert await run(hass, INTENT_PLEX, {"query": "Dune"}) == TEXTS["en"]["failed"]


@pytest.mark.parametrize(("error", "answer"), [
    (NotFrigateCameraError("x"), "Front door is not a Frigate camera."),
    (NoFrigateEventError("x"), "Front door has recorded no dog."),
    (HomeAssistantError("other"), None),
])
async def test_frigate_errors_by_type(hass: HomeAssistant, tv: MockConfigEntry, error: Exception,
                                      answer: str | None) -> None:
    hass.states.async_set("camera.front_door", "idle", {"friendly_name": "Front door"})
    with patch.object(assist, "async_frigate_clip", AsyncMock(side_effect=error)):
        spoken = await run(hass, INTENT_FRIGATE_CLIP, {"camera": "front door", "label": "dog"})
    if answer is None:  # not a CameraStreamError: still an answer
        assert spoken == TEXTS["en"]["error"]
    else:
        assert spoken == answer


async def test_unknown_app(hass: HomeAssistant, tv: MockConfigEntry) -> None:
    assert await run(hass, INTENT_OPEN, {"app": "Winamp"}) == "There is no app called Winamp on the TV."


async def test_no_music_player(hass: HomeAssistant, tv: MockConfigEntry) -> None:
    assert await run(hass, INTENT_MUSIC, {"query": "Queen"}) == TEXTS["en"]["no_music_player"]


async def test_music_assistant_fails(hass: HomeAssistant, tv: MockConfigEntry) -> None:
    async def play_media(call: ServiceCall) -> None:
        raise HomeAssistantError("Music Assistant is not connected")

    hass.services.async_register("music_assistant", "play_media", play_media)
    with patch.object(assist, "_music_player", return_value="media_player.living_room"):
        assert await run(hass, INTENT_MUSIC, {"query": "Queen"}, "de") == \
            "Music Assistant konnte Queen nicht abspielen."


async def test_music_assistant_missing(hass: HomeAssistant, tv: MockConfigEntry) -> None:
    with patch.object(assist, "_music_player", return_value="media_player.living_room"):
        assert await run(hass, INTENT_MUSIC, {"query": "Queen"}) == "Music Assistant could not play Queen."


async def test_no_tv(hass: HomeAssistant) -> None:
    assert await run(hass, INTENT_SEARCH, {"query": "cats"}) == TEXTS["en"]["no_tv"]


def test_texts_match() -> None:
    assert TEXTS["en"].keys() == TEXTS["de"].keys()


@pytest.mark.parametrize(("spoken", "minutes"), [
    ("30 minutes", 30), ("in 1.5 hours", 90), ("half an hour", 30), ("eineinhalb Stunden", 90),
    ("zwanzig Minuten", 20), ("45", 45), ("off", 0), (None, 0), ("5 hours", None), ("soon", None),
])
def test_sleep_minutes(spoken: str | None, minutes: int | None) -> None:
    assert sleep_minutes(spoken) == minutes
