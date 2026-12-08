"""Voice control of the TV with Assist.

Five intents: search YouTube, open an app, play music (through Music
Assistant, on the TV's Music Assistant player), ask whether a movie or show
is on Plex (and open it in Plezy) and request one (through Seerr, which the
TV is signed in to). An LLM conversation agent
gets them as tools; the built-in agent understands them through sentence
triggers in English and German, e.g. "search YouTube for cat videos",
"open Spotify on the TV", "spiele Queen auf dem Fernseher".

The TV is the one whose voice assistant heard the command, the one named in
the request, or the only one set up.
"""
from __future__ import annotations

import logging
import re
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import (
    config_validation as cv,
    device_registry as dr,
    entity_registry as er,
    intent,
)
from homeassistant.helpers.script import ScriptRunResult
from homeassistant.helpers.trigger import async_initialize_triggers, async_validate_trigger_config

from .api import KackTVError
from .const import DOMAIN

try:  # Home Assistant 2026.x validates intent slots with probatio
    import probatio as vol
except ImportError:  # earlier versions: voluptuous
    import voluptuous as vol

_LOGGER = logging.getLogger(__name__)

INTENT_SEARCH = "KackTVSearchYouTube"
INTENT_OPEN = "KackTVOpenApp"
INTENT_MUSIC = "KackTVPlayMusic"
INTENT_PLEX = "KackTVOnPlex"
INTENT_REQUEST = "KackTVRequest"
MEDIA_TYPES = ["artist", "album", "track", "playlist", "radio", "podcast", "audiobook"]

# Sentences for the built-in agent ({…} takes any words). The app and
# music sentences name the TV, so that "open the garage door" or "play
# jazz in the kitchen" stay with Home Assistant's own intents.
TV = "(tv|television|telly|kacktv)"
FERNSEHER = "(fernseher|tv|kacktv)"
SENTENCES = {
    INTENT_SEARCH: [
        "search [for] {query} on youtube",
        "search youtube for {query}",
        "(find|show me) {query} on youtube",
        "(suche|such) [nach] {query} auf youtube",
        "(suche|such) auf youtube nach {query}",
        "(zeig|zeige) [mir] {query} auf youtube",
    ],
    INTENT_OPEN: [
        f"(open|start|launch) {{app}} on [the] {TV}",
        f"(öffne|öffnet|starte|startet) {{app}} (auf|am) [dem] {FERNSEHER}",
    ],
    INTENT_MUSIC: [
        f"play {{query}} on [the] {TV}",
        f"(spiel|spiele|spielt) {{query}} (auf dem|am) {FERNSEHER} [ab]",
    ],
    INTENT_PLEX: [
        "(is|do we have|have we got) {query} on plex",
        "(watch|open|show me) {query} (on|in) plex",
        "(ist|gibt es|haben wir) {query} auf plex",
        "(öffne|zeig|zeige) [mir] {query} (auf|in) plex",
        "ich will {query} auf plex (sehen|schauen|gucken)",
    ],
    INTENT_REQUEST: [
        "request {query} [on plex]",
        "add {query} to plex",
        "(fordere|frag|frage) {query} [auf plex] an",
        "{query} (auf plex|für plex) anfragen",
        "(füge|füg) {query} (zu plex|plex) hinzu",
    ],
}

TEXTS = {
    "en": {
        "search": "Searching YouTube for {query}.",
        "open": "Opening {app}.",
        "music": "Playing {query}.",
        "no_tv": "Which TV? Say its name.",
        "no_app": "There is no app called {app} on the TV.",
        "no_music_player": "Music Assistant does not know this TV as a player.",
        "failed": "The TV did not answer.",
        "plex_open": "{title} is on Plex. Opening it in Plezy.",
        "plex_not_opened": "{title} is on Plex, but Plezy did not open.",
        "plex_requested": "{title} is not on Plex yet, it was requested already.",
        "plex_processing": "{title} is being added to Plex.",
        "plex_missing": "{title} is not on Plex. Say request {title} to ask for it.",
        "request_requested": "Requested {title}. The TV lets you know when it is on Plex.",
        "request_available": "{title} is on Plex already.",
        "request_already": "{title} was requested already.",
        "not_found": "I could not find {query}.",
        "no_seerr": "Requests are not set up on the TV.",
    },
    "de": {
        "search": "Ich suche auf YouTube nach {query}.",
        "open": "Ich öffne {app}.",
        "music": "Ich spiele {query}.",
        "no_tv": "Welcher Fernseher? Sag seinen Namen.",
        "no_app": "Auf dem Fernseher gibt es keine App namens {app}.",
        "no_music_player": "Music Assistant kennt diesen Fernseher nicht als Player.",
        "failed": "Der Fernseher antwortet nicht.",
        "plex_open": "{title} ist auf Plex. Ich öffne es in Plezy.",
        "plex_not_opened": "{title} ist auf Plex, aber Plezy ging nicht auf.",
        "plex_requested": "{title} ist noch nicht auf Plex, wurde aber schon angefragt.",
        "plex_processing": "{title} wird gerade zu Plex hinzugefügt.",
        "plex_missing": "{title} ist nicht auf Plex. Sag {title} anfragen, um es zu wünschen.",
        "request_requested": "{title} ist angefragt. Der Fernseher sagt Bescheid, sobald es auf Plex ist.",
        "request_available": "{title} ist schon auf Plex.",
        "request_already": "{title} wurde schon angefragt.",
        "not_found": "Ich habe {query} nicht gefunden.",
        "no_seerr": "Anfragen sind auf dem Fernseher nicht eingerichtet.",
    },
}


class AssistError(Exception):
    """Something to tell the user (a key of TEXTS)."""

    def __init__(self, key: str, **values: Any) -> None:
        super().__init__(key)
        self.key = key
        self.values = values


def _text(language: str | None, key: str, **values: Any) -> str:
    texts = TEXTS.get((language or "en").split("-")[0].lower(), TEXTS["en"])
    return texts[key].format(**values)


def _simple(text: str) -> str:
    return re.sub(r"[^a-z0-9äöüß+]", "", text.casefold())


def _find_tv(hass: HomeAssistant, name: str | None, device_id: str | None) -> ConfigEntry:
    """The TV: named, or whose voice assistant heard it, or the only one."""
    entries = hass.config_entries.async_loaded_entries(DOMAIN)
    if name:
        for entry in entries:
            if _simple(entry.title) == _simple(name):
                return entry
    if device_id and (device := dr.async_get(hass).async_get(device_id)):
        # The TV's voice assistant is an ESPHome device with the TV's name.
        names = {_simple(device.name or ""), _simple(device.name_by_user or "")}
        for entry in entries:
            if _simple(entry.title) in names:
                return entry
    if len(entries) == 1:
        return entries[0]
    raise AssistError("no_tv")


def _find_app(entry: ConfigEntry, wanted: str) -> dict:
    apps = [a for a in entry.runtime_data.state.get("apps", []) if a.get("installed")]
    key = _simple(wanted)
    for match in (lambda a: _simple(a["name"]) == key or _simple(a["id"]) == key,
                  lambda a: key and (key in _simple(a["name"]) or _simple(a["name"]) in key)):
        if found := next((a for a in apps if match(a)), None):
            return found
    raise AssistError("no_app", app=wanted)


def _music_player(hass: HomeAssistant, entry: ConfigEntry) -> str:
    """The Music Assistant player of the TV (its Sendspin player has the TV's name)."""
    registry = er.async_get(hass)
    wanted = _simple(entry.title)
    for reg in registry.entities.values():
        if reg.platform != "music_assistant" or reg.domain != "media_player":
            continue
        state = hass.states.get(reg.entity_id)
        names = {_simple(reg.name or ""), _simple(reg.original_name or ""),
                 _simple(state.name if state else "")}
        if reg.device_id and (device := dr.async_get(hass).async_get(reg.device_id)):
            names |= {_simple(device.name or ""), _simple(device.name_by_user or "")}
        if wanted in names:
            return reg.entity_id
    raise AssistError("no_music_player")


async def _plex(client, intent_type: str, query: str, language: str | None) -> str:
    """Is it on Plex (then open it in Plezy), or request it, through the TV."""
    short = (language or "en").split("-")[0].lower()
    command = "plex_open" if intent_type == INTENT_PLEX else "request"
    try:
        answer = await client.command(command, query=query, language=short)
    except KackTVError as err:
        if "not set up" in str(err) or "not signed in" in str(err):
            raise AssistError("no_seerr") from err
        raise
    if not answer.get("found"):
        raise AssistError("not_found", query=query)
    title = answer.get("title") or query
    result = answer.get("result")
    if command == "plex_open":
        key = {"opened": "plex_open", "available": "plex_not_opened", "partial": "plex_not_opened",
               "requested": "plex_requested", "processing": "plex_processing"}.get(result, "plex_missing")
    else:
        key = {"requested": "request_requested", "available": "request_available"}.get(result, "request_already")
    return _text(language, key, title=title)


async def _run(hass: HomeAssistant, intent_type: str, slots: dict[str, Any],
               device_id: str | None, language: str | None) -> str:
    """Does what was asked; returns the answer to speak."""
    try:
        entry = _find_tv(hass, slots.get("name"), device_id)
        client = entry.runtime_data.client
        if intent_type == INTENT_SEARCH:
            await client.command("search", app="youtube", query=slots["query"])
            return _text(language, "search", query=slots["query"])
        if intent_type == INTENT_OPEN:
            app = _find_app(entry, slots["app"])
            await client.command("launch", app=app["id"])
            return _text(language, "open", app=app["name"])
        if intent_type in (INTENT_PLEX, INTENT_REQUEST):
            return await _plex(client, intent_type, slots["query"], language)
        player = _music_player(hass, entry)
        data: dict[str, Any] = {"entity_id": player, "media_id": slots["query"]}
        if slots.get("media_type") in MEDIA_TYPES:
            data["media_type"] = slots["media_type"]
        await hass.services.async_call("music_assistant", "play_media", data, blocking=True)
        return _text(language, "music", query=slots["query"])
    except AssistError as err:
        return _text(language, err.key, **err.values)
    except KackTVError as err:
        _LOGGER.warning("KackTV voice command failed: %s", err)
        return _text(language, "failed")


class _KackTVIntent(intent.IntentHandler):
    def __init__(self, intent_type: str, description: str, slots: dict) -> None:
        self.intent_type = intent_type
        self.description = description
        self._slots = slots

    @property
    def slot_schema(self) -> dict:
        return self._slots

    async def async_handle(self, intent_obj: intent.Intent) -> intent.IntentResponse:
        slots = {key: value["value"] for key, value in self.async_validate_slots(intent_obj.slots).items()}
        speech = await _run(intent_obj.hass, self.intent_type, slots, intent_obj.device_id, intent_obj.language)
        response = intent_obj.create_response()
        response.async_set_speech(speech)
        return response


TV_NAME = {vol.Optional("name"): cv.string}
INTENTS = [
    _KackTVIntent(INTENT_SEARCH, "Searches YouTube on a KackTV TV and shows the results there. "
                  "Use for requests to find or watch videos on YouTube on the TV.",
                  {vol.Required("query"): cv.string, **TV_NAME}),
    _KackTVIntent(INTENT_OPEN, "Opens an app on a KackTV TV, e.g. YouTube, Spotify, Plezy, Twitch "
                  "or the browser.",
                  {vol.Required("app"): cv.string, **TV_NAME}),
    _KackTVIntent(INTENT_PLEX, "Checks whether a movie or TV show is on the Plex server and, if so, "
                  "opens it in Plezy on a KackTV TV. Use for questions like 'is Dune on Plex' or "
                  "requests to watch a movie or show from Plex on the TV.",
                  {vol.Required("query"): cv.string, **TV_NAME}),
    _KackTVIntent(INTENT_REQUEST, "Requests a movie or TV show for the Plex server through Seerr "
                  "(signed in on the KackTV TV). Use when someone asks to add or request a title.",
                  {vol.Required("query"): cv.string, **TV_NAME}),
    _KackTVIntent(INTENT_MUSIC, "Plays music on a KackTV TV through Music Assistant: an artist, "
                  "album, song, playlist or radio station. Searches Music Assistant for the query.",
                  {vol.Required("query"): cv.string, vol.Optional("media_type"): vol.In(MEDIA_TYPES),
                   **TV_NAME}),
]


async def async_setup_assist(hass: HomeAssistant) -> None:
    """Registers the intents and sentences once (for all TVs)."""
    if hass.data.setdefault(DOMAIN, {}).get("assist"):
        return
    hass.data[DOMAIN]["assist"] = True
    for handler in INTENTS:
        intent.async_register(hass, handler)

    for intent_type, sentences in SENTENCES.items():
        async def action(run_variables: dict, context: Any = None, _type: str = intent_type) -> ScriptRunResult:
            trigger = run_variables["trigger"]
            language = (trigger.get("user_input") or {}).get("language")
            speech = await _run(hass, _type, dict(trigger.get("slots") or {}), trigger.get("device_id"), language)
            return ScriptRunResult(conversation_response=speech, service_response=None, variables={})

        try:
            config = await async_validate_trigger_config(
                hass, [{"platform": "conversation", "command": sentences}])
            await async_initialize_triggers(hass, config, action, DOMAIN, f"KackTV {intent_type}", _log)
        except Exception:  # the built-in agent's sentences are optional; the intents stay
            _LOGGER.exception("Cannot register the KackTV voice sentences for %s", intent_type)


@callback
def _log(level: int, msg: str, **kwargs: Any) -> None:
    _LOGGER.log(level, msg, **kwargs)
