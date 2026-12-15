"""Exercise real HA entity and config-entry lifecycle with fake MQTT only."""

import json
from types import MappingProxyType, SimpleNamespace

from homeassistant.config_entries import ConfigEntry, ConfigEntryState, SOURCE_USER
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from custom_components.powertech_gate import api
from custom_components.powertech_gate.const import DOMAIN

THING = "synthetic-gate"
ENDPOINT = "gate-test.invalid"
SOURCE = "test-source"


class OfflineMQTT:
    """In-memory Paho substitute; never opens a socket or sends a command."""

    thing_id = THING

    def __init__(self, *args, **kwargs):
        self.subscriptions = []
        self.publishes = []
        self.rejected = []
        self.started = False
        self.stopped = False
        self.disconnected = False

    def reconnect_delay_set(self, **kwargs):
        pass

    def tls_set(self, **kwargs):
        # Do not load certificates or create a TLS connection.
        assert kwargs["certfile"] == "synthetic-cert.pem"
        assert kwargs["keyfile"] == "synthetic-key.pem"

    def connect(self, host, port, keepalive):
        assert host == ENDPOINT
        return 0

    def loop_start(self):
        self.started = True

    def loop_stop(self):
        self.stopped = True

    def disconnect(self):
        self.disconnected = True
        self.on_disconnect(self, None, None, 0)

    def subscribe(self, topic, qos):
        self.subscriptions.append(topic)
        return 0, len(self.subscriptions)

    def publish(self, topic, payload, qos):
        # Only these read-only requests are allowed, even in the fake.
        if (topic, payload) not in {
            (f"$aws/things/{self.thing_id}/shadow/get", "{}"),
            (f"{self.thing_id}/wbt01Rx", f"c=READ STATUS;src={SOURCE}"),
        }:
            self.rejected.append((topic, payload))
            raise AssertionError("Unexpected publish in offline lifecycle test")
        self.publishes.append((topic, payload))
        return SimpleNamespace(rc=0)


async def receive(hass, mqtt, topic, payload):
    """Deliver a synthetic MQTT reply from the executor, as Paho would."""
    message = SimpleNamespace(topic=topic, payload=payload.encode(), retain=False)
    await hass.async_add_executor_job(mqtt.on_message, mqtt, None, message)
    await hass.async_block_till_done()


async def connect(hass, mqtt):
    """Simulate a successful CONNACK and subscription acknowledgements."""
    await hass.async_add_executor_job(
        mqtt.on_connect, mqtt, None, None, SimpleNamespace(is_failure=False)
    )
    for mid in range(1, len(mqtt.subscriptions) + 1):
        await hass.async_add_executor_job(mqtt.on_subscribe, mqtt, None, mid, [0])
    await hass.async_block_till_done()


async def discover_uart(hass, mqtt):
    await receive(
        hass, mqtt, f"$aws/things/{THING}/shadow/get/accepted",
        json.dumps({"state": {"reported": {"UART VER": 1}}}),
    )


async def setup_test_gate(
    hass: HomeAssistant, monkeypatch, extra_data=None, *, omit_fields=(), options=None,
    transport_class=OfflineMQTT, thing_id=THING,
):
    """Load an actual config entry using only the guarded fake transport."""
    transports = []

    def create_transport(*args, **kwargs):
        transport = transport_class(*args, **kwargs)
        transports.append(transport)
        return transport

    monkeypatch.setattr(api.mqtt, "Client", create_transport)
    data = {
        "endpoint": ENDPOINT,
        "thing_id": thing_id,
        "source_id": SOURCE,
        "cert_path": "synthetic-cert.pem",
        "key_path": "synthetic-key.pem",
        "device_type": "PS19001",
        "pedestrian_supported": True,
        **(extra_data or {}),
    }
    for key in omit_fields:
        del data[key]
    entry = ConfigEntry(
        domain=DOMAIN,
        title="Synthetic gate",
        data=data,
        unique_id=thing_id,
        version=1,
        minor_version=1,
        source=SOURCE_USER,
        options=options or {},
        subentries_data=(),
        discovery_keys=MappingProxyType({}),
    )
    await hass.config_entries.async_add(entry)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    first, = transports
    assert first.started
    return entry, hass.data[DOMAIN][entry.entry_id], transports


async def test_config_entry_entity_lifecycle(hass: HomeAssistant, monkeypatch):
    """Check late discovery, fresh state, disconnect, reload and unload."""
    entry, original, transports = await setup_test_gate(hass, monkeypatch)
    first, = transports
    registry = er.async_get(hass)

    def entity_id(platform, suffix):
        return registry.async_get_entity_id(platform, DOMAIN, f"{THING}_{suffix}")

    def assert_states(expected):
        assert [hass.states.get(eid).state for eid in entity_ids] == expected

    assert entity_id("binary_sensor", "physical_gate_closed") is None

    await connect(hass, first)
    await discover_uart(hass, first)
    await discover_uart(hass, first)
    entity_ids = (
        entity_id("cover", "gate"),
        entity_id("cover", "pedestrian_gate"),
        entity_id("binary_sensor", "physical_gate_closed"),
        entity_id("sensor", "position"),
    )
    assert all(entity_ids)
    assert len(set(entity_ids)) == 4
    assert_states(["unavailable"] * 4)

    await receive(hass, first, f"{THING}/wbt01Tx", "ACK STATUS:SINGLE STOPPED,25")
    assert_states(["closed", "open", "on", "25"])
    await receive(hass, first, f"{THING}/wbt01Tx", "ACK STATUS:PED CLOSED,0")
    assert_states(["closed", "closed", "off", "0"])

    await hass.async_add_executor_job(first.on_disconnect, first, None, None, 0)
    await hass.async_block_till_done()
    assert_states(["unavailable"] * 4)

    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    second_client = hass.data[DOMAIN][entry.entry_id]
    assert second_client is not original
    assert first.stopped and first.disconnected
    assert not original._listeners
    assert len(transports) == 2
    second = transports[1]
    assert second.started

    await connect(hass, second)
    await discover_uart(hass, second)
    assert entity_ids == (
        entity_id("cover", "gate"),
        entity_id("cover", "pedestrian_gate"),
        entity_id("binary_sensor", "physical_gate_closed"),
        entity_id("sensor", "position"),
    )
    assert_states(["unavailable"] * 4)
    await receive(hass, second, f"{THING}/wbt01Tx", "ACK STATUS:SINGLE STOPPED,25")
    assert_states(["closed", "open", "on", "25"])

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.NOT_LOADED
    assert entry.entry_id not in hass.data[DOMAIN]
    assert second.stopped and second.disconnected
    assert not second_client._listeners
    # A late callback on either old transport must not recreate any entity.
    await discover_uart(hass, first)
    await discover_uart(hass, second)
    for eid in entity_ids:
        state = hass.states.get(eid)
        assert state is None or state.state == "unavailable"
    assert all(not transport.rejected for transport in transports)
