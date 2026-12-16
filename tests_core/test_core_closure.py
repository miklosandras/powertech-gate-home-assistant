"""Real Core entity states for ambiguous and delayed PS19001 feedback."""

import asyncio
import json
import logging
from types import SimpleNamespace

import pytest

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


@pytest.mark.parametrize("outcome", ["success", "failed_publish", "new_position", "duplicate"])
async def test_immediate_status_waits_for_publish_result(hass, monkeypatch, outcome):
    """A reply during publish is provisional and cannot replace a newer event."""
    _, client, (transport,) = await setup_test_gate(hass, monkeypatch)
    await connect(hass, transport)
    await discover_uart(hass, transport)
    registry = er.async_get(hass)
    gate_state = registry.async_get_entity_id("binary_sensor", DOMAIN, f"{THING}_physical_gate_closed")
    assert gate_state
    await receive(hass, transport, f"{THING}/position", "0")
    assert hass.states.get(gate_state).state == "unknown"
    original_publish = transport.publish

    def immediate_reply(topic, payload, qos):
        published = original_publish(topic, payload, qos)
        transport.on_message(transport, None, SimpleNamespace(
            topic=f"{THING}/wbt01Tx", payload=b"ACK STATUS:PED CLOSED,0",
            retain=False, dup=outcome == "duplicate",
        ))
        assert client.physical_gate_closed is None
        if outcome == "new_position":
            transport.on_message(transport, None, SimpleNamespace(
                topic=f"{THING}/position", payload=b"40", retain=False, dup=False,
            ))
        if outcome == "failed_publish":
            return SimpleNamespace(rc=1)
        return published

    with monkeypatch.context() as mp:
        mp.setattr(transport, "publish", immediate_reply)
        assert await hass.async_add_executor_job(client.request_fresh_system_status) == (
            outcome != "failed_publish"
        )
    await hass.async_block_till_done()
    assert hass.states.get(gate_state).state == {
        "success": "off", "failed_publish": "unknown", "new_position": "on", "duplicate": "unknown",
    }[outcome]
    if outcome == "new_position":
        assert client.state.position == 40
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

async def test_invalid_legacy_shadow_status_withdraws_closure(hass, monkeypatch, caplog):
    """Malformed shadow status cannot establish closure or validate the protocol."""
    caplog.set_level(logging.DEBUG, logger=api.__name__)
    entry, client, (transport,) = await setup_test_gate(
        hass, monkeypatch, {"device_type": "PS20088D"},
    )
    await connect(hass, transport)
    registry = er.async_get(hass)
    ids = (
        registry.async_get_entity_id("cover", DOMAIN, f"{THING}_gate"),
        registry.async_get_entity_id("cover", DOMAIN, f"{THING}_pedestrian_gate"),
    )
    assert all(ids)

    async def shadow(reported):
        await receive(hass, transport, client._topic_shadow_ok,
                      json.dumps({"state": {"reported": reported}}))

    def assert_states(expected):
        assert [hass.states.get(entity_id).state for entity_id in ids] == expected

    await shadow({"DEV INFO": "P200,PS20088D,V02", "DEV STATUS": "00,00,00,00"})
    assert_states(["closed", "closed"])
    await shadow({"Connected": True})
    assert await hass.async_add_executor_job(client.wait_for_shadow_capabilities, 0.01) == (
        True, client._shadow_capabilities()
    )
    await receive(hass, transport, client._topic_cmd_tx, "ACK PED CLOSE")
    for value in ("00,00,100,00", "00,00,00,00,PRIVATE_INVALID_STATUS", None):
        await shadow({"DEV STATUS": value})
        assert_states(["unknown", "unknown"])
        assert client.state.position is None
        assert client.state.raw_status is None
        assert not client._shadow_capabilities()["dev_status"]
        await shadow({"Connected": True})
        assert_states(["unknown", "unknown"])
        diagnostic = (await async_get_config_entry_diagnostics(hass, entry))["device"]
        assert "PRIVATE_" not in json.dumps(diagnostic)
        assert diagnostic["position"] is None
        # Exercise the actual passive validation timeout without a real delay.
        clock = SimpleNamespace(now=100.)
        clock.monotonic = lambda: clock.now
        clock.sleep = lambda delay: setattr(clock, "now", clock.now + delay)
        with monkeypatch.context() as context:
            context.setattr(api, "time", clock)
            valid, capabilities = await hass.async_add_executor_job(
                client.wait_for_shadow_capabilities, 0.01,
            )
        assert not valid and not capabilities["dev_status"]
        await shadow({"DEV STATUS": "00,00,00,80"})
        assert_states(["open", "open"])
    assert not transport.rejected
    assert all(topic.endswith("/shadow/get") for topic, _ in transport.publishes)
    assert all("PRIVATE_" not in record.getMessage() for record in caplog.records
               if record.name == api.__name__)


async def test_invalid_shadow_status_does_not_refresh_independent_closure(hass, monkeypatch):
    """PS19001 closure needs independent, fresh physical observations."""
    async def pause_background_poll(self, executor):
        await asyncio.Future()

    monkeypatch.setattr(api.StatusPoller, "_poll", pause_background_poll)
    _, client, (transport,) = await setup_test_gate(hass, monkeypatch)
    await connect(hass, transport)
    await discover_uart(hass, transport)
    registry = er.async_get(hass)
    entity_id = registry.async_get_entity_id(
        "binary_sensor", DOMAIN, f"{THING}_physical_gate_closed",
    )
    assert entity_id

    async def shadow(value):
        await receive(hass, transport, client._topic_shadow_ok,
                      json.dumps({"state": {"reported": {"DEV STATUS": value}}}))

    published = tuple(transport.publishes)
    await shadow("00,00,100,00")
    assert hass.states.get(entity_id).state == "unavailable"
    assert client.state.position is None
    assert client.state.raw_status is None
    assert await hass.async_add_executor_job(client.request_fresh_system_status)
    await receive(hass, transport, client._topic_cmd_tx, "ACK STATUS:PED CLOSED,0")
    assert hass.states.get(entity_id).state == "off"
    stamp = client.state.feedback_updated_at
    await shadow("PRIVATE_INVALID_STATUS")
    assert hass.states.get(entity_id).state == "off"
    assert client.state.feedback_updated_at == stamp
    assert client.state.raw_status is None
    assert client.physical_gate_closed is True
    with monkeypatch.context() as context:
        context.setattr(api, "time", SimpleNamespace(
            monotonic=lambda: stamp + api.FEEDBACK_MAX_AGE + 1,
        ))
        await shadow("00,00,00,00")
        assert hass.states.get(entity_id).state == "unavailable"
        assert client.physical_gate_closed is None
    assert tuple(transport.publishes[:-1]) == published
    assert not transport.rejected

async def test_legacy_ack_attributes_and_uncertainty(hass, monkeypatch, caplog):
    """Only canonical fresh ACKs may drive the legacy pedestrian fallback."""
    caplog.set_level(logging.DEBUG, logger=api.__name__)
    _, client, (transport,) = await setup_test_gate(
        hass, monkeypatch, {"device_type": "PS20088D"},
    )
    await connect(hass, transport)
    registry = er.async_get(hass)
    full, pedestrian = (
        registry.async_get_entity_id("cover", DOMAIN, f"{THING}_gate"),
        registry.async_get_entity_id("cover", DOMAIN, f"{THING}_pedestrian_gate"),
    )
    assert full and pedestrian

    async def shadow(reported, *, retained=False, duplicate=False):
        message = SimpleNamespace(
            topic=client._topic_shadow_ok,
            payload=json.dumps({"state": {"reported": reported}}).encode(),
            retain=retained, dup=duplicate,
        )
        await hass.async_add_executor_job(transport.on_message, transport, None, message)
        await hass.async_block_till_done()

    async def ack(payload, *, retained=False, duplicate=False):
        message = SimpleNamespace(
            topic=client._topic_cmd_tx, payload=payload.encode(),
            retain=retained, dup=duplicate,
        )
        await hass.async_add_executor_job(transport.on_message, transport, None, message)
        await hass.async_block_till_done()

    def assert_states(full_state, pedestrian_state, last_ack):
        assert hass.states.get(full).state == full_state
        assert hass.states.get(pedestrian).state == pedestrian_state
        for entity_id in (full, pedestrian):
            attrs = dict(hass.states.get(entity_id).attributes)
            assert attrs["last_ack"] == last_ack
            assert "PRIVATE_" not in json.dumps(attrs)

    published = tuple(transport.publishes)
    await shadow({"DEV INFO": "P200,PS20088D,V02", "DEV STATUS": "00,00,00,00"})
    await ack("ACK PED OPEN;src=PRIVATE_ACK_SOURCE")
    assert_states("closed", "open", "ACK PED OPEN")
    await ack("ACK PED CLOSE_INVALID;src=PRIVATE_ACK_SOURCE")
    assert_states("closed", "unknown", None)
    await shadow({"Connected": True})
    assert_states("closed", "unknown", None)
    await ack("ACK STOP;src=PRIVATE_ACK_SOURCE")
    assert_states("closed", "unknown", "ACK STOP")
    await shadow({"DEV STATUS": "00,00,00,80"})
    assert_states("open", "open", "ACK STOP")

    for retained, duplicate in ((True, False), (False, True)):
        await ack("ACK FULL CLOSE;src=PRIVATE_ACK_SOURCE", retained=retained, duplicate=duplicate)
        assert_states("open", "unknown", None)
        await shadow({"DEV STATUS": "00,00,00,80"}, retained=retained, duplicate=duplicate)
        assert_states("open", "unknown", None)
        await ack("ACK PED CLOSE;src=PRIVATE_ACK_SOURCE")
        assert_states("open", "closed", "ACK PED CLOSE")

    assert tuple(transport.publishes) == published
    assert not transport.rejected
    assert all("PRIVATE_" not in record.getMessage() for record in caplog.records
               if record.name == api.__name__)


async def test_ack_privacy_keeps_independent_closure_boundary(hass, monkeypatch, caplog):
    """A canonical status ACK does not expose metadata or alter freshness rules."""
    async def pause_background_poll(self, executor):
        await asyncio.Future()

    monkeypatch.setattr(api.StatusPoller, "_poll", pause_background_poll)
    caplog.set_level(logging.DEBUG, logger=api.__name__)
    _, client, (transport,) = await setup_test_gate(hass, monkeypatch)
    await connect(hass, transport)
    await discover_uart(hass, transport)
    registry = er.async_get(hass)
    full, pedestrian, physical = (
        registry.async_get_entity_id("cover", DOMAIN, f"{THING}_gate"),
        registry.async_get_entity_id("cover", DOMAIN, f"{THING}_pedestrian_gate"),
        registry.async_get_entity_id("binary_sensor", DOMAIN, f"{THING}_physical_gate_closed"),
    )
    assert full and pedestrian and physical
    assert await hass.async_add_executor_job(client.request_fresh_system_status)
    await receive(hass, transport, client._topic_cmd_tx,
                  "ACK STATUS:PED CLOSED,0;src=PRIVATE_ACK_SOURCE")
    assert hass.states.get(physical).state == "off"
    stamp = client.state.feedback_updated_at
    published = tuple(transport.publishes)
    for entity_id in (full, pedestrian):
        attrs = dict(hass.states.get(entity_id).attributes)
        assert attrs["last_ack"] == "ACK STATUS:PED CLOSED,0"
        assert "PRIVATE_" not in json.dumps(attrs)

    for value in ("ACK FULL CLOSE;src=PRIVATE_ACK_SOURCE", "PRIVATE_UNKNOWN_ACK",
                  "ACK STATUS:PED CLOSED,101"):
        await receive(hass, transport, client._topic_cmd_tx, value)
        assert hass.states.get(physical).state == "off"
        assert client.state.feedback_updated_at == stamp
        for entity_id in (full, pedestrian):
            attrs = dict(hass.states.get(entity_id).attributes)
            assert "PRIVATE_" not in json.dumps(attrs)
    assert client.state.last_ack is None
    # A duplicate adverse status must still revoke existing physical closure.
    message = SimpleNamespace(
        topic=client._topic_cmd_tx, payload=b"ACK STATUS:PED OPENING,10;src=PRIVATE_ACK_SOURCE",
        retain=False, dup=True,
    )
    await hass.async_add_executor_job(transport.on_message, transport, None, message)
    await hass.async_block_till_done()
    assert hass.states.get(physical).state == "unavailable"
    assert client.physical_gate_closed is None
    assert client.state.last_ack is None
    assert tuple(transport.publishes) == published
    assert not transport.rejected
    assert all("PRIVATE_" not in record.getMessage() for record in caplog.records
               if record.name == api.__name__)


async def test_legacy_reconnect_requires_new_feedback(hass, monkeypatch):
    """Actual entities lose cached endpoints on disconnect and reconnect."""
    _, client, (transport,) = await setup_test_gate(
        hass, monkeypatch, {"device_type": "PS20088D"},
    )
    await connect(hass, transport)
    registry = er.async_get(hass)
    ids = (
        registry.async_get_entity_id("cover", DOMAIN, f"{THING}_gate"),
        registry.async_get_entity_id("cover", DOMAIN, f"{THING}_pedestrian_gate"),
        registry.async_get_entity_id("sensor", DOMAIN, f"{THING}_position"),
    )
    assert all(ids)

    def assert_states(expected):
        assert [hass.states.get(entity_id).state for entity_id in ids] == expected

    async def report(topic, payload, *, retained=False, duplicate=False):
        message = SimpleNamespace(
            topic=topic, payload=payload.encode(), retain=retained, dup=duplicate,
        )
        await hass.async_add_executor_job(transport.on_message, transport, None, message)
        await hass.async_block_till_done()

    closed = json.dumps({"state": {"reported": {
        "DEV INFO": "P200,PS20088D,V02", "UART VER": 2,
        "DEV STATUS": "00,00,00,00",
    }}})
    await report(client._topic_shadow_ok, closed)
    await report(client._topic_position, "0")
    await report(client._topic_cmd_tx, "ACK PED CLOSE")
    assert_states(["closed", "closed", "0"])
    validation = await hass.async_add_executor_job(client.shadow_validation_result)
    assert validation[0]
    await hass.async_add_executor_job(transport.on_disconnect, transport, None, None, 0)
    await hass.async_block_till_done()
    assert_states(["unavailable", "unavailable", "unavailable"])
    assert await hass.async_add_executor_job(client.shadow_validation_result) == validation

    await connect(hass, transport)
    assert_states(["unknown", "unknown", "unknown"])
    for retained, duplicate in ((True, False), (False, True)):
        await report(client._topic_shadow_ok, closed, retained=retained, duplicate=duplicate)
        await report(client._topic_position, "0", retained=retained, duplicate=duplicate)
        await report(client._topic_cmd_tx, "ACK PED CLOSE", retained=retained, duplicate=duplicate)
        assert_states(["unknown", "unknown", "unknown"])
    await report(client._topic_shadow_ok, json.dumps({"state": {"reported": {"Connected": True}}}))
    assert_states(["unknown", "unknown", "unknown"])
    await report(client._topic_shadow_ok, closed)
    await report(client._topic_position, "0")
    assert_states(["closed", "closed", "0"])
    assert not transport.rejected
    assert all(topic.endswith("/shadow/get") for topic, _ in transport.publishes)


@pytest.mark.parametrize("model", ["PS20088D", "PS19001"])
async def test_invalid_position_never_establishes_legacy_endpoint(hass, monkeypatch, caplog, model):
    """Malformed decimal travel cannot become an endpoint or replace valid feedback."""
    caplog.set_level(logging.DEBUG, logger=api.__name__)
    _, client, (transport,) = await setup_test_gate(hass, monkeypatch, {"device_type": model})
    await connect(hass, transport)
    await receive(hass, transport, client._topic_shadow_ok,
                  json.dumps({"state": {"reported": {"UART VER": 2}}}))
    registry = er.async_get(hass)
    ids = (
        registry.async_get_entity_id("cover", DOMAIN, f"{THING}_gate"),
        registry.async_get_entity_id("cover", DOMAIN, f"{THING}_pedestrian_gate"),
        registry.async_get_entity_id("sensor", DOMAIN, f"{THING}_position"),
    )
    assert all(ids)

    def assert_states(expected):
        assert [hass.states.get(entity_id).state for entity_id in ids] == expected

    invalid = ("-1", "101", "+0", "-0", "0_0", "０", "0%%", "%0", "0000",
               "0 %", "1%0", "PRIVATE_POSITION_PAYLOAD")
    for payload in invalid:
        await receive(hass, transport, client._topic_position, payload)
        assert_states(["unknown", "unknown", "unknown"])
        assert client.state.position is None
        assert not client.state.position_received
    await receive(hass, transport, client._topic_position, "40%")
    assert_states(["open", "open", "40"])
    before = client.state
    for payload in invalid:
        await receive(hass, transport, client._topic_position, payload)
        assert_states(["open", "open", "40"])
        assert client.state == before
    await receive(hass, transport, client._topic_position, " 0% ")
    assert_states(["closed", "closed", "0"])
    await receive(hass, transport, client._topic_position, "100")
    assert_states(["open", "open", "100"])
    assert "PRIVATE_" not in "\n".join(record.getMessage() for record in caplog.records
                                    if record.name == api.__name__)
    assert not transport.rejected
    assert all(topic.endswith("/shadow/get") for topic, _ in transport.publishes)


async def test_invalid_position_cannot_advance_physical_observation_boundary(hass, monkeypatch):
    """Strict feedback keeps the last valid read boundary and never trusts malformed zero."""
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

    await receive(hass, transport, client._topic_position, "40")
    assert_states(["unknown", "unknown", "on", "40"])
    before = client.state
    generation = client._live_position_generation
    for payload in ("-1", "101", "+0", "-0", "0_0", "００", "0000", "0%%", "0 %"):
        await receive(hass, transport, client._topic_position, payload)
        assert_states(["unknown", "unknown", "on", "40"])
        assert client.state == before
        assert client._live_position_generation == generation
    await receive(hass, transport, client._topic_position, "0%")
    assert_states(["unknown", "unknown", "unknown", "0"])
    assert await hass.async_add_executor_job(client.request_fresh_system_status)
    await receive(hass, transport, client._topic_cmd_tx, "ACK STATUS:PED CLOSED,0")
    assert_states(["closed", "closed", "off", "0"])
    assert not transport.rejected
