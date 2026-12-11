"""Constants for the KackTV integration."""

DOMAIN = "kacktv"
DEFAULT_PORT = 8642
CONF_TOKEN = "token"
# How to wake the TV's NUC ({mac, broadcast}), kept while Wake on LAN is on
# there, so it can be woken when it cannot be reached.
CONF_WAKE_ON_LAN = "wake_on_lan"

# Remote keys accepted by the TV (POST /api/command {"command": "key"}).
KEYS = ["up", "down", "left", "right", "select", "back", "home", "play_pause"]
