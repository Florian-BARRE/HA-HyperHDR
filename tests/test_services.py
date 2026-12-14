"""Configuration services: for administrators only, the configuration holds credentials."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import Unauthorized
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import MockConfigEntry, MockUser

from custom_components.ha_hyperhdr.const import DOMAIN


@pytest.mark.parametrize(
    ("service", "data", "method"),
    [("get_config", {}, "get_config"), ("backup", {}, "backup"), ("set_config", {"config": {}}, "set_config")],
)
async def test_administrators_only(
    hass: HomeAssistant, hass_admin_user: MockUser, hass_read_only_user: MockUser, service: str, data: dict, method: str
) -> None:
    assert await async_setup_component(hass, DOMAIN, {})
    entry = MockConfigEntry(domain=DOMAIN, version=2)
    entry.add_to_hass(hass)
    client = SimpleNamespace(**{method: AsyncMock(return_value={"mqtt": {"password": "secret"}})})
    connection = SimpleNamespace(client=client)
    entry.runtime_data = SimpleNamespace(admin=True, primary=connection, connection=lambda _: connection)
    entry.mock_state(hass, ConfigEntryState.LOADED)

    async def call(user_id: str | None):
        return await hass.services.async_call(
            DOMAIN,
            service,
            {"config_entry_id": entry.entry_id, **data},
            blocking=True,
            context=Context(user_id=user_id),
            return_response=service != "set_config",
        )

    with pytest.raises(Unauthorized):
        await call(hass_read_only_user.id)
    getattr(client, method).assert_not_called()
    await call(hass_admin_user.id)
    # An automation has no user.
    await call(None)
    assert getattr(client, method).call_count == 2
    entry.mock_state(hass, ConfigEntryState.NOT_LOADED)
