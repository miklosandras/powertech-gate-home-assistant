"""Check the real Core redaction helper and integration logs with fake MQTT."""

import json
import logging
from types import SimpleNamespace

from homeassistant.helpers import device_registry as dr

from custom_components.powertech_gate import api
from custom_components.powertech_gate.const import DOMAIN
from custom_components.powertech_gate.diagnostics import async_get_config_entry_diagnostics
from tests_core.test_core_lifecycle import ENDPOINT, SOURCE, THING, connect, receive, setup_test_gate

REDACTED = "**REDACTED**"
SYNTHETIC_PIN = "987654"
ENCODED_PIN = ",".join(
    f"{(-ord(char) - 2 * (index % 2)) % 256:02x}"
    for index, char in enumerate(SYNTHETIC_PIN)
)


async def export(hass, entry, client, mqtt):
    """Export a JSON-serializable snapshot without changing state or publishing."""
    state = client.state
    original_data = dict(entry.data)
    publishes = tuple(mqtt.publishes)
    result = await async_get_config_entry_diagnostics(hass, entry)
    assert client.state is state
    assert dict(entry.data) == original_data
    assert tuple(mqtt.publishes) == publishes
    assert result["status_polling"] == client.status_poller.snapshot()
    assert not mqtt.rejected
    json.dumps(result)
    return result


async def test_diagnostics_freshness_and_private_logs(hass, monkeypatch, caplog):
    """Fresh/stale/unavailable exports and malformed replies must be private."""
    caplog.set_level(logging.DEBUG, logger=api.__name__.rsplit(".", 1)[0])
    entry, client, (mqtt,) = await setup_test_gate(hass, monkeypatch, {
        "device_label": "PRIVATE_LABEL",
        "setup_method": "manual",
        "pin_verified": True,
    })
    await connect(hass, mqtt)
    await receive(hass, mqtt, client._topic_shadow_ok, json.dumps({
        "state": {"reported": {
            "DEV INFO": "P190,PS19001,PRIVATE_RAW_INFO",
            "WBT VER": "P3.6",
            "UART VER": 1,
            "Connected": True,
            "IP": "192.0.2.42",
            "WiFi MAC": "02:00:00:00:00:AB",
            "DEV STATUS": "PRIVATE_RAW_STATUS",
            "WBT PIN": ENCODED_PIN,
        }},
    }))
    assert client.decoded_pin == SYNTHETIC_PIN
    initial = (await export(hass, entry, client, mqtt))["device"]
    assert initial["feedback_state"] == "unavailable"
    assert initial["position"] is None

    # Use an exactly representable initial timestamp near the real clock.
    # Adding the expiry interval to an arbitrary float may round upward.
    stamp = float(int(api.time.monotonic()))
    with monkeypatch.context() as clock:
        clock.setattr(api, "time", SimpleNamespace(monotonic=lambda: stamp))
        await receive(hass, mqtt, client._topic_cmd_tx, "ACK STATUS:PED CLOSED,0")
        assert client.state.feedback_updated_at == stamp
        clock.setattr(api, "time", SimpleNamespace(monotonic=lambda: stamp + api.FEEDBACK_MAX_AGE))
        result = await export(hass, entry, client, mqtt)
        device = result["device"]
        assert device["feedback_state"] == "fresh"
        assert device["position"] == 0
        assert device["status_text"] == "PED CLOSED"
        assert device["opening_mode"] == "closed"
        assert device["model"] == "PS19001"
        assert device["firmware"] == "P3.6"
        assert device["uart_version"] == 1
        assert device["online"] is True
        assert result["config_entry"]["setup_method"] == "manual"
        assert device["pin_verified"] is True
        for key in ("name", "device_info", "thing_id", "ip_address", "wifi_mac", "raw_status"):
            assert device[key] == REDACTED
        for key in ("endpoint", "thing_id", "source_id", "cert_path", "key_path", "device_label"):
            assert result["config_entry"][key] == REDACTED
        clock.setattr(api, "time", SimpleNamespace(
            monotonic=lambda: stamp + api.FEEDBACK_MAX_AGE + 0.1))
        stale = (await export(hass, entry, client, mqtt))["device"]
        assert stale["feedback_state"] == "stale"
        assert stale["position"] is None
        assert stale["status_text"] is None
        assert stale["opening_mode"] == "unknown"
        assert client.state.position == 0

    await receive(hass, mqtt, client._topic_shadow_ok, "PRIVATE_INVALID_JSON")
    await receive(hass, mqtt, client._topic_shadow_err, json.dumps({
        "code": 403, "message": "PRIVATE_REJECTION",
    }))
    await receive(hass, mqtt, client._topic_position, "PRIVATE_INVALID_POSITION")
    await receive(hass, mqtt, client._topic_cmd_tx, "PRIVATE_ACK")
    await hass.async_add_executor_job(mqtt.on_disconnect, mqtt, None, None, 0)
    await hass.async_block_till_done()
    disconnected = await export(hass, entry, client, mqtt)
    assert disconnected["device"]["feedback_state"] == "unavailable"
    assert disconnected["device"]["position"] is None
    assert disconnected["device"]["mqtt_connected"] is False

    logs = "\n".join(record.getMessage() for record in caplog.records
                     if record.name.startswith(api.__name__.rsplit(".", 1)[0]))
    for warning in ("Invalid Powertech shadow JSON", "Powertech shadow request rejected; code=403",
                    "Invalid Powertech position payload"):
        assert warning in logs
    combined = logs + json.dumps(result) + json.dumps(disconnected)
    for value in ("PRIVATE_", THING, ENDPOINT, SOURCE, "synthetic-cert.pem",
                  "synthetic-key.pem", "192.0.2.42", "02:00:00:00:00:AB",
                  SYNTHETIC_PIN, ENCODED_PIN):
        assert value not in combined


async def test_diagnostics_unvalidated_metadata(hass, monkeypatch):
    """Unrecognized config fields and arbitrary metadata must not be exported."""
    entry, client, (mqtt,) = await setup_test_gate(hass, monkeypatch, {
        "device_type": "PRIVATE_CONFIG_MODEL",
        "opaque_extension": "PRIVATE_EXTENSION",
        "setup_method": "PRIVATE_METHOD",
        "pin_verified": "PRIVATE_FLAG",
    })
    await connect(hass, mqtt)
    await receive(hass, mqtt, client._topic_shadow_ok, json.dumps({
        "state": {"reported": {
            "DEV INFO": "P190,PRIVATE_MODEL",
            "WBT VER": "PRIVATE_FIRMWARE",
            "UART VER": "PRIVATE_UART",
            "Connected": "PRIVATE_ONLINE",
        }},
    }))
    result = await export(hass, entry, client, mqtt)
    assert "PRIVATE_" not in json.dumps(result)
    config = result["config_entry"]
    assert "opaque_extension" not in config
    for key in ("device_type", "setup_method", "pin_verified"):
        assert config[key] is None
    for key in ("model", "firmware", "uart_version", "online", "pin_verified"):
        assert result["device"][key] is None


async def test_mqtt_reason_codes_are_private(hass, monkeypatch, caplog):
    """Real Paho reason objects and opaque values must remain diagnostic-only."""
    from paho.mqtt.packettypes import PacketTypes
    from paho.mqtt.reasoncodes import ReasonCode

    caplog.set_level(logging.INFO, logger=api.__name__)
    entry, client, (mqtt,) = await setup_test_gate(hass, monkeypatch)

    class OpaqueReason:
        value = "PRIVATE_REASON_VALUE"
        is_failure = True

        def __str__(self):
            return "PRIVATE_REASON_TEXT"

        def __int__(self):
            return 128

    rejected = ReasonCode(PacketTypes.CONNACK, identifier=135)
    await hass.async_add_executor_job(mqtt.on_connect, mqtt, None, None, rejected)
    assert not client.is_connected
    assert not mqtt.subscriptions
    await hass.async_add_executor_job(mqtt.on_connect, mqtt, None, None, OpaqueReason())
    assert not client.is_connected
    assert not mqtt.subscriptions

    accepted = ReasonCode(PacketTypes.CONNACK, identifier=0)
    await hass.async_add_executor_job(mqtt.on_connect, mqtt, None, None, accepted)
    await hass.async_block_till_done()
    assert client.is_connected
    assert len(mqtt.subscriptions) == 5
    assert (await export(hass, entry, client, mqtt))["device"]["last_disconnect_reason"] is None

    for reason, expected in (
        (ReasonCode(PacketTypes.DISCONNECT, identifier=128), "128"),
        (OpaqueReason(), "unknown"),
    ):
        await hass.async_add_executor_job(mqtt.on_disconnect, mqtt, None, None, reason)
        await hass.async_block_till_done()
        result = await export(hass, entry, client, mqtt)
        assert result["device"]["last_disconnect_reason"] == expected
        assert not result["device"]["mqtt_connected"]
        assert "PRIVATE_" not in json.dumps(result)
        await hass.async_add_executor_job(mqtt.on_connect, mqtt, None, None, accepted)
        await hass.async_block_till_done()
        assert (await export(hass, entry, client, mqtt))["device"]["last_disconnect_reason"] is None

    client._last_disconnect_reason = "PRIVATE_STORED_REASON"
    result = await export(hass, entry, client, mqtt)
    assert result["device"]["last_disconnect_reason"] == "unknown"
    assert "PRIVATE_" not in json.dumps(result)
    logs = "\n".join(record.getMessage() for record in caplog.records
                     if record.name == api.__name__)
    assert "PRIVATE_" not in logs
    assert "Powertech MQTT connect result: code=135" in logs
    assert "Powertech MQTT connect result: code=0" in logs
    assert "code=128 disconnect_count=" in logs
    assert "code=unknown disconnect_count=" in logs
    assert not mqtt.publishes


async def test_invalid_shadow_envelopes_and_valid_recovery(hass, monkeypatch, caplog):
    """Bad envelopes must not update entities or interrupt valid MQTT replies."""
    caplog.set_level(logging.DEBUG, logger=api.__name__)
    entry, client, (mqtt,) = await setup_test_gate(hass, monkeypatch)
    await connect(hass, mqtt)
    await receive(hass, mqtt, client._topic_shadow_ok, json.dumps({"state": {"reported": {
        "DEV INFO": "P190,PS19001,V02", "DEV STATUS": "00,00,00,80",
        "UART VER": 2, "Connected": True, "WBT VER": "P3.6",
        "WBT PIN": ENCODED_PIN,
    }}}))
    # UART 2 deliberately stays outside the active status polling scope.
    await receive(hass, mqtt, client._topic_position, "55")
    assert client.state.position == 55
    assert client.decoded_pin == SYNTHETIC_PIN
    state = client.state
    capabilities = client._shadow_capabilities()
    published = tuple(mqtt.publishes)
    notifications = []
    remove = client.add_listener(lambda: notifications.append(True))
    try:
        for topic in (client._topic_shadow_ok, client._topic_shadow_update):
            for payload in (
                "PRIVATE_INVALID_JSON", "null", "[]", '"PRIVATE_ROOT"',
                '{"state":null}', '{"state":"PRIVATE_STATE"}',
                '{"state":{"reported":[]}}', '{"state":{"reported":"PRIVATE_REPORTED"}}',
                "{}", '{"state":{"desired":{"DEV STATUS":"00,00,00,00"}}}',
            ):
                await receive(hass, mqtt, topic, payload)
                assert client.state is state
                assert client.decoded_pin == SYNTHETIC_PIN
                assert client._shadow_capabilities() == capabilities
                assert notifications == []
                assert tuple(mqtt.publishes) == published
            result = await export(hass, entry, client, mqtt)
            assert result["device"]["position"] == 55
            assert "PRIVATE_" not in json.dumps(result)

        await receive(hass, mqtt, client._topic_shadow_update,
                      '{"state":{"reported":{"WBT VER":"P3.7"}}}')
        assert client.state.position == 55
        assert client.state.wbt_version == "P3.7"
        assert notifications == [True]
        assert tuple(mqtt.publishes) == published
        assert not mqtt.rejected
    finally:
        remove()

    logs = "\n".join(record.getMessage() for record in caplog.records
                     if record.name == api.__name__)
    assert "Invalid Powertech shadow JSON" in logs
    assert "Invalid Powertech shadow structure" in logs
    assert "PRIVATE_" not in logs

async def test_invalid_scalar_metadata_does_not_corrupt_registry(hass, monkeypatch, caplog):
    """Malformed optional metadata cannot enter the registry or disrupt feedback."""
    caplog.set_level(logging.DEBUG, logger=api.__name__.rsplit(".", 1)[0])
    entry, client, (mqtt,) = await setup_test_gate(hass, monkeypatch)
    await connect(hass, mqtt)
    registry = dr.async_get(hass)

    def current_device():
        lookup = getattr(registry, "async_get_device_by_identifier", None)
        if lookup is not None:
            return lookup((DOMAIN, THING), entry.entry_id)
        return registry.async_get_device(identifiers={(DOMAIN, THING)})

    async def shadow(reported):
        await receive(hass, mqtt, client._topic_shadow_ok,
                      json.dumps({"state": {"reported": reported}}))

    # UART 2 deliberately keeps the background status poll outside its scope.
    await shadow({"DEV INFO": "P190,PS19001,V02", "UART VER": 2,
                  "WBT VER": "P3.6", "Connected": True,
                  "IP": "192.0.2.42", "WiFi MAC": "02-00-00-00-00-ab"})
    await receive(hass, mqtt, client._topic_position, "55")
    device = current_device()
    assert device is not None
    device_id = device.id
    connections = set(device.connections)
    assert connections == {(dr.CONNECTION_NETWORK_MAC, "02:00:00:00:00:ab")}
    assert device.sw_version == "P3.6"
    assert client.state.wifi_mac == "02:00:00:00:00:AB"
    publishes = tuple(mqtt.publishes)

    for malformed in (
        {"IP": ["PRIVATE_IP"], "WiFi MAC": {"private": "PRIVATE_MAC"},
         "WBT VER": ["PRIVATE_FW"], "Connected": "PRIVATE_ONLINE"},
        {"IP": 123, "WiFi MAC": "00:00:00:00:00:00",
         "WBT VER": 3.6, "Connected": 1},
    ):
        await shadow(malformed)
        assert client.state.ip_address is None
        assert client.state.wifi_mac is None
        assert client.state.wbt_version is None
        assert client.state.online is None
        assert not client.state.feedback_metadata_invalid
        assert client.state.position == 55
        assert current_device().id == device_id
        assert set(current_device().connections) == connections
        result = (await export(hass, entry, client, mqtt))["device"]
        assert result["position"] == 55
        assert result["firmware"] is None
        assert result["online"] is None
        assert "PRIVATE_" not in json.dumps(result)

    await shadow({"IP": "192.0.2.43", "WiFi MAC": "0200.0000.00ab",
                  "WBT VER": "P3.7", "Connected": False})
    assert client.state.ip_address == "192.0.2.43"
    assert client.state.wifi_mac == "02:00:00:00:00:AB"
    assert client.state.wbt_version == "P3.7"
    assert client.state.online is False
    assert client.state.position == 55
    assert current_device().id == device_id
    assert set(current_device().connections) == connections
    assert current_device().sw_version == "P3.7"
    assert tuple(mqtt.publishes) == publishes
    assert not mqtt.rejected
    logs = "\n".join(record.getMessage() for record in caplog.records
                     if record.name.startswith(api.__name__.rsplit(".", 1)[0]))
    assert "Invalid Powertech shadow metadata" in logs
    assert "Could not refresh Powertech device registry metadata" not in logs
    assert "PRIVATE_" not in logs
