"""Real Core entity states for ambiguous and delayed PS19001 feedback."""

from homeassistant.helpers import entity_registry as er

from custom_components.powertech_gate.const import DOMAIN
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
