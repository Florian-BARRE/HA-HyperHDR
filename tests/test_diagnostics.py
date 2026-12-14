"""Diagnostics: downloaded files end up in public issues, so no credentials in them."""

from __future__ import annotations

import json

from homeassistant.components.diagnostics import REDACTED
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_PORT
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.ha_hyperhdr.const import (
    CONF_PRIORITY,
    CONF_SSH_HOST_KEY,
    CONF_SSH_PASSWORD,
    CONF_SSH_PORT,
    CONF_SSH_USERNAME,
    DOMAIN,
)
from custom_components.ha_hyperhdr.diagnostics import async_get_config_entry_diagnostics
from custom_components.ha_hyperhdr.hub import HyperHDRHub, InstanceConnection


async def test_credentials_are_redacted(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=2,
        data={CONF_HOST: "10.0.0.20", CONF_PORT: 8090, CONF_PASSWORD: "admin-secret"},
        options={
            CONF_PRIORITY: 100,
            CONF_SSH_USERNAME: "ssh-user",
            CONF_SSH_PASSWORD: "ssh-secret",
            CONF_SSH_PORT: 22,
            CONF_SSH_HOST_KEY: "ssh-ed25519 AAAA",
        },
    )
    entry.add_to_hass(hass)
    # The real hub, not connected: nothing is sent.
    hub = HyperHDRHub(hass, entry)
    entry.runtime_data = hub
    connection = InstanceConnection(hub, 0, "first")
    hub.instances[0] = connection
    # HyperHDR's settings hold credentials of its own (with admin rights).
    settings = {
        "device": {"type": "home_assistant", "longLivedAccessToken": "ha-secret", "clientkey": "hue-secret"},
        "mqtt": {"host": "10.0.0.1", "username": "mqtt-user", "password": "mqtt-secret"},
    }
    connection.state.settings = settings
    hub.server.settings = settings

    result = await async_get_config_entry_diagnostics(hass, entry)

    assert result["entry"][CONF_PASSWORD] == REDACTED
    assert result["options"] == {
        CONF_PRIORITY: 100,
        CONF_SSH_USERNAME: REDACTED,
        CONF_SSH_PASSWORD: REDACTED,
        CONF_SSH_PORT: 22,
        # Public, and useful to debug.
        CONF_SSH_HOST_KEY: "ssh-ed25519 AAAA",
    }
    device = {"type": "home_assistant", "longLivedAccessToken": REDACTED, "clientkey": REDACTED}
    assert result["server"]["settings"]["device"] == device
    assert result["instances"][0]["state"]["settings"]["device"] == device
    text = json.dumps(result)
    for secret in ("admin-secret", "ssh-user", "ssh-secret", "ha-secret", "hue-secret", "mqtt-user", "mqtt-secret"):
        assert secret not in text
