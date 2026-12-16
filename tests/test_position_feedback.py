"""Replay sanitised PS19001 observations through real message and cover code."""

from dataclasses import replace
import importlib.util
import json
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import patch

from test_shadow_diagnostics_096 import api, FakeLoop

ROOT = Path(__file__).resolve().parents[1]


def make_client():
    return api.PW200Client(
        endpoint="test.invalid", thing_id="test-thing", source_id="test-source",
        cert_path="unused", key_path="unused", ca_path=None, event_loop=FakeLoop(),
    )


def receive(client, topic, payload):
    client._on_message(None, None, types.SimpleNamespace(
        topic=topic, payload=payload.encode(), retain=False, dup=False,
    ))


def load_entities(filename, entity_base=object):
    """Stub HA's entity scaffolding only; exercise the actual entity properties."""
    modules = {}
    for name in ("homeassistant", "homeassistant.components", "homeassistant.components.cover",
                 "homeassistant.components.binary_sensor",
                 "homeassistant.components.sensor", "homeassistant.config_entries",
                 "homeassistant.const", "homeassistant.core", "homeassistant.helpers",
                 "homeassistant.helpers.device_registry", "homeassistant.helpers.entity_platform",
                 "powertech_gate.const", "powertech_gate.device"):
        modules[name] = types.ModuleType(name)
    cover = modules["homeassistant.components.cover"]
    cover.CoverEntity = entity_base
    cover.CoverDeviceClass = types.SimpleNamespace(GATE="gate")
    cover.CoverEntityFeature = types.SimpleNamespace(OPEN=1, CLOSE=2, STOP=4)
    modules["homeassistant.components.sensor"].SensorEntity = entity_base
    modules["homeassistant.components.binary_sensor"].BinarySensorEntity = entity_base
    modules["homeassistant.components.binary_sensor"].BinarySensorDeviceClass = types.SimpleNamespace(OPENING="opening")
    modules["homeassistant.config_entries"].ConfigEntry = object
    modules["homeassistant.config_entries"].ConfigEntryState = types.SimpleNamespace(
        SETUP_IN_PROGRESS="setup_in_progress", LOADED="loaded",
        UNLOAD_IN_PROGRESS="unload_in_progress", NOT_LOADED="not_loaded",
    )
    modules["homeassistant.core"].HomeAssistant = object
    modules["homeassistant.core"].callback = lambda func: func
    modules["homeassistant.const"].EntityCategory = types.SimpleNamespace(DIAGNOSTIC="diagnostic")
    modules["homeassistant.helpers.device_registry"].DeviceInfo = dict
    modules["homeassistant.helpers.entity_platform"].AddEntitiesCallback = object
    modules["powertech_gate.device"].build_device_info = lambda client: {}
    modules["powertech_gate.device"].format_mac = lambda value: value
    const = modules["powertech_gate.const"]
    const.DOMAIN = "powertech_gate"
    const.CONF_PED_SUPPORTED = "pedestrian_supported"
    for name in dir(api):
        if name.startswith("STATE_"):
            setattr(const, name, getattr(api, name))
    modules["powertech_gate.api"] = api
    with patch.dict(sys.modules, modules):
        spec = importlib.util.spec_from_file_location(
            f"powertech_gate.{filename}", ROOT / "custom_components/powertech_gate" / f"{filename}.py"
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    return module


cover = load_entities("cover")
sensor = load_entities("sensor")


class PositionFeedbackTests(unittest.TestCase):
    def setUp(self):
        self.client = make_client()
        self.client.device_type = "PS19001"
        self.full = cover.PowertechPW200Cover(self.client)
        self.pedestrian = cover.PowertechPW200PedestrianCover(self.client)
        self.position = sensor.PowertechPositionSensor(self.client)

    def shadow(self, status="00,00,10,00,00,00,00,00,00", topic=None):
        receive(self.client, topic or self.client._topic_shadow_ok,
                json.dumps({"state": {"reported": {"DEV STATUS": status}}}))

    def test_invalid_shadow_status_does_not_override_position_event(self):
        receive(self.client, self.client._topic_position, "55")
        before = self.client.state.position
        for value in ("00,00,100,00", "PRIVATE_INVALID_STATUS", None, 0):
            with self.subTest(value=value):
                self.shadow(value)
                self.assertIsNone(self.client.state.raw_status)
                self.assertFalse(self.client._shadow_capabilities()["dev_status"])
                self.assertEqual(self.client.state.position, before)
                self.assertTrue(self.client.state.position_received)
                self.assertFalse(self.full.is_closed)
                self.assertFalse(self.pedestrian.is_closed)
        self.assertEqual(self.client._mqtt.published, [])

    def test_invalid_legacy_status_withdraws_shadow_closure(self):
        self.client.device_type = "PS20088D"
        for value in ("00,00,100,00", "00,00,-100,00", "00,00,00",
                      "00,00,00,00,PRIVATE_INVALID_STATUS", True, None, [], {}):
            with self.subTest(value=value):
                self.shadow("00,00,00,00")
                self.assertTrue(self.full.is_closed)
                self.assertEqual(self.client.state.position, 0)
                receive(self.client, self.client._topic_cmd_tx, "ACK PED CLOSE")
                self.assertTrue(self.pedestrian.is_closed)
                self.shadow(value)
                self.assertIsNone(self.client.state.raw_status)
                self.assertIsNone(self.client.state.position)
                self.assertEqual(self.client.state.gate_state, api.STATE_UNKNOWN)
                self.assertIsNone(self.full.is_closed)
                self.assertIsNone(self.pedestrian.is_closed)
                self.assertIsNone(self.client.state.last_ack)
                self.shadow("00,00,00,80")
                self.assertFalse(self.full.is_closed)
                self.assertEqual(self.client.state.position, 100)
        self.assertEqual(self.client._mqtt.published, [])

    def test_captured_cycles_close_and_never_hide_nonzero_positions(self):
        fixtures = json.loads((ROOT / "tests/ps19001_cycles.json").read_text())
        for cycle in fixtures:
            with self.subTest(cycle=cycle["name"]):
                self.setUp()
                positions = []
                for message in cycle["messages"]:
                    kind = message["kind"]
                    if kind == "position":
                        value = message["position_payload"]
                        receive(self.client, self.client._topic_position, str(value))
                        positions.append(value)
                        self.assertEqual(self.full.is_closed, value == 0)
                        self.assertEqual(self.pedestrian.is_closed, value == 0)
                        self.assertEqual(self.position.native_value, value)
                    elif kind == "command_ack":
                        receive(self.client, self.client._topic_cmd_tx, message["ack"])
                        if message["ack"] == "ACK PED OPEN":
                            self.assertFalse(self.pedestrian.is_closed)
                    else:
                        before = self.client.state.position
                        self.shadow(",".join(f"{value:02X}" for value in message["status_bytes"]))
                        if positions:
                            self.assertEqual(self.client.state.position, before)
                            self.assertEqual(self.full.is_closed, before == 0)
                            self.assertEqual(self.pedestrian.is_closed, before == 0)
                self.assertGreater(max(positions), 0)
                self.assertEqual(positions[-1], 0)
                self.assertTrue(self.full.is_closed)
                self.assertTrue(self.pedestrian.is_closed)
                self.assertEqual(self.client._mqtt.published, [])

    def test_stale_close_ack_cannot_hide_later_physical_opening(self):
        receive(self.client, self.client._topic_cmd_tx, "ACK FULL CLOSE")
        receive(self.client, self.client._topic_position, "40")
        self.assertFalse(self.full.is_closed)
        self.assertFalse(self.pedestrian.is_closed)

    def test_command_close_does_not_claim_closed_before_zero_feedback(self):
        receive(self.client, self.client._topic_position, "40")
        receive(self.client, self.client._topic_cmd_tx, "ACK FULL CLOSE")
        self.assertFalse(self.full.is_closed)
        self.assertFalse(self.pedestrian.is_closed)
        receive(self.client, self.client._topic_position, "0")
        self.assertTrue(self.full.is_closed)
        self.assertTrue(self.pedestrian.is_closed)

    def test_new_open_ack_is_superseded_by_next_position(self):
        receive(self.client, self.client._topic_position, "0")
        receive(self.client, self.client._topic_cmd_tx, "ACK PED OPEN;src=PRIVATE")
        self.assertFalse(self.pedestrian.is_closed)
        self.shadow()
        self.assertFalse(self.pedestrian.is_closed)
        receive(self.client, self.client._topic_position, "0")
        self.assertTrue(self.pedestrian.is_closed)
        self.assertEqual(self.client.state.last_ack, "ACK PED OPEN")

    def test_ack_attributes_contain_only_canonical_known_values(self):
        for token in ("ACK PED OPEN", "ACK PED CLOSE", "ACK FULL OPEN",
                      "ACK FULL CLOSE", "ACK STOP", "ACK STATUS:PED CLOSED,0"):
            with self.subTest(token=token):
                receive(self.client, self.client._topic_cmd_tx,
                        token + ";src=PRIVATE_ACK_METADATA;token=PRIVATE_VALUE")
                self.assertEqual(self.client.state.last_ack, token)
                for entity in (self.full, self.pedestrian):
                    self.assertEqual(entity.extra_state_attributes["last_ack"], token)
                    self.assertNotIn("PRIVATE_", json.dumps(entity.extra_state_attributes))
        for token in ("ACK PED CLOSE_INVALID", "ACK FULL CLOSE PRIVATE_VALUE",
                      "ACK STATUS:PED CLOSED,101", "PRIVATE_UNKNOWN_ACK", ""):
            with self.subTest(token=token):
                receive(self.client, self.client._topic_cmd_tx, token)
                self.assertIsNone(self.client.state.last_ack)
                for entity in (self.full, self.pedestrian):
                    self.assertIsNone(entity.extra_state_attributes["last_ack"])
                    self.assertNotIn("PRIVATE_", json.dumps(entity.extra_state_attributes))
        self.assertEqual(self.client._mqtt.published, [])

    def test_malformed_legacy_ack_cannot_establish_or_restore_closure(self):
        self.client.device_type = "PS20088D"
        self.shadow("00,00,00,80")
        for value in ("ACK PED CLOSE_INVALID", "ACK FULL CLOSE extra",
                      "ACK PED CLOSE:unexpected", "ACK PED OPEN_INVALID",
                      "ACK STATUS:PED CLOSED,101", "PRIVATE_UNKNOWN_ACK"):
            with self.subTest(value=value):
                receive(self.client, self.client._topic_cmd_tx, value)
                self.assertIsNone(self.pedestrian.is_closed)
                self.assertFalse(self.full.is_closed)
                self.assertIsNone(self.client.state.last_ack)
                self.shadow("00,00,00,80")
                self.assertFalse(self.pedestrian.is_closed)

        # A malformed ACK must not uncover an older closed shadow after an
        # accepted pedestrian-open acknowledgement.
        self.shadow("00,00,00,00")
        receive(self.client, self.client._topic_cmd_tx, "ACK PED OPEN")
        self.assertFalse(self.pedestrian.is_closed)
        receive(self.client, self.client._topic_cmd_tx, "PRIVATE_UNKNOWN_ACK")
        self.assertIsNone(self.pedestrian.is_closed)
        receive(self.client, self.client._topic_shadow_ok,
                json.dumps({"state": {"reported": {"Connected": True}}}))
        self.assertIsNone(self.pedestrian.is_closed)
        receive(self.client, self.client._topic_cmd_tx, "ACK STOP")
        self.assertIsNone(self.pedestrian.is_closed)
        self.shadow("00,00,00,80")
        self.assertFalse(self.pedestrian.is_closed)
        receive(self.client, self.client._topic_cmd_tx, "ACK PED CLOSE;src=PRIVATE")
        self.assertTrue(self.pedestrian.is_closed)
        self.assertEqual(self.client.state.last_ack, "ACK PED CLOSE")
        self.assertEqual(self.client._mqtt.published, [])

    def test_retained_and_duplicate_legacy_ack_cannot_confirm_closure(self):
        self.client.device_type = "PS20088D"
        self.shadow("00,00,00,80")
        for retained, duplicate in ((True, False), (False, True)):
            with self.subTest(retained=retained, duplicate=duplicate):
                self.client._on_message(None, None, types.SimpleNamespace(
                    topic=self.client._topic_cmd_tx,
                    payload=b"ACK FULL CLOSE;src=PRIVATE", retain=retained, dup=duplicate,
                ))
                self.assertIsNone(self.client.state.last_ack)
                self.assertIsNone(self.pedestrian.is_closed)
                self.assertFalse(self.full.is_closed)
                self.client._on_message(None, None, types.SimpleNamespace(
                    topic=self.client._topic_shadow_ok,
                    payload=json.dumps({"state": {"reported": {"DEV STATUS": "00,00,00,80"}}}).encode(),
                    retain=retained, dup=duplicate,
                ))
                self.assertIsNone(self.pedestrian.is_closed)
                receive(self.client, self.client._topic_cmd_tx, "ACK PED CLOSE")
                self.assertTrue(self.pedestrian.is_closed)
                receive(self.client, self.client._topic_cmd_tx, "ACK PED OPEN")
                self.assertFalse(self.pedestrian.is_closed)
        self.assertEqual(self.client._mqtt.published, [])

    def test_malformed_out_of_range_and_retained_positions_cannot_close_gate(self):
        receive(self.client, self.client._topic_position, "40")
        for value in ("-1", "101", "invalid", "", "2.5", "40%%"):
            receive(self.client, self.client._topic_position, value)
            self.assertEqual(self.position.native_value, 40)
        self.client._on_message(None, None, types.SimpleNamespace(
            topic=self.client._topic_position, payload=b"0", retain=True))
        self.assertFalse(self.full.is_closed)

    def test_invalid_position_never_establishes_or_replaces_observation(self):
        invalid = (
            "-1", "101", "999", "+0", "-0", "0%%", "%0", "1%0", "0 %",
            "0_0", "0000", "０", "٠", "\u00a00", "0.0", "0\n0", "0\x00",
            "", "PRIVATE_POSITION_PAYLOAD", "9" * 5000,
        )
        for model in ("PS20088D", "PS17066", "PS19001", None):
            with self.subTest(model=model):
                self.setUp()
                self.client.device_type = model
                self.connect()
                before = self.client.state
                with self.assertLogs(api.__name__, level="WARNING") as captured:
                    for payload in invalid:
                        receive(self.client, self.client._topic_position, payload)
                        self.assertEqual(self.client.state, before)
                        self.assertIsNone(self.full.is_closed)
                        self.assertIsNone(self.pedestrian.is_closed)
                        self.assertIsNone(self.position.native_value)
                    self.client._on_message(None, None, types.SimpleNamespace(
                        topic=self.client._topic_position, payload=b"0\xff",
                    ))
                    self.assertEqual(self.client.state, before)
                self.assertNotIn("PRIVATE_", " ".join(captured.output))
                receive(self.client, self.client._topic_position, "40%")
                before = self.client.state
                with self.assertLogs(api.__name__, level="WARNING"):
                    for payload in invalid:
                        receive(self.client, self.client._topic_position, payload)
                        self.assertEqual(self.client.state, before)
                        self.assertFalse(self.full.is_closed)
                        self.assertFalse(self.pedestrian.is_closed)
                        self.assertEqual(self.position.native_value, 40)
                self.assertEqual(self.client._mqtt.published, [])

    def test_valid_decimal_position_and_percent_forms(self):
        for model in ("PS20088D", "PS17066", "PS19001", None):
            with self.subTest(model=model):
                self.setUp()
                self.client.device_type = model
                for payload, expected in (("0", 0), ("100%", 100), ("007", 7),
                                          (" \t42%\r\n", 42), ("001%", 1),
                                          ("099", 99), ("000%", 0)):
                    receive(self.client, self.client._topic_position, payload)
                    self.assertEqual(self.position.native_value, expected)
                    self.assertEqual(self.full.is_closed, expected == 0)
                    self.assertEqual(self.pedestrian.is_closed, expected == 0)

    def test_position_sensor_unknown_until_event_not_shadow_estimate(self):
        self.shadow()
        self.assertIsNone(self.position.native_value)
        receive(self.client, self.client._topic_position, "20%")
        self.assertEqual(self.position.native_value, 20)
        self.shadow()
        self.assertEqual(self.position.native_value, 20)

    def test_does_not_invent_direction_from_partial_travel_value(self):
        receive(self.client, self.client._topic_position, "40")
        self.client.state = replace(self.client.state, gate_state=api.STATE_CLOSING)
        for entity in (self.full, self.pedestrian):
            self.assertFalse(entity.is_closed)
            self.assertFalse(entity.is_opening)
            self.assertFalse(entity.is_closing)

    def test_other_models_keep_existing_shadow_and_ack_behavior(self):
        self.client.device_type = "PS20088D"
        self.shadow()
        receive(self.client, self.client._topic_position, "40")
        self.assertTrue(self.full.is_closed)
        receive(self.client, self.client._topic_cmd_tx, "ACK PED OPEN")
        self.assertFalse(self.pedestrian.is_closed)
        receive(self.client, self.client._topic_position, "0")
        self.assertFalse(self.pedestrian.is_closed)
        self.shadow("00,00,00,80")
        self.assertEqual(self.client.state.position, 100)

    def test_runtime_model_identification_selects_fix(self):
        self.client.device_type = None
        self.client.state = replace(self.client.state, device_info="P190,PS19001,V0.1")
        self.assertTrue(self.client.uses_position_feedback)

    def test_network_diagnostics_default_disabled_without_disabling_position(self):
        for cls in (sensor.PowertechPW200IPAddressSensor, sensor.PowertechPW200MacAddressSensor):
            self.assertFalse(cls(self.client)._attr_entity_registry_enabled_default)
        self.assertTrue(getattr(self.position, "_attr_entity_registry_enabled_default", True))

    def connect(self):
        self.client._on_connect(
            self.client._mqtt, None, None, types.SimpleNamespace(is_failure=False), None,
        )

    def test_reconnect_discards_legacy_observations_and_preserves_validation(self):
        for model in ("PS20088D", "PS19001"):
            with self.subTest(model=model):
                self.setUp()
                self.client.device_type = model
                self.connect()
                pin = "901234"
                encoded_pin = ",".join(f"{(-ord(char) - 2 * (i % 2)) % 256:02x}"
                                       for i, char in enumerate(pin))
                receive(self.client, self.client._topic_shadow_ok, json.dumps({
                    "state": {"reported": {
                        "DEV INFO": f"P200,{model},V02", "UART VER": 2,
                        "DEV STATUS": "00,00,00,00", "Connected": True,
                        "WBT PIN": encoded_pin,
                    }},
                }))
                receive(self.client, self.client._topic_position, "0")
                receive(self.client, self.client._topic_cmd_tx, "ACK PED CLOSE")
                self.assertTrue(self.full.is_closed)
                self.assertTrue(self.pedestrian.is_closed)
                self.assertEqual(self.position.native_value, 0)
                validation = self.client.shadow_validation_result()
                self.assertTrue(validation[0])
                self.assertEqual(validation[2], pin)
                self.client._on_disconnect(None, None, None, "test", None)
                self.assertFalse(self.full.available)
                self.assertIsNone(self.client.state.position)
                self.assertIsNone(self.client.state.last_ack)
                self.assertEqual(self.client.state.gate_state, api.STATE_UNKNOWN)
                self.assertEqual(self.client.shadow_validation_result(), validation)
                # Even a late observation delivered while disconnected must
                # not be presented as current when CONNACK restores availability.
                self.shadow("00,00,00,00")
                receive(self.client, self.client._topic_position, "0")
                self.connect()
                self.assertTrue(self.full.available)
                self.assertIsNone(self.full.is_closed)
                self.assertIsNone(self.pedestrian.is_closed)
                self.assertIsNone(self.position.native_value)
                for retained, duplicate in ((True, False), (False, True)):
                    for topic, payload in (
                        (self.client._topic_shadow_ok, json.dumps({
                            "state": {"reported": {"DEV STATUS": "00,00,00,00"}},
                        })),
                        (self.client._topic_position, "0"),
                        (self.client._topic_cmd_tx, "ACK PED CLOSE"),
                    ):
                        self.client._on_message(None, None, types.SimpleNamespace(
                            topic=topic, payload=payload.encode(),
                            retain=retained, dup=duplicate,
                        ))
                    self.assertIsNone(self.full.is_closed)
                    self.assertIsNone(self.pedestrian.is_closed)
                    self.assertIsNone(self.position.native_value)
                self.assertEqual(self.client.shadow_validation_result(), validation)
                receive(self.client, self.client._topic_shadow_ok, json.dumps({
                    "state": {"reported": {"Connected": True}},
                }))
                self.assertIsNone(self.full.is_closed)
                self.shadow("00,00,00,80")
                receive(self.client, self.client._topic_position, "100")
                self.assertFalse(self.full.is_closed)
                self.assertFalse(self.pedestrian.is_closed)
                self.assertEqual(self.position.native_value, 100)
                # Invalid PIN evidence must still survive teardown as invalid,
                # rather than being treated as an absent PIN.
                receive(self.client, self.client._topic_shadow_ok, json.dumps({
                    "state": {"reported": {"WBT PIN": None}},
                }))
                self.client._on_disconnect(None, None, None, "test", None)
                self.connect()
                invalid = self.client.shadow_validation_result()
                self.assertFalse(invalid[0])
                self.assertTrue(invalid[1]["pin_invalid"])
                self.assertIsNone(invalid[2])
                self.assertEqual(self.client._mqtt.published, [])

    def test_legacy_replays_may_withdraw_but_not_establish_closure(self):
        self.client.device_type = "PS20088D"
        self.connect()
        for retained, duplicate in ((True, False), (False, True)):
            for topic, payload in (
                (self.client._topic_shadow_ok, json.dumps({
                    "state": {"reported": {"DEV STATUS": "00,00,00,80"}},
                })),
                (self.client._topic_position, "40"),
            ):
                self.shadow("00,00,00,00")
                receive(self.client, self.client._topic_cmd_tx, "ACK PED CLOSE")
                self.assertTrue(self.full.is_closed)
                self.assertTrue(self.pedestrian.is_closed)
                self.client._on_message(None, None, types.SimpleNamespace(
                    topic=topic, payload=payload.encode(),
                    retain=retained, dup=duplicate,
                ))
                self.assertIsNone(self.full.is_closed)
                self.assertIsNone(self.pedestrian.is_closed)
                self.assertIsNone(self.position.native_value)
                self.assertIsNone(self.client.state.last_ack)
        self.assertEqual(self.client._mqtt.published, [])

    def test_new_connack_without_disconnect_discards_legacy_observations(self):
        self.client.device_type = "PS20088D"
        self.connect()
        self.shadow("00,00,00,00")
        receive(self.client, self.client._topic_position, "0")
        receive(self.client, self.client._topic_cmd_tx, "ACK PED CLOSE")
        self.connect()
        self.assertIsNone(self.full.is_closed)
        self.assertIsNone(self.pedestrian.is_closed)
        self.assertIsNone(self.position.native_value)
        self.assertIsNone(self.client.state.last_ack)

    def test_disconnect_makes_both_covers_and_sensor_unavailable(self):
        self.client._connected.set()
        receive(self.client, self.client._topic_position, "40")
        self.assertTrue(self.full.available)
        self.client._on_disconnect(None, None, None, "test", None)
        self.assertFalse(self.full.available)
        self.assertFalse(self.pedestrian.available)
        self.assertFalse(self.position.available)


if __name__ == "__main__":
    unittest.main()
