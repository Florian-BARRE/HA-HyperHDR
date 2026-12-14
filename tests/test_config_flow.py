"""Config flow, with the server check mocked."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

import asyncssh
import pytest
from homeassistant import config_entries
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_PORT, CONF_TOKEN
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers.service_info.ssdp import SsdpServiceInfo
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.ha_hyperhdr.config_flow import AuthRequired, CannotConnect, InvalidAuth, TooOld
from custom_components.ha_hyperhdr.const import CONF_LEGACY_TOKEN, CONF_PRIORITY, DOMAIN
from custom_components.ha_hyperhdr.ssh import SSHAuthError, SSHConnectionError, SSHHostKeyError, SSHSudoError

RESULT = {"id": "533f43e3", "version": "22.0.0", "hostname": "pi", "admin": True}
VALIDATE = "custom_components.ha_hyperhdr.config_flow.validate"
SETUP = "custom_components.ha_hyperhdr.async_setup_entry"


async def test_user_flow(hass: HomeAssistant) -> None:
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    assert result["type"] is FlowResultType.FORM
    with patch(VALIDATE, return_value=RESULT) as validate, patch(SETUP, return_value=True):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_HOST: "192.168.1.20", CONF_PORT: 8090, CONF_PASSWORD: "secret"}
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "HyperHDR pi"
    # The password given is kept, never a token (HyperHDR makes a new one at each start).
    assert result["data"] == {CONF_HOST: "192.168.1.20", CONF_PORT: 8090, CONF_PASSWORD: "secret"}
    validate.assert_called_once_with(hass, "192.168.1.20", 8090, "secret")


async def test_user_flow_errors(hass: HomeAssistant) -> None:
    for error, field, key in (
        (CannotConnect, "base", "cannot_connect"),
        (InvalidAuth, CONF_PASSWORD, "invalid_auth"),
        (AuthRequired, CONF_PASSWORD, "auth_required"),
        (TooOld("20.0.0"), "base", "too_old"),
    ):
        result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
        with patch(VALIDATE, side_effect=error):
            result = await hass.config_entries.flow.async_configure(
                result["flow_id"], {CONF_HOST: "h", CONF_PORT: 8090}
            )
        assert result["type"] is FlowResultType.FORM
        assert result["errors"] == {field: key}


async def test_duplicate_updates_host(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(domain=DOMAIN, unique_id="533f43e3", data={CONF_HOST: "old", CONF_PORT: 8090})
    entry.add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    with patch(VALIDATE, return_value=RESULT), patch(SETUP, return_value=True):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_HOST: "new", CONF_PORT: 8090})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert entry.data[CONF_HOST] == "new"


async def test_ssdp_flow(hass: HomeAssistant) -> None:
    info = SsdpServiceInfo(
        ssdp_usn="uuid:533f43e3::urn:hyperhdr.eu:device:basic:1",
        ssdp_st="urn:hyperhdr.eu:device:basic:1",
        ssdp_location="http://192.168.1.30:8090/description.xml",
        upnp={"friendlyName": "HyperHDR (192.168.1.30)"},
    )
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_SSDP}, data=info
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "discovery_confirm"
    with patch(VALIDATE, return_value=RESULT), patch(SETUP, return_value=True):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    # No password given: nothing kept, the default one is tried at each connection.
    assert result["data"] == {CONF_HOST: "192.168.1.30", CONF_PORT: 8090}


async def test_reauth(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN, unique_id="533f43e3", data={CONF_HOST: "h", CONF_PORT: 8090, CONF_PASSWORD: "old"}
    )
    entry.add_to_hass(hass)
    result = await entry.start_reauth_flow(hass)
    assert result["step_id"] == "reauth_confirm"
    with patch(VALIDATE, return_value=RESULT), patch(SETUP, return_value=True):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_PASSWORD: "new"})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert entry.data == {CONF_HOST: "h", CONF_PORT: 8090, CONF_PASSWORD: "new"}


async def test_options(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(domain=DOMAIN, unique_id="533f43e3", data={CONF_HOST: "h", CONF_PORT: 8090})
    entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.FORM
    with patch(SETUP, return_value=True):
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            {
                CONF_PRIORITY: 100,
                "performance": False,
                "stream_fps": 5,
                "led_interval": 250,
                "ssh": {"ssh_port": 22},
            },
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options[CONF_PRIORITY] == 100


async def test_migration_drops_the_token(hass: HomeAssistant) -> None:
    """0.1.0b2 kept HyperHDR's user token, which dies at each HyperHDR restart."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="533f43e3",
        version=1,
        data={CONF_HOST: "h", CONF_PORT: 8090, CONF_TOKEN: "t" * 128},
    )
    entry.add_to_hass(hass)
    with patch(SETUP, return_value=True):
        assert await hass.config_entries.async_setup(entry.entry_id)
    assert entry.version == 2
    assert entry.data == {CONF_HOST: "h", CONF_PORT: 8090, CONF_LEGACY_TOKEN: True}


SSH_CHECK = "custom_components.ha_hyperhdr.config_flow.ssh_check"
READ_KEY = "custom_components.ha_hyperhdr.config_flow.read_host_key"
OPTIONS = {CONF_PRIORITY: 128, "performance": True, "stream_fps": 10, "led_interval": 200}


def _key() -> str:
    return asyncssh.generate_private_key("ssh-ed25519").export_public_key("openssh").decode().strip()


async def _options(hass: HomeAssistant, entry: MockConfigEntry, ssh: dict, **options):
    result = await hass.config_entries.options.async_init(entry.entry_id)
    return await hass.config_entries.options.async_configure(result["flow_id"], {**OPTIONS, **options, "ssh": ssh})


def _ssh_entry(hass: HomeAssistant, key: str | None = None) -> MockConfigEntry:
    ssh = {"ssh_username": "pi", "ssh_password": "pw", "ssh_port": 22, "ssh_host_key": key} if key else {}
    entry = MockConfigEntry(
        domain=DOMAIN, unique_id="533f43e3", version=2, data={CONF_HOST: "10.0.0.20", CONF_PORT: 8090}, options=ssh
    )
    entry.add_to_hass(hass)
    return entry


async def test_options_ssh_key_is_accepted_then_checked(hass: HomeAssistant) -> None:
    entry = _ssh_entry(hass)
    key = _key()
    with patch(SSH_CHECK) as check, patch(READ_KEY, return_value=key), patch(SETUP, return_value=True):
        result = await _options(hass, entry, {"ssh_username": " pi ", "ssh_password": "pw", "ssh_port": 22})
        assert result["step_id"] == "ssh_key"
        assert result["description_placeholders"]["fingerprint"].startswith("SHA256:")
        # The password waits for the key to be accepted.
        check.assert_not_called()
        result = await hass.config_entries.options.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    check.assert_called_once_with("10.0.0.20", 22, "pi", "pw", key)
    assert entry.options == {
        **OPTIONS,
        "ssh_username": "pi",
        "ssh_password": "pw",
        "ssh_port": 22,
        "ssh_host_key": key,
    }


async def test_options_ssh_unchanged_sends_nothing(hass: HomeAssistant) -> None:
    key = _key()
    entry = _ssh_entry(hass, key)
    with patch(SSH_CHECK) as check, patch(READ_KEY) as read, patch(SETUP, return_value=True):
        result = await _options(hass, entry, {"ssh_username": "pi", "ssh_port": 22}, priority=100)
        assert result["type"] is FlowResultType.CREATE_ENTRY
        check.assert_not_called()
        read.assert_not_called()
        assert entry.options[CONF_PRIORITY] == 100
        assert entry.options["ssh_password"] == "pw"
        assert entry.options["ssh_host_key"] == key

        # No user: SSH is turned off.
        result = await _options(hass, entry, {"ssh_port": 22})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options == OPTIONS


async def test_options_ssh_changed_key_is_asked_for(hass: HomeAssistant) -> None:
    """After a reinstall: the password typed again, then the new key accepted."""
    old, new = _key(), _key()
    entry = _ssh_entry(hass, old)
    ssh = {"ssh_username": "pi", "ssh_password": "pw2", "ssh_port": 22}

    async def check(host: str, port: int, username: str, password: str, host_key: str) -> None:
        if host_key != new:
            raise SSHHostKeyError("changed")

    with patch(SSH_CHECK, side_effect=check), patch(READ_KEY, return_value=new), patch(SETUP, return_value=True):
        result = await _options(hass, entry, ssh)
        assert result["step_id"] == "ssh_key_changed"
        assert entry.options["ssh_host_key"] == old
        result = await hass.config_entries.options.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options["ssh_host_key"] == new
    assert entry.options["ssh_password"] == "pw2"


async def test_options_ssh_errors(hass: HomeAssistant) -> None:
    entry = _ssh_entry(hass)
    ssh = {"ssh_username": "pi", "ssh_password": "pw", "ssh_port": 22}
    result = await _options(hass, entry, {"ssh_username": "pi", "ssh_port": 22})
    assert result["errors"] == {"ssh": "ssh_password_required"}
    with patch(READ_KEY, side_effect=SSHConnectionError("no")):
        result = await _options(hass, entry, ssh)
    assert result["errors"] == {"ssh": "ssh_cannot_connect"}
    key = _key()
    for error, name in (
        (SSHAuthError("no"), "ssh_invalid_auth"),
        (SSHSudoError("no"), "ssh_sudo"),
        (SSHConnectionError("no"), "ssh_cannot_connect"),
    ):
        with patch(READ_KEY, return_value=key), patch(SSH_CHECK, side_effect=error):
            result = await _options(hass, entry, ssh)
            result = await hass.config_entries.options.async_configure(result["flow_id"], {})
        assert result["type"] is FlowResultType.FORM
        assert result["step_id"] == "init"
        assert result["errors"] == {"ssh": name}
    assert "ssh_username" not in entry.options

    # Corrected in the same form.
    with patch(READ_KEY, return_value=key), patch(SSH_CHECK), patch(SETUP, return_value=True):
        result = await hass.config_entries.options.async_configure(result["flow_id"], {**OPTIONS, "ssh": ssh})
        result = await hass.config_entries.options.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY


def _announced(host: str, usn: str = "uuid:533f43e3") -> SsdpServiceInfo:
    return SsdpServiceInfo(
        ssdp_usn=usn,
        ssdp_st="urn:hyperhdr.eu:device:basic:1",
        ssdp_location=f"http://{host}:8090/description.xml",
        upnp={},
    )


async def _discover(hass: HomeAssistant, info: SsdpServiceInfo):
    return await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_SSDP}, data=info)


async def test_announced_address_is_not_taken_without_the_user(hass: HomeAssistant) -> None:
    """Anyone on the network can announce the id of a server with their own address."""
    entry = _ssh_entry(hass)
    data = dict(entry.data)
    result = await _discover(hass, _announced("10.0.0.66"))
    assert result["step_id"] == "moved"
    assert result["description_placeholders"] == {
        "name": entry.title,
        "old": "10.0.0.20:8090",
        "new": "10.0.0.66:8090",
    }
    assert entry.data == data

    # The user says it moved.
    with patch(SETUP, return_value=True):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
        await hass.async_block_till_done()
    assert result["reason"] == "address_updated"
    assert entry.data == {**data, CONF_HOST: "10.0.0.66"}


async def test_new_server_with_the_id_of_a_known_one(hass: HomeAssistant) -> None:
    """Announced as a new server, it tells a known id once connected."""
    entry = _ssh_entry(hass)
    data = dict(entry.data)
    result = await _discover(hass, _announced("10.0.0.66", "uuid:another"))
    assert result["step_id"] == "discovery_confirm"
    with patch(VALIDATE, return_value=RESULT):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["step_id"] == "moved"
    assert entry.data == data


@pytest.mark.parametrize(("host", "connected"), [("10.0.0.20", False), ("10.0.0.66", True)])
async def test_announced_server_already_there(hass: HomeAssistant, host: str, connected: bool) -> None:
    """Same address, or connected where it is: nothing to ask."""
    entry = _ssh_entry(hass)
    data = dict(entry.data)
    if connected:
        entry.mock_state(hass, config_entries.ConfigEntryState.LOADED)
        entry.runtime_data = SimpleNamespace(primary=SimpleNamespace(client=SimpleNamespace(connected=True)))
    result = await _discover(hass, _announced(host))
    assert result["reason"] == "already_configured"
    assert entry.data == data
    entry.mock_state(hass, config_entries.ConfigEntryState.NOT_LOADED)
