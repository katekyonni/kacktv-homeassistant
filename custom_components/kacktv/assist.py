"""Voice control of the TV with Assist.

Six intents: search YouTube, open an app, play music (through Music
Assistant, on the TV's Music Assistant player), ask whether a movie or show
is on Plex (and open it in Plezy), request one (through Seerr, which the
TV is signed in to) and play something in an app: a movie or show in Plex
HTPC or Plezy, a game in RetroDECK, a search on YouTube, the web or Prime
Video, a Twitch channel (the TV's API command play_in_app). An LLM
conversation agent gets them as tools; the built-in agent understands them
through sentence triggers in English and German, e.g. "search YouTube for
cat videos", "open Spotify on the TV", "spiele Queen auf dem Fernseher",
"play Dune on Plex", "starte Tetris in RetroDECK". Two more show a camera
full screen on the TV and close it again: "show the front door camera",
"zeig die Kamera Haustür", "close the camera". And one plays a Frigate
camera's last event: "show the last person at the front door", "wer war an
der Haustür".

The TV is the one whose voice assistant heard the command, the one named in
the request, or the only one set up. Said to a TV's own voice assistant,
"open YouTube" / "öffne YouTube" is enough (SHORT_OPEN_APPS).
"""
from __future__ import annotations

import logging
import re
from difflib import SequenceMatcher
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import (
    config_validation as cv,
    device_registry as dr,
    entity_registry as er,
    intent,
)
from homeassistant.helpers.script import ScriptRunResult
from homeassistant.helpers.trigger import async_initialize_triggers, async_validate_trigger_config

from .api import KackTVAuthError, KackTVError
from .camera_stream import (
    CameraStreamError,
    NoFrigateEventError,
    NotFrigateCameraError,
    async_frigate_clip,
    async_stream_url,
)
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
INTENT_PLAY = "KackTVPlayIn"
INTENT_CAMERA = "KackTVShowCamera"
INTENT_CAMERA_CLOSE = "KackTVCloseCamera"
INTENT_FRIGATE_CLIP = "KackTVFrigateClip"
INTENT_SLEEP_TIMER = "KackTVSleepTimer"
INTENT_VOICE_BOOST = "KackTVVoiceBoost"
CAMERA_SECONDS = 120  # a camera asked for by voice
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
        "(ist|gibt es|haben wir) {query} auf plex",
    ],
    INTENT_CAMERA: [
        f"show [me] [the] {{camera}} (camera|cam) [on [the] {TV}]",
        f"show [me] [the] (camera|cam) {{camera}} [on [the] {TV}]",
        f"(zeig|zeige) [mir] [die] {{camera}} (kamera|cam) [(auf dem|am) {FERNSEHER}]",
        f"(zeig|zeige) [mir] [die] (kamera|cam) {{camera}} [(auf dem|am) {FERNSEHER}]",
    ],
    INTENT_FRIGATE_CLIP: [
        "show [me] [the] last {label} (at|on|from|in) [the] {camera} [camera|cam]",
        "who was at [the] {camera}",
        "(zeig|zeige) [mir] [die|den|das] (letzte|letzten|letztes) {label} (an|bei|vor|von|in) [der|dem|den] {camera} [kamera]",
        "wer war (an|bei|vor) [der|dem] {camera}",
    ],
    INTENT_CAMERA_CLOSE: [
        "(close|hide) [the] (camera|cam)",
        "(schließe|schließ|schliess) [die] kamera",
        "kamera (schließen|ausblenden|zu|weg)",
    ],
    INTENT_SLEEP_TIMER: [
        f"(turn|switch) [the] {TV} off in {{duration}}",
        f"(turn|switch) off [the] {TV} in {{duration}}",
        "[set [a|the]] sleep timer (for|to) {duration}",
        "(cancel|stop) [the] sleep timer",
        "sleep timer {duration}",
        f"(schalte|schalt) den {FERNSEHER} in {{duration}} aus",
        f"{FERNSEHER} in {{duration}} ausschalten",
        "[stelle|stell] [den|einen] sleep timer (auf|für) {duration} [ein]",
        "(stoppe|stopp|beende|lösche) den sleep timer",
    ],
    INTENT_REQUEST: [
        "request {query} [on plex]",
        "add {query} to plex",
        "(fordere|frag|frage) {query} [auf plex] an",
        "{query} (auf plex|für plex) anfragen",
        "(füge|füg) {query} (zu plex|plex) hinzu",
    ],
}

# Boost voices on/off: the state is in the sentence.
BOOST_SENTENCES = {
    True: [
        "boost [the] voices",
        "(turn|switch) [the] voice boost on",
        "(turn|switch) on [the] voice boost",
        "(enable|activate) [the] voice boost",
        "voice boost on",
        "stimmen verstärken",
        "make [the] voices clearer",
        "(schalte|schalt|mach) [die] stimmenverstärkung (an|ein)",
        "stimmenverstärkung (an|ein|einschalten|aktivieren)",
    ],
    False: [
        "stop boosting [the] voices",
        "(turn|switch) [the] voice boost off",
        "(turn|switch) off [the] voice boost",
        "(disable|deactivate) [the] voice boost",
        "voice boost off",
        "stimmen nicht [mehr] verstärken",
        "(schalte|schalt|mach) [die] stimmenverstärkung aus",
        "stimmenverstärkung (aus|ausschalten|deaktivieren)",
    ],
}

# "Play <query> on <app>": one trigger per app (the TV's app id), each
# naming its app, so other "play … in/on …" sentences stay with Home
# Assistant. YouTube's "find/zeig" sentences belong to the search intent.
SPOKEN_APPS = {
    "plex-htpc": "plex",
    "plezy": "plezy",
    "youtube": "youtube",
    "twitch-tv": "twitch",
    "netflix": "netflix",
    "disney-plus": "(disney plus|disney+|disney)",
    "prime-video": "(prime video|amazon prime video|amazon prime|prime|amazon)",
    "rtl-plus": "(rtl plus|rtl+)",
    "spotify-tv": "spotify",
}


def _play_sentences(app_id: str, spoken: str) -> list[str]:
    show = "" if app_id == "youtube" else "|zeig|zeige|öffne|starte"
    sentences = [
        f"(play|watch|put on|start) {{query}} (on|in) {spoken}",
        f"(spiel|spiele|spielt|schau|schaue{show}) [mir] {{query}} (auf|in|bei) {spoken} [ab|an]",
        f"ich (will|möchte) {{query}} (auf|in|bei) {spoken} (sehen|schauen|gucken|hören)",
    ]
    if app_id == "plex-htpc":
        sentences.append("(open|show me) {query} (on|in) plex")
    return sentences


PLAY_SENTENCES = {app_id: _play_sentences(app_id, spoken) for app_id, spoken in SPOKEN_APPS.items()}
PLAY_SENTENCES["retrodeck"] = [
    "(play|start|launch|open) [the game] {query} (in|on|with) retrodeck",
    "(spiel|spiele|starte|öffne) [das spiel] {query} (in|auf|mit) retrodeck",
]
PLAY_SENTENCES["browser"] = [
    "search [for] {query} (on|in) [the] (web|internet|browser)",
    "search the (web|internet) for {query}",
    "look up {query} (on|in) [the] (web|internet|browser)",
    "(suche|such) [nach] {query} (im|in dem|auf dem) (internet|web|browser|netz)",
    "(suche|such) (im|in dem) (internet|web|browser|netz) nach {query}",
]
# "Open <app>" without naming the TV, only for the TV's own voice
# assistant: one trigger per app (the TV's app id: spoken names, name in
# the answer), so "open the garage door" stays with Home Assistant.
SHORT_OPEN_APPS = {
    "plezy": ("plezy", "Plezy"),
    "plex-htpc": ("plex", "Plex"),
    "requests": ("(seerr|requests|anfragen)", "Seerr"),
    "youtube": ("youtube", "YouTube"),
    "livetv": ("(live tv|live-tv|livetv|fernsehen)", "Live TV"),
    "mediatheken": ("(mediatheken|mediathek)", "Mediatheken"),
    "spotify-tv": ("spotify", "Spotify"),
    "twitch-tv": ("twitch", "Twitch"),
    "netflix": ("netflix", "Netflix"),
    "disney-plus": ("(disney plus|disney+|disney)", "Disney+"),
    "prime-video": ("(prime video|amazon prime video|amazon prime|prime|amazon)", "Prime Video"),
    "rtl-plus": ("(rtl plus|rtl+)", "RTL+"),
    "music-assistant": ("music assistant", "Music Assistant"),
    "steam-link": ("(steam link|steam)", "Steam Link"),
    "punktfunk": ("punktfunk", "Punktfunk"),
    "moonlight": ("moonlight", "Moonlight"),
    "geforce-now": ("(geforce now|geforce)", "GeForce NOW"),
    "retrodeck": ("retrodeck", "RetroDECK"),
    "browser": ("[den|the] browser", "Browser"),
    "media": ("media", "Media"),
}


def _short_open_sentences(spoken: str) -> list[str]:
    return [
        f"(open|start|launch) {spoken} [app]",
        f"(öffne|öffnet|starte|startet|mach|mache) {spoken} [app] [auf|an]",
        f"{spoken} (öffnen|starten)",
    ]


# Names an LLM may give for the apps.
APP_ALIASES = {
    "plex": "plex-htpc", "plex htpc": "plex-htpc", "plezy": "plezy", "youtube": "youtube",
    "twitch": "twitch-tv", "netflix": "netflix", "disney": "disney-plus", "disney plus": "disney-plus",
    "disney+": "disney-plus", "prime": "prime-video", "prime video": "prime-video", "amazon": "prime-video",
    "amazon prime": "prime-video", "rtl": "rtl-plus", "rtl plus": "rtl-plus", "rtl+": "rtl-plus",
    "spotify": "spotify-tv", "retrodeck": "retrodeck", "games": "retrodeck", "game": "retrodeck",
    "browser": "browser", "web": "browser", "internet": "browser", "brave": "browser",
}

TEXTS = {
    "en": {
        "search": "Searching YouTube for {query}.",
        "open": "Opening {app}.",
        "music": "Playing {query}.",
        "no_tv": "Which TV? Say its name.",
        "say_tv": "Say: open {app} on the TV.",
        "no_app": "There is no app called {app} on the TV.",
        "no_music_player": "Music Assistant does not know this TV as a player.",
        "failed": "The TV did not answer.",
        "rejected": "The TV cannot do that right now.",
        "auth": "The TV no longer accepts Home Assistant. Add it again in Home Assistant.",
        "music_failed": "Music Assistant could not play {query}.",
        "error": "Something went wrong. Home Assistant's log has the details.",
        "plex_open": "{title} is on Plex. Opening it in Plezy.",
        "plex_not_opened": "{title} is on Plex, but Plezy did not open.",
        "plex_requested": "{title} is not on Plex yet, it was requested already.",
        "plex_processing": "{title} is being added to Plex.",
        "plex_missing": "{title} is not on Plex. Say request {title} to ask for it.",
        "request_requested": "Requested {title}. The TV lets you know when it is on Plex.",
        "request_available": "{title} is on Plex already.",
        "request_already": "{title} was requested already.",
        "not_found": "I could not find {query}.",
        "no_seerr": "Requests do not work on the TV right now. Check Settings, Apps, Seerr on the TV.",
        "play_plex": "Playing {title} in Plex.",
        "play_plezy": "Looking for {title} in Plezy.",
        "play_not_on_plex": "{query} is not on Plex.",
        "play_no_plex": "Opening Plex. To play titles by voice, sign the TV in to Plex in Settings, Apps, Seerr.",
        "play_game": "Starting {title}.",
        "play_no_game": "There is no game called {query} in RetroDECK.",
        "play_web": "Searching the web for {query}.",
        "play_search": "Searching {app} for {query}.",
        "play_twitch": "Opening {title} on Twitch.",
        "play_opened": "Opening {app}. It cannot search by voice, look for {query} there.",
        "camera": "Showing {camera}.",
        "camera_standby": "The TV is off.",
        "no_camera": "There is no camera called {camera}.",
        "camera_failed": "{camera} cannot be shown: {error}",
        "camera_closed": "Closed.",
        "clip": "Showing {title}.",
        "no_clip": "{camera} has recorded no {label}.",
        "not_frigate": "{camera} is not a Frigate camera.",
        "sleep_timer": "The TV switches off in {minutes} minutes.",
        "sleep_timer_off": "The sleep timer is off.",
        "sleep_timer_unclear": "How long? Say for example in 30 minutes.",
        "boost_on": "Voices are boosted.",
        "boost_off": "Voices are no longer boosted.",
        "boost_unsupported": "This TV cannot boost voices yet. Update it first.",
    },
    "de": {
        "search": "Ich suche auf YouTube nach {query}.",
        "open": "Ich öffne {app}.",
        "music": "Ich spiele {query}.",
        "no_tv": "Welcher Fernseher? Sag seinen Namen.",
        "say_tv": "Sag: Öffne {app} auf dem Fernseher.",
        "no_app": "Auf dem Fernseher gibt es keine App namens {app}.",
        "no_music_player": "Music Assistant kennt diesen Fernseher nicht als Player.",
        "failed": "Der Fernseher antwortet nicht.",
        "rejected": "Das kann der Fernseher gerade nicht.",
        "auth": "Der Fernseher nimmt Home Assistant nicht mehr an. Füge ihn in Home Assistant neu hinzu.",
        "music_failed": "Music Assistant konnte {query} nicht abspielen.",
        "error": "Etwas ist schiefgegangen. Details stehen im Log von Home Assistant.",
        "plex_open": "{title} ist auf Plex. Ich öffne es in Plezy.",
        "plex_not_opened": "{title} ist auf Plex, aber Plezy ging nicht auf.",
        "plex_requested": "{title} ist noch nicht auf Plex, wurde aber schon angefragt.",
        "plex_processing": "{title} wird gerade zu Plex hinzugefügt.",
        "plex_missing": "{title} ist nicht auf Plex. Sag {title} anfragen, um es zu wünschen.",
        "request_requested": "{title} ist angefragt. Der Fernseher sagt Bescheid, sobald es auf Plex ist.",
        "request_available": "{title} ist schon auf Plex.",
        "request_already": "{title} wurde schon angefragt.",
        "not_found": "Ich habe {query} nicht gefunden.",
        "no_seerr": "Anfragen gehen auf dem Fernseher gerade nicht. Prüfe Einstellungen, Apps, Seerr auf dem Fernseher.",
        "play_plex": "Ich spiele {title} in Plex ab.",
        "play_plezy": "Ich suche {title} in Plezy.",
        "play_not_on_plex": "{query} ist nicht auf Plex.",
        "play_no_plex": "Ich öffne Plex. Damit Titel per Sprache starten, melde den Fernseher unter Einstellungen, Apps, Seerr bei Plex an.",
        "play_game": "Ich starte {title}.",
        "play_no_game": "In RetroDECK gibt es kein Spiel namens {query}.",
        "play_web": "Ich suche im Internet nach {query}.",
        "play_search": "Ich suche auf {app} nach {query}.",
        "play_twitch": "Ich öffne {title} auf Twitch.",
        "play_opened": "Ich öffne {app}. Suchen per Sprache geht dort nicht, schau dort nach {query}.",
        "camera": "Ich zeige {camera}.",
        "camera_standby": "Der Fernseher ist aus.",
        "no_camera": "Es gibt keine Kamera namens {camera}.",
        "camera_failed": "{camera} lässt sich nicht zeigen: {error}",
        "camera_closed": "Geschlossen.",
        "clip": "Ich zeige {title}.",
        "no_clip": "{camera} hat kein {label} aufgenommen.",
        "not_frigate": "{camera} ist keine Frigate-Kamera.",
        "sleep_timer": "Der Fernseher schaltet sich in {minutes} Minuten aus.",
        "sleep_timer_off": "Der Sleep-Timer ist aus.",
        "sleep_timer_unclear": "Wie lange? Sag zum Beispiel in 30 Minuten.",
        "boost_on": "Die Stimmen werden verstärkt.",
        "boost_off": "Die Stimmen werden nicht mehr verstärkt.",
        "boost_unsupported": "Dieser Fernseher kann Stimmen noch nicht verstärken. Aktualisiere ihn zuerst.",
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
    if entry := _heard_by_tv(hass, device_id):
        return entry
    if len(entries) == 1:
        return entries[0]
    raise AssistError("no_tv")


def _heard_by_tv(hass: HomeAssistant, device_id: str | None) -> ConfigEntry | None:
    """The TV whose own voice assistant heard the command."""
    if not device_id or not (device := dr.async_get(hass).async_get(device_id)):
        return None
    # The TV's voice assistant is an ESPHome device with the TV's name.
    names = {_simple(device.name or ""), _simple(device.name_by_user or "")}
    return next((entry for entry in hass.config_entries.async_loaded_entries(DOMAIN)
                 if _simple(entry.title) in names), None)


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
        # The TV refuses (400) when Seerr is not set up, not signed in or
        # does not answer; it gives no code to tell these apart.
        if err.status == 400:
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


def _app_by_id(entry: ConfigEntry, app_id: str) -> dict:
    for app in entry.runtime_data.state.get("apps", []):
        if app.get("id") == app_id and app.get("installed"):
            return app
    raise AssistError("no_app", app=app_id)


def _play_app(entry: ConfigEntry, wanted: str) -> dict:
    """The app to play in: a known name ("plex" is Plex HTPC), else any app."""
    app_id = APP_ALIASES.get(" ".join(wanted.casefold().split()))
    if not app_id:
        return _find_app(entry, wanted)
    try:
        return _app_by_id(entry, app_id)
    except AssistError:
        raise AssistError("no_app", app=wanted) from None


async def _play(hass: HomeAssistant, entry: ConfigEntry, app: dict, query: str, language: str | None) -> str:
    """Plays or searches it in the app, through the TV."""
    if app["id"] == "spotify-tv":
        # The Spotify app takes no search: Music Assistant plays it (from
        # Spotify, when it has it) on the TV.
        try:
            player = _music_player(hass, entry)
        except AssistError:
            pass
        else:
            await _play_music(hass, {"entity_id": player, "media_id": query})
            return _text(language, "music", query=query)
    answer = await entry.runtime_data.client.command("play_in_app", app=app["id"], query=query)
    result, title = answer.get("result"), answer.get("title") or query
    if result == "not_found":
        return _text(language, "play_no_game" if app["id"] == "retrodeck" else "play_not_on_plex", query=query)
    key = {"playing": "play_plex", "no_plex": "play_no_plex", "started": "play_game",
           "opened": "play_opened"}.get(result)
    if not key:  # searching
        key = {"plezy": "play_plezy", "browser": "play_web", "twitch-tv": "play_twitch"}.get(app["id"], "play_search")
    return _text(language, key, title=title, query=query, app=app["name"])


# Not part of a camera's name ("the front door camera on the TV").
CAMERA_WORDS = {"camera", "cam", "kamera", "the", "die", "der", "das", "on", "tv", "television", "telly",
                "kacktv", "auf", "dem", "am", "fernseher"}


def _camera_words(text: str) -> str:
    words = re.sub(r"[^a-z0-9äöüß]+", " ", text.casefold()).split()
    return " ".join(w for w in words if w not in CAMERA_WORDS)


def _find_camera(hass: HomeAssistant, spoken: str):
    """The camera whose name fits the spoken one best (the state)."""
    wanted = _camera_words(spoken)
    best, score = None, 0.6
    for state in hass.states.async_all("camera"):
        for name in (state.name, state.entity_id.split(".", 1)[1].replace("_", " ")):
            have = _camera_words(name)
            if not have or not wanted:
                continue
            value = 1.0 if have == wanted else SequenceMatcher(None, wanted, have).ratio()
            if wanted in have.split() or have in wanted.split() or set(wanted.split()) <= set(have.split()):
                value = max(value, 0.8)
            if value > score:
                best, score = state, value
    if best is None:
        raise AssistError("no_camera", camera=spoken)
    return best


async def _camera(hass: HomeAssistant, entry: ConfigEntry, spoken: str, language: str | None) -> str:
    """Shows the camera full screen on the TV (turning it on)."""
    state = _find_camera(hass, spoken)
    try:
        url = await async_stream_url(hass, state.entity_id)
    except CameraStreamError as err:
        raise AssistError("camera_failed", camera=state.name, error=str(err)) from err
    answer = await entry.runtime_data.client.command("camera", url=url, title=state.name,
                                                     seconds=CAMERA_SECONDS, turn_on=True)
    if not answer.get("shown"):
        return _text(language, "camera_standby")
    return _text(language, "camera", camera=state.name)


# Spoken objects -> Frigate's labels (None: any event).
FRIGATE_LABELS = {
    "person": "person", "persons": "person", "people": "person", "personen": "person", "mensch": "person",
    "menschen": "person", "besucher": "person", "car": "car", "cars": "car", "auto": "car", "autos": "car",
    "fahrzeug": "car", "dog": "dog", "hund": "dog", "cat": "cat", "katze": "cat", "package": "package",
    "parcel": "package", "paket": "package", "bicycle": "bicycle", "bike": "bicycle", "fahrrad": "bicycle",
    "motorcycle": "motorcycle", "motorrad": "motorcycle", "bird": "bird", "vogel": "bird",
    "event": None, "recording": None, "motion": None, "ereignis": None, "aufnahme": None, "bewegung": None,
}


async def _frigate_clip(hass: HomeAssistant, entry: ConfigEntry, spoken_camera: str, spoken_label: str | None,
                        language: str | None) -> str:
    """Plays the camera's last event (of the object said) on the TV."""
    state = _find_camera(hass, spoken_camera)
    word = " ".join(re.sub(r"[^a-z0-9äöüß ]+", " ", (spoken_label or "person").casefold()).split())
    label = FRIGATE_LABELS.get(word, FRIGATE_LABELS.get(word.rstrip("s"), word or None))
    try:
        url, title = await async_frigate_clip(hass, state.entity_id, label)
    except NotFrigateCameraError as err:
        raise AssistError("not_frigate", camera=state.name) from err
    except NoFrigateEventError as err:
        raise AssistError("no_clip", camera=state.name, label=spoken_label or label or "event") from err
    except CameraStreamError as err:
        raise AssistError("camera_failed", camera=state.name, error=str(err)) from err
    answer = await entry.runtime_data.client.command("camera", url=url, title=title, seconds=0,
                                                     turn_on=True, live=False)
    if not answer.get("shown"):
        return _text(language, "camera_standby")
    return _text(language, "clip", title=title)


# Spoken numbers (speech-to-text mostly writes digits).
NUMBER_WORDS = {
    "a": 1, "an": 1, "one": 1, "ein": 1, "eine": 1, "einer": 1, "einen": 1, "two": 2, "zwei": 2,
    "three": 3, "drei": 3, "four": 4, "vier": 4, "five": 5, "fünf": 5, "ten": 10, "zehn": 10,
    "fifteen": 15, "fünfzehn": 15, "twenty": 20, "zwanzig": 20, "thirty": 30, "dreißig": 30,
    "dreissig": 30, "forty": 40, "vierzig": 40, "forty-five": 45, "fünfundvierzig": 45, "fifty": 50,
    "fünfzig": 50, "sixty": 60, "sechzig": 60, "ninety": 90, "neunzig": 90,
}
SLEEP_TIMER_MAX = 240  # minutes, as the TV takes


def sleep_minutes(spoken: str | None) -> int | None:
    """Minutes of a spoken duration ("30 minutes", "1.5 hours", "half an
    hour", "eineinhalb Stunden"); 0 for none/off; None if unclear."""
    text = " ".join((spoken or "").casefold().replace(",", ".").split())
    if not text or text in {"off", "aus", "none", "cancel", "stop"}:
        return 0
    text = re.sub(r"^(in|for|to|auf|für|nach) ", "", text)
    if re.search(r"\b(half an hour|halbe stunde|halben stunde)\b", text):
        return 30
    if re.search(r"\b(an hour and a half|one and a half hours?|eineinhalb|anderthalb)\b", text):
        return 90
    if re.search(r"\b(quarter of an hour|viertelstunde)\b", text):
        return 15
    total, found = 0.0, False
    for amount, unit in re.findall(r"([\d.]+|[a-zäöüß-]+)\s+(hours?|hrs?|h|stunden?|std|minutes?|mins?|minuten?|min)\b",
                                    text):
        try:
            value = float(amount)
        except ValueError:
            if amount not in NUMBER_WORDS:
                continue
            value = NUMBER_WORDS[amount]
        total += value * (60 if unit[0] in "hs" else 1)
        found = True
    if not found:
        number = re.fullmatch(r"[\d.]+", text)  # a bare number: minutes
        if not number:
            return None
        total = float(text)
    minutes = round(total)
    return minutes if 0 < minutes <= SLEEP_TIMER_MAX else None


async def _sleep_timer(entry: ConfigEntry, spoken: str | None, language: str | None) -> str:
    minutes = sleep_minutes(spoken)
    if minutes is None:
        return _text(language, "sleep_timer_unclear")
    await entry.runtime_data.client.command("sleep_timer", minutes=minutes)
    return _text(language, "sleep_timer", minutes=minutes) if minutes else _text(language, "sleep_timer_off")


async def _play_music(hass: HomeAssistant, data: dict[str, Any]) -> None:
    """Plays it through Music Assistant (on the TV's player)."""
    try:
        await hass.services.async_call("music_assistant", "play_media", data, blocking=True)
    except HomeAssistantError as err:
        _LOGGER.warning("KackTV voice command: Music Assistant failed: %s", err)
        raise AssistError("music_failed", query=data["media_id"]) from err


async def _run(hass: HomeAssistant, intent_type: str, slots: dict[str, Any],
               device_id: str | None, language: str | None) -> str:
    """Does what was asked; returns the answer to speak."""
    try:
        if slots.get("short"):  # "open YouTube": only said to the TV itself
            if not (entry := _heard_by_tv(hass, device_id)):
                raise AssistError("say_tv", app=slots["label"])
            try:
                app = _app_by_id(entry, slots["app"])
            except AssistError:
                raise AssistError("no_app", app=slots["label"]) from None
            await entry.runtime_data.client.command("launch", app=app["id"])
            return _text(language, "open", app=app["name"])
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
        if intent_type == INTENT_CAMERA:
            return await _camera(hass, entry, slots["camera"], language)
        if intent_type == INTENT_FRIGATE_CLIP:
            return await _frigate_clip(hass, entry, slots["camera"], slots.get("label"), language)
        if intent_type == INTENT_CAMERA_CLOSE:
            await client.command("camera_close")
            return _text(language, "camera_closed")
        if intent_type == INTENT_VOICE_BOOST:
            if "voice_boost" not in entry.runtime_data.state:
                return _text(language, "boost_unsupported")
            on = slots.get("on")
            on = on if isinstance(on, bool) else str(on).casefold() in {"on", "true", "an", "ein"}
            await client.command("voice_boost", on=on)
            return _text(language, "boost_on" if on else "boost_off")
        if intent_type == INTENT_SLEEP_TIMER:
            return await _sleep_timer(entry, slots.get("duration"), language)
        if intent_type == INTENT_PLAY:
            return await _play(hass, entry, _play_app(entry, slots["app"]), slots["query"], language)
        player = _music_player(hass, entry)
        data: dict[str, Any] = {"entity_id": player, "media_id": slots["query"]}
        if slots.get("media_type") in MEDIA_TYPES:
            data["media_type"] = slots["media_type"]
        await _play_music(hass, data)
        return _text(language, "music", query=slots["query"])
    except AssistError as err:
        return _text(language, err.key, **err.values)
    except KackTVAuthError as err:
        _LOGGER.warning("KackTV voice command failed: %s", err)
        return _text(language, "auth")
    except KackTVError as err:
        _LOGGER.warning("KackTV voice command failed: %s", err)
        # status None: no answer at all; else the TV refused the command.
        return _text(language, "failed" if err.status is None else "rejected")
    except Exception:  # every request gets a spoken answer
        _LOGGER.exception("KackTV voice command %s failed", intent_type)
        return _text(language, "error")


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
    _KackTVIntent(INTENT_PLAY, "Plays or finds something in an app on a KackTV TV: a movie or show "
                  "in Plex (plays it right away) or Plezy, a game in RetroDECK, a video on YouTube, a "
                  "channel on Twitch, a title on Prime Video, music on Spotify, or a web search in the "
                  "browser (app 'browser'). Use when an app is named, e.g. 'play Dune on Plex', "
                  "'start Tetris in RetroDECK', 'search the web for the weather'.",
                  {vol.Required("query"): cv.string, vol.Required("app"): cv.string, **TV_NAME}),
    _KackTVIntent(INTENT_CAMERA, "Shows a security camera (e.g. the front door or doorbell camera) "
                  "full screen on a KackTV TV, turning the TV on and pausing what plays. 'camera' is "
                  "the camera's name.",
                  {vol.Required("camera"): cv.string, **TV_NAME}),
    _KackTVIntent(INTENT_CAMERA_CLOSE, "Closes the camera shown on a KackTV TV.", {**TV_NAME}),
    _KackTVIntent(INTENT_FRIGATE_CLIP, "Plays the recording of the last event of a Frigate camera on a "
                  "KackTV TV, e.g. 'show the last person at the front door' or 'who was at the door'. "
                  "'label' is the object (person, car, dog, cat, package, bicycle), empty for any event.",
                  {vol.Required("camera"): cv.string, vol.Optional("label"): cv.string, **TV_NAME}),
    _KackTVIntent(INTENT_SLEEP_TIMER, "Sets the sleep timer of a KackTV TV: it switches off after the "
                  "duration, e.g. 'turn the TV off in 30 minutes'. 'duration' like '30 minutes' or "
                  "'1 hour' (at most 4 hours); 'off' cancels the timer.",
                  {vol.Optional("duration"): cv.string, **TV_NAME}),
    _KackTVIntent(INTENT_VOICE_BOOST, "Switches 'boost voices' of a KackTV TV on or off: voices clearer, "
                  "quiet scenes louder, loud scenes quieter. Use when voices are hard to understand. "
                  "'on' is 'on' or 'off'.",
                  {vol.Required("on"): cv.string, **TV_NAME}),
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

    triggers = [(intent_type, sentences, {}) for intent_type, sentences in SENTENCES.items()]
    # "play … on <app>": the app is in the sentence, not a slot.
    triggers += [(INTENT_PLAY, sentences, {"app": app_id}) for app_id, sentences in PLAY_SENTENCES.items()]
    triggers += [(INTENT_VOICE_BOOST, sentences, {"on": on}) for on, sentences in BOOST_SENTENCES.items()]
    triggers += [(INTENT_OPEN, _short_open_sentences(spoken), {"app": app_id, "short": True, "label": label})
                 for app_id, (spoken, label) in SHORT_OPEN_APPS.items()]
    for intent_type, sentences, fixed in triggers:
        async def action(run_variables: dict, context: Any = None, _type: str = intent_type,
                         _fixed: dict = fixed) -> ScriptRunResult:
            trigger = run_variables["trigger"]
            language = (trigger.get("user_input") or {}).get("language")
            slots = {**dict(trigger.get("slots") or {}), **_fixed}
            speech = await _run(hass, _type, slots, trigger.get("device_id"), language)
            return ScriptRunResult(conversation_response=speech, service_response=None, variables={})

        name = f"KackTV {intent_type}" + (f" {next(iter(fixed.values()))}" if fixed else "")
        try:
            config = await async_validate_trigger_config(
                hass, [{"platform": "conversation", "command": sentences}])
            await async_initialize_triggers(hass, config, action, DOMAIN, name, _log)
        except Exception:  # the built-in agent's sentences are optional; the intents stay
            _LOGGER.exception("Cannot register the KackTV voice sentences for %s", name)


@callback
def _log(level: int, msg: str, **kwargs: Any) -> None:
    _LOGGER.log(level, msg, **kwargs)
