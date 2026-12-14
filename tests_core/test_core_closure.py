"""Real Core entity states for ambiguous and delayed PS19001 feedback."""

import asyncio
import json
import logging

from homeassistant.helpers import entity_registry as er

from custom_components.powertech_gate import api
from custom_components.powertech_gate.const import DOMAIN
from custom_components.powertech_gate.diagnostics import async_get_config_entry_diagnostics
from tests_core.test_core_lifecycle import (
    THING, connect, discover_uart, receive, setup_test_gate,
)


async def test_unconfirmed_position_never_confirms_physical_closure(hass, monkeypatch):
    """The safety sensor and mode covers wait for explicit CLOSED status."""
    _, client, transports = await setup_test_gate(hass, monkeypatch)
    transport, = transports
    await connect(hass, transport)
    await discover_uart(hass, transport)
    registry = er.async_get(hass)
    ids = (
        registry.async_get_entity_id("cover", DOMAIN, f"{THING}_gate"),
        registry.async_get_entity_id("cover", DOMAIN, f"{THING}_pedestrian_gate"),
        registry.async_get_entity_id("binary_sensor", DOMAIN, f"{THING}_physical_gate_closed"),
        registry.async_get_entity_id("sensor", DOMAIN, f"{THING}_position"),
    )
    assert all(ids)

    def assert_states(expected):
        assert [hass.states.get(entity_id).state for entity_id in ids] == expected

    status_topic = f"{THING}/wbt01Tx"
    position_topic = f"{THING}/position"
    await receive(hass, transport, status_topic, "ACK STATUS:PED CLOSING,0")
    assert_states(["unknown", "unknown", "on", "0"])
    for _ in range(2):
        await receive(hass, transport, position_topic, "0")
        assert_states(["unknown", "unknown", "unknown", "0"])
    assert await hass.async_add_executor_job(client.request_fresh_system_status)
    await receive(hass, transport, status_topic, "ACK STATUS:PED STOPPED,0")
    assert_states(["unknown", "unknown", "on", "0"])
    await receive(hass, transport, status_topic, "ACK STATUS:PED CLOSED,0")
    assert_states(["closed", "closed", "off", "0"])
    await receive(hass, transport, position_topic, "0")
    assert_states(["closed", "closed", "off", "0"])
    await receive(hass, transport, position_topic, "40")
    assert_states(["unknown", "unknown", "on", "40"])
    await receive(hass, transport, position_topic, "0")
    assert_states(["unknown", "unknown", "unknown", "0"])
    assert await hass.async_add_executor_job(client.request_fresh_system_status)
    await receive(hass, transport, status_topic, "ACK STATUS:PED CLOSED,0")
    assert_states(["closed", "closed", "off", "0"])
    assert not transport.rejected

async def test_delayed_status_does_not_replace_newer_position(hass, monkeypatch):
    """An uncorrelated status must not confirm closure or restore old direction."""
    _, client, (transport,) = await setup_test_gate(hass, monkeypatch)
    await connect(hass, transport)
    await discover_uart(hass, transport)
    registry = er.async_get(hass)
    ids = (
        registry.async_get_entity_id("cover", DOMAIN, f"{THING}_gate"),
        registry.async_get_entity_id("cover", DOMAIN, f"{THING}_pedestrian_gate"),
        registry.async_get_entity_id("binary_sensor", DOMAIN, f"{THING}_physical_gate_closed"),
        registry.async_get_entity_id("sensor", DOMAIN, f"{THING}_position"),
    )
    assert all(ids)

    def assert_states(expected):
        assert [hass.states.get(entity_id).state for entity_id in ids] == expected

    status_topic = f"{THING}/wbt01Tx"
    position_topic = f"{THING}/position"
    assert await hass.async_add_executor_job(client.request_fresh_system_status)
    await receive(hass, transport, status_topic, "ACK STATUS:PED CLOSING,20")
    await receive(hass, transport, position_topic, "40")
    assert_states(["unknown", "unknown", "on", "40"])
    for word in ("CLOSING", "STOPPED", "CLOSED"):
        await receive(hass, transport, status_topic, f"ACK STATUS:PED {word},0")
        assert_states(["unknown", "unknown", "on", "40"])
    assert await hass.async_add_executor_job(client.request_fresh_system_status)
    await receive(hass, transport, status_topic, "ACK STATUS:PED OPENING,55")
    assert_states(["unknown", "unknown", "on", "55"])
    await receive(hass, transport, position_topic, "0")
    await receive(hass, transport, status_topic, "ACK STATUS:PED CLOSED,0")
    assert_states(["unknown", "unknown", "unknown", "0"])
    assert await hass.async_add_executor_job(client.request_fresh_system_status)
    await receive(hass, transport, status_topic, "ACK STATUS:PED CLOSED,0")
    assert_states(["closed", "closed", "off", "0"])
    assert not transport.rejected

async def test_invalid_reported_metadata_withdraws_closure_until_new_read(hass, monkeypatch, caplog):
    """Invalid model/UART reports must not enable legacy closure or fresh polling."""
    async def pause_background_poll(self, executor):
        # Explicitly control the read boundary in this ordering test.
        await asyncio.Future()

    monkeypatch.setattr(api.StatusPoller, "_poll", pause_background_poll)
    caplog.set_level(logging.DEBUG, logger=api.__name__)
    entry, client, (transport,) = await setup_test_gate(hass, monkeypatch)
    await connect(hass, transport)
    registry = er.async_get(hass)
    def physical_id():
        return registry.async_get_entity_id(
            "binary_sensor", DOMAIN, f"{THING}_physical_gate_closed"
        )

    async def shadow(reported):
        await receive(hass, transport, client._topic_shadow_ok,
                      json.dumps({"state": {"reported": reported}}))

    # Incorrect UART values must not trigger discovery on an initial setup.
    for value in (True, 1.0):
        await shadow({"DEV INFO": "P190,PS19001,V02", "UART VER": value})
        assert not client.uses_access_mode_feedback
        assert physical_id() is None
        assert not await hass.async_add_executor_job(client.request_fresh_system_status)

    await shadow({"UART VER": 1})
    ids = (
        registry.async_get_entity_id("cover", DOMAIN, f"{THING}_gate"),
        registry.async_get_entity_id("cover", DOMAIN, f"{THING}_pedestrian_gate"),
        physical_id(),
        registry.async_get_entity_id("sensor", DOMAIN, f"{THING}_position"),
    )
    assert all(ids)

    def assert_states(expected):
        assert [hass.states.get(entity_id).state for entity_id in ids] == expected

    assert await hass.async_add_executor_job(client.request_fresh_system_status)
    await receive(hass, transport, client._topic_cmd_tx, "ACK STATUS:PED CLOSED,0")
    assert_states(["closed", "closed", "off", "0"])
    published = tuple(transport.publishes)

    await shadow({"DEV INFO": ["PRIVATE_MODEL"], "UART VER": True,
                  "DEV STATUS": "00,00,00,00"})
    assert_states(["unavailable"] * 4)
    assert client.state.device_info is None
    assert client.state.uart_version is None
    assert client.physical_gate_closed is None
    diagnostic = (await async_get_config_entry_diagnostics(hass, entry))["device"]
    assert diagnostic["feedback_metadata_invalid"] is True
    assert diagnostic["feedback_state"] == "unavailable"
    assert diagnostic["model"] is None
    assert diagnostic["uart_version"] is None
    assert diagnostic["position"] is None
    assert "PRIVATE_" not in json.dumps(diagnostic)

    await receive(hass, transport, client._topic_cmd_tx, "ACK FULL CLOSE")
    await receive(hass, transport, client._topic_position, "0")
    await shadow({"DEV STATUS": "00,00,00,00"})
    assert_states(["unavailable"] * 4)
    await shadow({"DEV INFO": "P190,PS19001,V02"})
    assert_states(["unavailable"] * 4)
    assert not await hass.async_add_executor_job(client.request_fresh_system_status)
    assert tuple(transport.publishes) == published

    await shadow({"UART VER": 1})
    assert_states(["unavailable"] * 4)
    await receive(hass, transport, client._topic_cmd_tx, "ACK STATUS:PED CLOSED,0")
    assert_states(["unavailable"] * 4)
    assert await hass.async_add_executor_job(client.request_fresh_system_status)
    await receive(hass, transport, client._topic_cmd_tx, "ACK STATUS:PED CLOSED,0")
    assert_states(["closed", "closed", "off", "0"])
    assert physical_id() == ids[2]
    assert not transport.rejected
    assert all("PRIVATE_" not in record.getMessage() for record in caplog.records
               if record.name == api.__name__)
