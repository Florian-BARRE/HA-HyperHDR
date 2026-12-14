"""The repair raised while HyperHDR still has its default password."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.ha_hyperhdr import _check_default_password, async_remove_entry
from custom_components.ha_hyperhdr.const import DOMAIN


@pytest.mark.parametrize(
    ("admin", "password", "raised"),
    [(True, "hyperhdr", True), (True, "my-own", False), (False, None, False)],
)
async def test_repair(hass: HomeAssistant, admin: bool, password: str | None, raised: bool) -> None:
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_HOST: "h", CONF_PORT: 8090})
    entry.add_to_hass(hass)
    issue = (DOMAIN, f"default_password_{entry.entry_id}")
    issues = ir.async_get(hass).issues
    # Raised by an earlier start.
    entry.runtime_data = SimpleNamespace(admin=True, password="hyperhdr", host="h")
    _check_default_password(hass, entry)
    assert issue in issues

    entry.runtime_data = SimpleNamespace(admin=admin, password=password, host="h")
    _check_default_password(hass, entry)
    assert (issue in issues) is raised

    await async_remove_entry(hass, entry)
    assert issue not in issues
