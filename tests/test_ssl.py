"""Encrypted connection: the password only goes to a trusted or accepted certificate."""

from __future__ import annotations

import asyncio
import datetime
import hashlib
import ssl
import threading
from dataclasses import dataclass, field
from unittest.mock import patch

import aiohttp
import pytest
from aiohttp import web
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from homeassistant import config_entries
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_PORT
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers.service_info.ssdp import SsdpServiceInfo
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.ha_hyperhdr.api import (
    HyperHDRCertificateError,
    HyperHDRClient,
    certificate_fingerprint,
    ssl_mode,
)
from custom_components.ha_hyperhdr.const import CONF_SSL_FINGERPRINT, CONF_USE_SSL, DOMAIN

from .conftest import LIVE_HOST, live

LIVE_SSL_PORT = 8092
SETUP = "custom_components.ha_hyperhdr.async_setup_entry"


@dataclass
class Server:
    port: int = 0
    fingerprint: str = ""
    received: list[dict] = field(default_factory=list)


@pytest.fixture
async def server(tmp_path, socket_enabled):
    """A HyperHDR with a certificate of its own, that no authority signed."""
    state = Server()
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "hyperhdr")])
    now = datetime.datetime.now(datetime.UTC)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(1)
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=1))
        .sign(key, hashes.SHA256())
    )
    pem = tmp_path / "server.pem"
    pem.write_bytes(
        certificate.public_bytes(serialization.Encoding.PEM)
        + key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    )
    state.fingerprint = hashlib.sha256(certificate.public_bytes(serialization.Encoding.DER)).hexdigest()
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(pem)

    infos = {
        "sysinfo": {"hyperhdr": {"id": "533f43e3", "version": "22.0.0"}},
        "serverinfo": {"hostname": "pi"},
    }

    async def handler(request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        async for message in ws:
            data = message.json()
            state.received.append(data)
            await ws.send_json(
                {
                    "command": data["command"],
                    "tan": data["tan"],
                    "success": True,
                    "info": infos.get(data["command"], {}),
                }
            )
        return ws

    async def start() -> web.AppRunner:
        app = web.Application()
        app.router.add_get("/", handler)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0, ssl_context=context)
        await site.start()
        state.port = site._server.sockets[0].getsockname()[1]
        return runner

    # On a loop of its own: a refused certificate is an error there, not in Home Assistant.
    loop = asyncio.new_event_loop()
    loop.set_exception_handler(lambda *_: None)
    thread = threading.Thread(target=loop.run_forever)
    thread.start()
    runner = await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(start(), loop))
    yield state
    await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(runner.cleanup(), loop))
    loop.call_soon_threadsafe(loop.stop)
    thread.join()
    loop.close()


async def test_password_only_goes_to_the_accepted_certificate(server: Server) -> None:
    assert await certificate_fingerprint("127.0.0.1", server.port) == server.fingerprint
    async with aiohttp.ClientSession() as session:
        # Not signed by an authority, then not the one accepted.
        for mode in (ssl_mode(True, None), ssl_mode(True, "00" * 32)):
            client = HyperHDRClient("127.0.0.1", server.port, session=session, password="secret", ssl=mode)
            with pytest.raises(HyperHDRCertificateError):
                await client.connect()
        assert server.received == []
        client = HyperHDRClient(
            "127.0.0.1", server.port, session=session, password="secret", ssl=ssl_mode(True, server.fingerprint)
        )
        await client.connect()
        assert client.admin
        assert server.received[0]["password"] == "secret"
        await client.close()


async def test_user_accepts_the_certificate(hass: HomeAssistant, server: Server) -> None:
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    address = {CONF_HOST: "127.0.0.1", CONF_PORT: server.port, CONF_USE_SSL: True, CONF_PASSWORD: "secret"}
    result = await hass.config_entries.flow.async_configure(result["flow_id"], address)
    assert result["step_id"] == "certificate"
    assert result["description_placeholders"]["fingerprint"].replace(":", "").lower() == server.fingerprint
    # Nothing is sent before it is accepted.
    assert server.received == []
    with patch(SETUP, return_value=True):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == {**address, CONF_SSL_FINGERPRINT: server.fingerprint}


@pytest.mark.parametrize("pinned", ["server", "00" * 32])
async def test_reconfigure_after_a_new_certificate(hass: HomeAssistant, server: Server, pinned: str) -> None:
    address = {CONF_HOST: "127.0.0.1", CONF_PORT: server.port, CONF_USE_SSL: True}
    same = pinned == "server"
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="533f43e3",
        version=2,
        data={**address, CONF_PASSWORD: "kept", CONF_SSL_FINGERPRINT: server.fingerprint if same else pinned},
    )
    entry.add_to_hass(hass)
    with patch(SETUP, return_value=True):
        result = await entry.start_reconfigure_flow(hass)
        result = await hass.config_entries.flow.async_configure(result["flow_id"], address)
        if not same:
            assert result["step_id"] == "certificate"
            result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
        await hass.async_block_till_done()
    assert result["reason"] == "reconfigure_successful"
    assert entry.data == {**address, CONF_PASSWORD: "kept", CONF_SSL_FINGERPRINT: server.fingerprint}


async def test_reauth_keeps_ssl(hass: HomeAssistant, server: Server) -> None:
    data = {
        CONF_HOST: "127.0.0.1",
        CONF_PORT: server.port,
        CONF_USE_SSL: True,
        CONF_SSL_FINGERPRINT: server.fingerprint,
    }
    entry = MockConfigEntry(domain=DOMAIN, unique_id="533f43e3", version=2, data={**data, CONF_PASSWORD: "old"})
    entry.add_to_hass(hass)
    with patch(SETUP, return_value=True):
        result = await entry.start_reauth_flow(hass)
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_PASSWORD: "new"})
        await hass.async_block_till_done()
    assert result["reason"] == "reauth_successful"
    assert entry.data == {**data, CONF_PASSWORD: "new"}


async def test_discovery_does_not_break_ssl(hass: HomeAssistant) -> None:
    """Discovery only tells the plain port."""
    data = {CONF_HOST: "10.0.0.20", CONF_PORT: 8092, CONF_USE_SSL: True}
    entry = MockConfigEntry(domain=DOMAIN, unique_id="533f43e3", version=2, data=data)
    entry.add_to_hass(hass)
    info = SsdpServiceInfo(
        ssdp_usn="uuid:533f43e3::urn:hyperhdr.eu:device:basic:1",
        ssdp_st="urn:hyperhdr.eu:device:basic:1",
        ssdp_location="http://10.0.0.20:8090/description.xml",
        upnp={},
    )
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_SSDP}, data=info
    )
    assert result["reason"] == "already_configured"
    assert entry.data == data


@live
async def test_live_ssl(hass: HomeAssistant, socket_enabled) -> None:
    """The whole setup over HyperHDR's own SSL port."""
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: LIVE_HOST, CONF_PORT: LIVE_SSL_PORT, CONF_USE_SSL: True}
    )
    assert result["step_id"] == "certificate"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    entry = result["result"]
    assert entry.state is config_entries.ConfigEntryState.LOADED
    assert entry.runtime_data.admin
    assert entry.runtime_data.primary.client.url.startswith("wss://")
    await hass.config_entries.async_unload(entry.entry_id)
