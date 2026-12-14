"""Config flow: found on the network or typed in, admin password optional."""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlparse

import voluptuous as vol
from homeassistant.config_entries import (
    SOURCE_RECONFIGURE,
    ConfigEntry,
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

from .api import (
    DEFAULT_PORT,
    HyperHDRAuthError,
    HyperHDRCertificateError,
    HyperHDRClient,
    HyperHDRCommandError,
    HyperHDRError,
    SSLMode,
    certificate_fingerprint,
    ssl_mode,
)
from .const import (
    CONF_LED_INTERVAL,
    CONF_NAME_PREFIX,
    CONF_PERFORMANCE,
    CONF_PRIORITY,
    CONF_SSH_HOST_KEY,
    CONF_SSH_PASSWORD,
    CONF_SSH_PORT,
    CONF_SSH_USERNAME,
    CONF_SSL_FINGERPRINT,
    CONF_STREAM_FPS,
    CONF_USE_SSL,
    DEFAULT_LED_INTERVAL,
    DEFAULT_PASSWORD,
    DEFAULT_PRIORITY,
    DEFAULT_STREAM_FPS,
    DOMAIN,
    MIN_VERSION,
)
from .ssh import DEFAULT_SSH_PORT, SSHAuthError, SSHError, SSHHostKeyError, SSHSudoError
from .ssh import check as ssh_check

_LOGGER = logging.getLogger(__name__)

SSH_FIELDS = (CONF_SSH_USERNAME, CONF_SSH_PASSWORD, CONF_SSH_PORT, CONF_SSH_HOST_KEY)

PASSWORD = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))


class CannotConnect(Exception):
    pass


class UntrustedCertificate(CannotConnect):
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


async def validate(
    hass: HomeAssistant, host: str, port: int, password: str | None, ssl: SSLMode = False
) -> dict[str, Any]:
    """Connects, logs in, checks the version. Returns id, version, hostname, admin."""
    client = HyperHDRClient(host, port, session=async_get_clientsession(hass), ssl=ssl)
    try:
        await client.connect()
    except HyperHDRCertificateError as err:
        raise UntrustedCertificate from err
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


class HyperHDRConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 2

    def __init__(self) -> None:
        self._host: str | None = None
        self._port: int = DEFAULT_PORT
        self._name: str | None = None
        #: A form waiting for its server's certificate to be accepted.
        self._waiting: dict[str, Any] = {}
        self._server: tuple[str, int] | None = None
        self._fingerprint: str | None = None
        self._accepted: str | None = None

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: Any) -> HyperHDROptionsFlow:
        return HyperHDROptionsFlow()

    async def _check(
        self, host: str, port: int, password: str | None, errors: dict[str, str], ssl: SSLMode = False
    ) -> dict[str, Any] | None:
        try:
            return await validate(self.hass, host, port, password or None, ssl)
        except UntrustedCertificate:
            errors["base"] = "certificate"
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

    async def _check_input(
        self, user_input: dict[str, Any], errors: dict[str, str], known: Mapping[str, Any] | None = None
    ) -> tuple[dict[str, Any] | None, dict[str, Any]]:
        """Checks the address of a form; returns the server and the data to connect to it."""
        host = user_input[CONF_HOST].strip()
        port = int(user_input[CONF_PORT])
        use_ssl = bool(user_input.get(CONF_USE_SSL))
        fingerprint = None
        if use_ssl:
            if self._server == (host, port):
                fingerprint = self._accepted
            elif known and (known[CONF_HOST], known[CONF_PORT]) == (host, port):
                fingerprint = known.get(CONF_SSL_FINGERPRINT)
        connection = self._data(host, port, None, use_ssl, fingerprint)
        result = await self._check(host, port, user_input.get(CONF_PASSWORD), errors, ssl_mode(use_ssl, fingerprint))
        if errors.get("base") == "certificate":
            try:
                self._fingerprint = await certificate_fingerprint(host, port)
            except HyperHDRError:
                errors["base"] = "cannot_connect"
            else:
                self._server, self._accepted, self._waiting = (host, port), None, user_input
        return result, connection

    async def async_step_certificate(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """A certificate no authority vouches for: the user compares it and accepts it."""
        assert self._server is not None and self._fingerprint is not None
        if user_input is not None:
            self._accepted = self._fingerprint
            if self.source == SOURCE_RECONFIGURE:
                return await self.async_step_reconfigure(self._waiting)
            return await self.async_step_user(self._waiting)
        pairs = [self._fingerprint[index : index + 2].upper() for index in range(0, len(self._fingerprint), 2)]
        return self.async_show_form(
            step_id="certificate",
            data_schema=vol.Schema({}),
            description_placeholders={
                "host": f"{self._server[0]}:{self._server[1]}",
                "fingerprint": ":".join(pairs),
            },
        )

    def _discovered(self, entry: ConfigEntry | None, host: str, port: int) -> dict[str, Any]:
        """New address of a known server, found on the network, which only tells its plain port."""
        if entry is None or not entry.data.get(CONF_USE_SSL):
            return {CONF_HOST: host, CONF_PORT: port}
        # A public certificate goes with its host name: that one stays.
        return {CONF_HOST: host} if entry.data.get(CONF_SSL_FINGERPRINT) else {}

    def _data(
        self, host: str, port: int, password: str | None, use_ssl: bool = False, fingerprint: str | None = None
    ) -> dict[str, Any]:
        """The password is kept only when one was given: HyperHDR's token for
        it changes each time HyperHDR starts, the password does not."""
        data: dict[str, Any] = {CONF_HOST: host, CONF_PORT: port}
        if password:
            data[CONF_PASSWORD] = password
        if use_ssl:
            data[CONF_USE_SSL] = True
            if fingerprint:
                data[CONF_SSL_FINGERPRINT] = fingerprint
        return data

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            result, connection = await self._check_input(user_input, errors)
            if errors.get("base") == "certificate":
                return await self.async_step_certificate()
            if result:
                await self.async_set_unique_id(result["id"])
                self._abort_if_unique_id_configured(
                    updates={CONF_USE_SSL: False, CONF_SSL_FINGERPRINT: None, **connection}
                )
                if password := user_input.get(CONF_PASSWORD):
                    connection[CONF_PASSWORD] = password
                return self.async_create_entry(title=f"HyperHDR {result['hostname']}", data=connection)
        schema = vol.Schema(
            {
                vol.Required(CONF_HOST, default=(user_input or {}).get(CONF_HOST, "")): str,
                vol.Required(CONF_PORT, default=(user_input or {}).get(CONF_PORT, DEFAULT_PORT)): vol.All(
                    vol.Coerce(int), vol.Range(min=1, max=65535)
                ),
                vol.Required(CONF_USE_SSL, default=(user_input or {}).get(CONF_USE_SSL, False)): BooleanSelector(),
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
        if unique:
            known = await self.async_set_unique_id(unique)
            self._abort_if_unique_id_configured(updates=self._discovered(known, self._host, self._port))
        self._name = discovery_info.upnp.get("friendlyName") or self._host
        self.context["title_placeholders"] = {"name": self._name}
        return await self.async_step_discovery_confirm()

    async def async_step_discovery_confirm(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        assert self._host is not None
        if user_input is not None:
            result = await self._check(self._host, self._port, user_input.get(CONF_PASSWORD), errors)
            if result:
                known = await self.async_set_unique_id(result["id"], raise_on_progress=False)
                self._abort_if_unique_id_configured(updates=self._discovered(known, self._host, self._port))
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
            host, port = entry.data[CONF_HOST], entry.data[CONF_PORT]
            use_ssl = bool(entry.data.get(CONF_USE_SSL))
            fingerprint = entry.data.get(CONF_SSL_FINGERPRINT)
            password = user_input.get(CONF_PASSWORD)
            result = await self._check(host, port, password, errors, ssl_mode(use_ssl, fingerprint))
            if result:
                return self.async_update_reload_and_abort(
                    entry, data=self._data(host, port, password, use_ssl, fingerprint)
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
            result, connection = await self._check_input(user_input, errors, entry.data)
            if errors.get("base") == "certificate":
                return await self.async_step_certificate()
            if result:
                await self.async_set_unique_id(result["id"])
                self._abort_if_unique_id_mismatch(reason="wrong_server")
                if password := user_input.get(CONF_PASSWORD) or entry.data.get(CONF_PASSWORD):
                    connection[CONF_PASSWORD] = password
                return self.async_update_reload_and_abort(entry, data=connection)
        schema = vol.Schema(
            {
                vol.Required(CONF_HOST, default=entry.data[CONF_HOST]): str,
                vol.Required(CONF_PORT, default=entry.data[CONF_PORT]): vol.All(
                    vol.Coerce(int), vol.Range(min=1, max=65535)
                ),
                vol.Required(CONF_USE_SSL, default=bool(entry.data.get(CONF_USE_SSL))): BooleanSelector(),
                vol.Optional(CONF_PASSWORD): PASSWORD,
            }
        )
        return self.async_show_form(step_id="reconfigure", data_schema=schema, errors=errors)


class HyperHDROptionsFlow(OptionsFlowWithReload):
    async def _ssh(self, values: dict[str, Any], errors: dict[str, str]) -> dict[str, Any] | None:
        """SSH settings to keep, checked by logging in; `{}` turns SSH off."""
        options = self.config_entry.options
        username = str(values.get(CONF_SSH_USERNAME) or "").strip()
        if not username:
            return {}
        port = int(values.get(CONF_SSH_PORT) or DEFAULT_SSH_PORT)
        # Left empty, the password kept for the same user stays.
        password = values.get(CONF_SSH_PASSWORD) or (
            options.get(CONF_SSH_PASSWORD) if options.get(CONF_SSH_USERNAME) == username else None
        )
        if not password:
            errors["ssh"] = "ssh_password_required"
            return None
        try:
            # A new check learns the machine's key again (after a reinstall).
            host_key = await ssh_check(self.config_entry.data[CONF_HOST], port, username, password)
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
        else:
            return {
                CONF_SSH_USERNAME: username,
                CONF_SSH_PASSWORD: password,
                CONF_SSH_PORT: port,
                CONF_SSH_HOST_KEY: host_key,
            }
        return None

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        options = self.config_entry.options
        if user_input is not None:
            values = dict(user_input)
            ssh = await self._ssh(values.pop("ssh", {}) or {}, errors)
            if ssh is not None:
                data = {
                    key: int(value) if isinstance(value, float) else value
                    for key, value in values.items()
                    if key not in SSH_FIELDS
                }
                prefix = str(data.pop(CONF_NAME_PREFIX, "") or "").strip()
                if prefix:
                    data[CONF_NAME_PREFIX] = prefix
                return self.async_create_entry(data={**data, **ssh})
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
