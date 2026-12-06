"""Config flow: find the TV (zeroconf or address) and pair with the code it shows."""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigFlow, ConfigFlowResult
from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.service_info.zeroconf import ZeroconfServiceInfo

from .api import KackTVClient, KackTVError
from .const import CONF_TOKEN, DEFAULT_PORT, DOMAIN


class KackTVConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

    def __init__(self) -> None:
        self._host = ""
        self._port = DEFAULT_PORT
        self._name = "KackTV"

    def _client(self, token: str | None = None) -> KackTVClient:
        return KackTVClient(async_get_clientsession(self.hass), self._host, self._port, token)

    async def _identify(self) -> None:
        info = await self._client().info()
        self._name = info.get("name") or "KackTV"
        await self.async_set_unique_id(info["id"])

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            self._host, self._port = user_input[CONF_HOST], user_input[CONF_PORT]
            try:
                await self._identify()
            except KackTVError:
                errors["base"] = "cannot_connect"
            else:
                self._abort_if_unique_id_configured(updates={CONF_HOST: self._host, CONF_PORT: self._port})
                return await self.async_step_pair()
        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema({vol.Required(CONF_HOST, default=self._host): str,
                                    vol.Required(CONF_PORT, default=DEFAULT_PORT): int}),
            errors=errors,
        )

    async def async_step_zeroconf(self, discovery_info: ZeroconfServiceInfo) -> ConfigFlowResult:
        """Also how a known TV gets its new address: the unique id matches and
        the stored host is updated (and the entry reloaded) below."""
        # Prefer IPv4: a global IPv6 prefix can change more often.
        ipv4 = [ip for ip in discovery_info.ip_addresses if ip.version == 4 and not ip.is_link_local]
        if ipv4:
            self._host = str(ipv4[0])
        elif discovery_info.ip_address and discovery_info.ip_address.is_link_local:
            return self.async_abort(reason="cannot_connect")
        else:
            self._host = discovery_info.host
        self._port = discovery_info.port or DEFAULT_PORT
        try:
            await self._identify()
        except KackTVError:
            return self.async_abort(reason="cannot_connect")
        self._abort_if_unique_id_configured(updates={CONF_HOST: self._host, CONF_PORT: self._port})
        self.context["title_placeholders"] = {"name": self._name}
        return await self.async_step_confirm()

    async def async_step_confirm(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            return await self.async_step_pair()
        return self.async_show_form(step_id="confirm", description_placeholders={"name": self._name})

    async def async_step_pair(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Shows a code on the TV; the user types it in here."""
        errors: dict[str, str] = {}
        if user_input is None:
            try:
                await self._client().pair_start("Home Assistant")
            except KackTVError as err:
                if "409" in str(err):
                    errors["base"] = "pairing_busy"
                else:
                    return self.async_abort(reason="cannot_connect")
        else:
            try:
                result = await self._client().pair_finish(user_input["code"])
            except KackTVError as err:
                errors["base"] = "invalid_code" if "403" in str(err) else "cannot_connect"
            else:
                data = {CONF_HOST: self._host, CONF_PORT: self._port, CONF_TOKEN: result["token"]}
                if self.source == "reauth":
                    return self.async_update_reload_and_abort(self._get_reauth_entry(), data=data)
                return self.async_create_entry(title=self._name, data=data)
        return self.async_show_form(
            step_id="pair",
            data_schema=vol.Schema({vol.Required("code"): str}),
            errors=errors,
            description_placeholders={"name": self._name},
        )

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> ConfigFlowResult:
        self._host, self._port = entry_data[CONF_HOST], entry_data[CONF_PORT]
        return await self.async_step_pair()
