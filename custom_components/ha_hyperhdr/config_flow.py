"""Config flow: found on the network or typed in, admin password optional."""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlparse

import voluptuous as vol
from homeassistant.config_entries import (
    SOURCE_IGNORE,
    ConfigEntry,
    ConfigEntryState,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlowWithReload,
)
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_PORT
from homeassistant.core import HomeAssistant, callback
from homeassistant.data_entry_flow import section
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    BooleanSelector,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)
from homeassistant.helpers.service_info.ssdp import SsdpServiceInfo

from .api import DEFAULT_PORT, HyperHDRAuthError, HyperHDRClient, HyperHDRCommandError, HyperHDRError
from .const import (
    CONF_LED_INTERVAL,
    CONF_NAME_PREFIX,
    CONF_PERFORMANCE,
    CONF_PRIORITY,
    CONF_SSH_HOST_KEY,
    CONF_SSH_PASSWORD,
    CONF_SSH_PORT,
    CONF_SSH_USERNAME,
    CONF_STREAM_FPS,
    DEFAULT_LED_INTERVAL,
    DEFAULT_PASSWORD,
    DEFAULT_PRIORITY,
    DEFAULT_STREAM_FPS,
    DOMAIN,
    MIN_VERSION,
)
from .ssh import DEFAULT_SSH_PORT, SSHAuthError, SSHError, SSHHostKeyError, SSHSudoError, read_host_key
from .ssh import check as ssh_check
from .ssh import fingerprint as ssh_fingerprint

_LOGGER = logging.getLogger(__name__)

SSH_FIELDS = (CONF_SSH_USERNAME, CONF_SSH_PASSWORD, CONF_SSH_PORT, CONF_SSH_HOST_KEY)

PASSWORD = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))


class CannotConnect(Exception):
    pass


class InvalidAuth(Exception):
    pass


class AuthRequired(Exception):
    pass


class TooOld(Exception):
    def __init__(self, version: str) -> None:
        super().__init__(version)
        self.version = version


def _version(text: str) -> tuple[int, ...]:
    return tuple(int(part) for part in re.findall(r"\d+", text)[:3]) or (0,)


async def validate(hass: HomeAssistant, host: str, port: int, password: str | None) -> dict[str, Any]:
    """Connects, logs in, checks the version. Returns id, version, hostname, admin."""
    client = HyperHDRClient(host, port, session=async_get_clientsession(hass, verify_ssl=False))
    try:
        await client.connect()
    except HyperHDRError as err:
        raise CannotConnect from err
    try:
        try:
            await client.login(password or DEFAULT_PASSWORD)
        except HyperHDRAuthError as err:
            if password:
                raise InvalidAuth from err
            # Not the default password: no admin rights, the basics still work.
        try:
            info = await client.sys_info()
            server = await client.server_info()
        except HyperHDRCommandError as err:
            raise AuthRequired from err
        hyperhdr = info.get("hyperhdr") or {}
        version = str(hyperhdr.get("version", ""))
        if _version(version) < MIN_VERSION:
            raise TooOld(version)
        return {
            "id": str(hyperhdr.get("id") or f"{host}:{port}"),
            "version": version,
            "hostname": str(server.get("hostname") or host),
            "admin": client.admin,
        }
    except HyperHDRError as err:
        raise CannotConnect from err
    finally:
        await client.close()


def _connected(entry: ConfigEntry) -> bool:
    """Connected where it is: whatever is announced elsewhere is not a move."""
    if entry.state is not ConfigEntryState.LOADED:
        return False
    primary = entry.runtime_data.primary
    return bool(primary and primary.client.connected)


class HyperHDRConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 2

    def __init__(self) -> None:
        self._host: str | None = None
        self._port: int = DEFAULT_PORT
        self._name: str | None = None
        self._moved: ConfigEntry | None = None

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: Any) -> HyperHDROptionsFlow:
        return HyperHDROptionsFlow()

    async def _check(self, host: str, port: int, password: str | None, errors: dict[str, str]) -> dict[str, Any] | None:
        try:
            return await validate(self.hass, host, port, password or None)
        except CannotConnect:
            errors["base"] = "cannot_connect"
        except InvalidAuth:
            errors[CONF_PASSWORD] = "invalid_auth"
        except AuthRequired:
            errors[CONF_PASSWORD] = "auth_required"
        except TooOld:
            errors["base"] = "too_old"
        except Exception:
            _LOGGER.exception("Unexpected error while checking HyperHDR %s", host)
            errors["base"] = "unknown"
        return None

    def _data(self, host: str, port: int, password: str | None) -> dict[str, Any]:
        """The password is kept only when one was given: HyperHDR's token for
        it changes each time HyperHDR starts, the password does not."""
        data: dict[str, Any] = {CONF_HOST: host, CONF_PORT: port}
        if password:
            data[CONF_PASSWORD] = password
        return data

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            host = user_input[CONF_HOST].strip()
            port = int(user_input[CONF_PORT])
            result = await self._check(host, port, user_input.get(CONF_PASSWORD), errors)
            if result:
                await self.async_set_unique_id(result["id"])
                self._abort_if_unique_id_configured(updates={CONF_HOST: host, CONF_PORT: port})
                return self.async_create_entry(
                    title=f"HyperHDR {result['hostname']}",
                    data=self._data(host, port, user_input.get(CONF_PASSWORD)),
                )
        schema = vol.Schema(
            {
                vol.Required(CONF_HOST, default=(user_input or {}).get(CONF_HOST, "")): str,
                vol.Required(CONF_PORT, default=(user_input or {}).get(CONF_PORT, DEFAULT_PORT)): vol.All(
                    vol.Coerce(int), vol.Range(min=1, max=65535)
                ),
                vol.Optional(CONF_PASSWORD): PASSWORD,
            }
        )
        return self.async_show_form(step_id="user", data_schema=schema, errors=errors)

    async def async_step_ssdp(self, discovery_info: SsdpServiceInfo) -> ConfigFlowResult:
        location = urlparse(discovery_info.ssdp_location or "")
        if not location.hostname:
            return self.async_abort(reason="cannot_connect")
        self._host = location.hostname
        self._port = location.port or DEFAULT_PORT
        unique = discovery_info.ssdp_usn.split("::")[0].removeprefix("uuid:") if discovery_info.ssdp_usn else None
        if unique and (known := await self.async_set_unique_id(unique)):
            return await self._known_server(known)
        self._name = discovery_info.upnp.get("friendlyName") or self._host
        self.context["title_placeholders"] = {"name": self._name}
        return await self.async_step_discovery_confirm()

    async def _known_server(self, entry: ConfigEntry) -> ConfigFlowResult:
        """A server already set up, announced on the network.

        Anyone there can announce its id with another address, where the entry
        would then send its password: a new address is only taken from the user.
        """
        same = (entry.data.get(CONF_HOST), entry.data.get(CONF_PORT)) == (self._host, self._port)
        if entry.source == SOURCE_IGNORE or entry.disabled_by or same or _connected(entry):
            self._abort_if_unique_id_configured()
        self._moved = entry
        self.context["title_placeholders"] = {"name": entry.title}
        return await self.async_step_moved()

    async def async_step_moved(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        assert self._moved is not None
        entry = self._moved
        if user_input is not None:
            return self.async_update_reload_and_abort(
                entry, data_updates={CONF_HOST: self._host, CONF_PORT: self._port}, reason="address_updated"
            )
        return self.async_show_form(
            step_id="moved",
            data_schema=vol.Schema({}),
            description_placeholders={
                "name": entry.title,
                "old": f"{entry.data[CONF_HOST]}:{entry.data[CONF_PORT]}",
                "new": f"{self._host}:{self._port}",
            },
        )

    async def async_step_discovery_confirm(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        assert self._host is not None
        if user_input is not None:
            result = await self._check(self._host, self._port, user_input.get(CONF_PASSWORD), errors)
            if result:
                if known := await self.async_set_unique_id(result["id"], raise_on_progress=False):
                    return await self._known_server(known)
                return self.async_create_entry(
                    title=f"HyperHDR {result['hostname']}",
                    data=self._data(self._host, self._port, user_input.get(CONF_PASSWORD)),
                )
        return self.async_show_form(
            step_id="discovery_confirm",
            data_schema=vol.Schema({vol.Optional(CONF_PASSWORD): PASSWORD}),
            description_placeholders={"name": self._name or self._host, "host": f"{self._host}:{self._port}"},
            errors=errors,
        )

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> ConfigFlowResult:
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        entry = self._get_reauth_entry()
        if user_input is not None:
            result = await self._check(
                entry.data[CONF_HOST], entry.data[CONF_PORT], user_input.get(CONF_PASSWORD), errors
            )
            if result:
                return self.async_update_reload_and_abort(
                    entry,
                    data=self._data(entry.data[CONF_HOST], entry.data[CONF_PORT], user_input.get(CONF_PASSWORD)),
                )
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema({vol.Required(CONF_PASSWORD): PASSWORD}),
            description_placeholders={"host": entry.data[CONF_HOST]},
            errors=errors,
        )

    async def async_step_reconfigure(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        entry = self._get_reconfigure_entry()
        if user_input is not None:
            host = user_input[CONF_HOST].strip()
            port = int(user_input[CONF_PORT])
            result = await self._check(host, port, user_input.get(CONF_PASSWORD), errors)
            if result:
                await self.async_set_unique_id(result["id"])
                self._abort_if_unique_id_mismatch(reason="wrong_server")
                password = user_input.get(CONF_PASSWORD) or entry.data.get(CONF_PASSWORD)
                return self.async_update_reload_and_abort(entry, data=self._data(host, port, password))
        schema = vol.Schema(
            {
                vol.Required(CONF_HOST, default=entry.data[CONF_HOST]): str,
                vol.Required(CONF_PORT, default=entry.data[CONF_PORT]): vol.All(
                    vol.Coerce(int), vol.Range(min=1, max=65535)
                ),
                vol.Optional(CONF_PASSWORD): PASSWORD,
            }
        )
        return self.async_show_form(step_id="reconfigure", data_schema=schema, errors=errors)


class HyperHDROptionsFlow(OptionsFlowWithReload):
    def __init__(self) -> None:
        #: Options waiting for the machine's SSH key to be accepted.
        self._waiting: dict[str, Any] = {}
        self._ssh_login: dict[str, Any] = {}

    async def _ssh(self, values: dict[str, Any], errors: dict[str, str]) -> dict[str, Any] | None:
        """SSH settings to keep; `{}` turns SSH off, None with no error asks for the key.

        Unchanged, they are kept as they are. Otherwise they are checked by
        logging in, only to the machine whose key was accepted.
        """
        options = self.config_entry.options
        username = str(values.get(CONF_SSH_USERNAME) or "").strip()
        if not username:
            return {}
        port = int(values.get(CONF_SSH_PORT) or DEFAULT_SSH_PORT)
        host_key = options.get(CONF_SSH_HOST_KEY)
        typed = values.get(CONF_SSH_PASSWORD)
        # Left empty, the password kept for the same user stays.
        password = typed or (options.get(CONF_SSH_PASSWORD) if options.get(CONF_SSH_USERNAME) == username else None)
        if not password:
            errors["ssh"] = "ssh_password_required"
            return None
        ssh = {CONF_SSH_USERNAME: username, CONF_SSH_PASSWORD: password, CONF_SSH_PORT: port}
        if host_key:
            ssh[CONF_SSH_HOST_KEY] = host_key
            if not typed and port == options.get(CONF_SSH_PORT, DEFAULT_SSH_PORT):
                return ssh
            if await self._ssh_check(ssh, errors):
                return ssh
            if errors["ssh"] != "ssh_host_key":
                return None
            # Reinstalled, or another machine: the user tells.
            errors.clear()
        try:
            ssh[CONF_SSH_HOST_KEY] = await read_host_key(self.config_entry.data[CONF_HOST], port)
        except SSHError:
            errors["ssh"] = "ssh_cannot_connect"
            return None
        self._ssh_login = ssh
        return None

    async def _ssh_check(self, ssh: dict[str, Any], errors: dict[str, str]) -> bool:
        try:
            await ssh_check(
                self.config_entry.data[CONF_HOST],
                ssh[CONF_SSH_PORT],
                ssh[CONF_SSH_USERNAME],
                ssh[CONF_SSH_PASSWORD],
                ssh[CONF_SSH_HOST_KEY],
            )
        except SSHAuthError:
            errors["ssh"] = "ssh_invalid_auth"
        except SSHSudoError:
            errors["ssh"] = "ssh_sudo"
        except SSHHostKeyError:
            errors["ssh"] = "ssh_host_key"
        except SSHError:
            errors["ssh"] = "ssh_cannot_connect"
        except Exception:
            _LOGGER.exception("Unexpected error while checking SSH")
            errors["ssh"] = "unknown"
        return not errors

    async def async_step_ssh_key(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """The machine's key, new or changed: accepted before the password is sent."""
        ssh = self._ssh_login
        if user_input is not None:
            errors: dict[str, str] = {}
            if await self._ssh_check(ssh, errors):
                return self._save(self._waiting, ssh)
            return self._form(self._waiting, errors)
        known = self.config_entry.options.get(CONF_SSH_HOST_KEY)
        return self.async_show_form(
            step_id="ssh_key_changed" if known else "ssh_key",
            data_schema=vol.Schema({}),
            description_placeholders={
                "host": f"{self.config_entry.data[CONF_HOST]}:{ssh[CONF_SSH_PORT]}",
                "fingerprint": ssh_fingerprint(ssh[CONF_SSH_HOST_KEY]),
            },
        )

    async def async_step_ssh_key_changed(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return await self.async_step_ssh_key(user_input)

    def _save(self, user_input: dict[str, Any], ssh: dict[str, Any]) -> ConfigFlowResult:
        data = {
            key: int(value) if isinstance(value, float) else value
            for key, value in user_input.items()
            if key not in SSH_FIELDS and key != "ssh"
        }
        prefix = str(data.pop(CONF_NAME_PREFIX, "") or "").strip()
        if prefix:
            data[CONF_NAME_PREFIX] = prefix
        return self.async_create_entry(data={**data, **ssh})

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            ssh = await self._ssh(user_input.get("ssh") or {}, errors)
            if ssh is not None:
                return self._save(user_input, ssh)
            if not errors:
                self._waiting = user_input
                return await self.async_step_ssh_key()
        return self._form(user_input, errors)

    def _form(self, user_input: dict[str, Any] | None, errors: dict[str, str]) -> ConfigFlowResult:
        options = self.config_entry.options
        current = user_input or {}
        ssh_current = current.get("ssh") or {}
        schema = vol.Schema(
            {
                vol.Optional(
                    CONF_NAME_PREFIX,
                    description={"suggested_value": current.get(CONF_NAME_PREFIX, options.get(CONF_NAME_PREFIX))},
                ): TextSelector(),
                vol.Required(CONF_PRIORITY, default=options.get(CONF_PRIORITY, DEFAULT_PRIORITY)): NumberSelector(
                    NumberSelectorConfig(min=1, max=253, step=1, mode=NumberSelectorMode.BOX)
                ),
                vol.Required(CONF_PERFORMANCE, default=options.get(CONF_PERFORMANCE, True)): BooleanSelector(),
                vol.Required(CONF_STREAM_FPS, default=options.get(CONF_STREAM_FPS, DEFAULT_STREAM_FPS)): NumberSelector(
                    NumberSelectorConfig(
                        min=1, max=30, step=1, mode=NumberSelectorMode.SLIDER, unit_of_measurement="fps"
                    )
                ),
                vol.Required(
                    CONF_LED_INTERVAL, default=options.get(CONF_LED_INTERVAL, DEFAULT_LED_INTERVAL)
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=50, max=2000, step=50, mode=NumberSelectorMode.SLIDER, unit_of_measurement="ms"
                    )
                ),
                vol.Required("ssh"): section(
                    vol.Schema(
                        {
                            vol.Optional(
                                CONF_SSH_USERNAME,
                                description={
                                    "suggested_value": ssh_current.get(
                                        CONF_SSH_USERNAME, options.get(CONF_SSH_USERNAME)
                                    )
                                },
                            ): TextSelector(),
                            vol.Optional(CONF_SSH_PASSWORD): PASSWORD,
                            vol.Required(
                                CONF_SSH_PORT,
                                default=ssh_current.get(CONF_SSH_PORT, options.get(CONF_SSH_PORT, DEFAULT_SSH_PORT)),
                            ): NumberSelector(
                                NumberSelectorConfig(min=1, max=65535, step=1, mode=NumberSelectorMode.BOX)
                            ),
                        }
                    ),
                    {"collapsed": not options.get(CONF_SSH_USERNAME) and "ssh" not in errors},
                ),
            }
        )
        return self.async_show_form(step_id="init", data_schema=schema, errors=errors)
