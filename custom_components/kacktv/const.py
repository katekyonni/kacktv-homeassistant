"""Constants for the KackTV integration."""

DOMAIN = "kacktv"
DEFAULT_PORT = 8642
CONF_TOKEN = "token"

# Remote keys accepted by the TV (POST /api/command {"command": "key"}).
KEYS = ["up", "down", "left", "right", "select", "back", "home", "play_pause"]
