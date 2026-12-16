"""Offline tests of the diagnostic export using the production API state."""

from dataclasses import replace
import importlib.util
import json
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import patch

from test_position_feedback import api, make_client, receive

ROOT = Path(__file__).resolve().parents[1]
DOMAIN = "powertech_gate"
REDACTED = "**REDACTED**"


def redact(data, keys):
    """Stand-in for HA's key-based recursive redaction helper."""
    if isinstance(data, dict):
        return {key: REDACTED if key in keys else redact(value, keys)
                for key, value in data.items()}
    if isinstance(data, list):
        return [redact(value, keys) for value in data]
    return data


def load_diagnostics():
    modules = {name: types.ModuleType(name) for name in (
        "homeassistant", "homeassistant.components", "homeassistant.components.diagnostics",
        "homeassistant.config_entries", "homeassistant.core", "powertech_gate.const",
    )}
    modules["homeassistant.components.diagnostics"].async_redact_data = redact
    modules["homeassistant.config_entries"].ConfigEntry = object
    modules["homeassistant.core"].HomeAssistant = object
    modules["powertech_gate.const"].DOMAIN = DOMAIN
    modules["powertech_gate.api"] = api
    with patch.dict(sys.modules, modules):
        spec = importlib.util.spec_from_file_location(
            "powertech_gate.diagnostics",
            ROOT / "custom_components/powertech_gate/diagnostics.py",
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module


class DiagnosticsExportTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.diagnostics = load_diagnostics()
        self.client = make_client()
        self.client.device_type = "PS19001"
        self.client.status_feedback_enabled = True
        self.client._connected.set()
        self.entry = types.SimpleNamespace(entry_id="entry", data={
            "device_label": "PRIVATE_LABEL",
            "thing_id": "PRIVATE_THING",
            "endpoint": "PRIVATE_ENDPOINT",
            "source_id": "PRIVATE_SOURCE",
            "cert_path": "PRIVATE_CERT_PATH",
            "key_path": "PRIVATE_KEY_PATH",
            "ca_path": "PRIVATE_CA_PATH",
            "device_type": "PS19001",
            "protocol_validated": True,
        })
        self.client.device_label = self.entry.data["device_label"]
        self.client.thing_id = self.entry.data["thing_id"]
        self.hass = types.SimpleNamespace(data={DOMAIN: {"entry": self.client}})
        self.client.state.uart_version = 1
        self.client.state.wbt_version = "V02"
        self.client.state.device_info = "P190,PS19001,PRIVATE_RAW_INFO"
        self.client.state.ip_address = "PRIVATE_IP"
        self.client.state.wifi_mac = "PRIVATE_MAC"
        self.client.state.raw_status = "PRIVATE_RAW_STATUS"

    async def export(self):
        state = self.client.state
        original_entry = dict(self.entry.data)
        result = await self.diagnostics.async_get_config_entry_diagnostics(
            self.hass, self.entry,
        )
        self.assertIs(self.client.state, state)
        self.assertEqual(self.entry.data, original_entry)
        self.assertEqual(self.client._mqtt.published, [])
        return result

    def status(self):
        receive(self.client, self.client._topic_cmd_tx, "ACK STATUS:PED CLOSED,0")

    async def test_export_redacts_labels_and_raw_metadata(self):
        result = await self.export()
        self.assertNotIn("PRIVATE_", json.dumps(result))
        self.assertEqual(result["config_entry"]["device_label"], REDACTED)
        device = result["device"]
        self.assertEqual(device["name"], REDACTED)
        self.assertEqual(device["device_info"], REDACTED)
        self.assertTrue(device["device_info_present"])
        self.assertEqual(device["model"], "PS19001")
        self.assertEqual(device["firmware"], "V02")
        self.assertTrue(device["protocol_validated"])
        self.assertEqual(result["status_polling"], self.client.status_poller.snapshot())

    async def test_export_omits_unknown_config_and_unvalidated_metadata(self):
        self.entry.data.update({
            "opaque_extension": "PRIVATE_EXTENSION",
            "device_type": "PRIVATE_CONFIG_MODEL",
            "setup_method": "PRIVATE_METHOD",
            "pin_verified": "PRIVATE_FLAG",
        })
        self.client.state.device_info = "P190,PRIVATE_MODEL"
        self.client.state.wbt_version = "PRIVATE_FIRMWARE"
        self.client.state.uart_version = "PRIVATE_UART"
        self.client.state.online = "PRIVATE_ONLINE"
        result = await self.export()
        self.assertNotIn("PRIVATE_", json.dumps(result))
        config = result["config_entry"]
        self.assertNotIn("opaque_extension", config)
        for field in ("device_type", "setup_method", "pin_verified"):
            self.assertIsNone(config[field])
        for field in ("model", "firmware", "uart_version", "online", "pin_verified"):
            self.assertIsNone(result["device"][field])

    async def test_fresh_feedback_is_preserved_and_expired_is_not_current(self):
        clock = types.SimpleNamespace(monotonic=lambda: 0.0)
        with patch.object(api, "time", clock):
            self.status()
            clock.monotonic = lambda: 60.0
            current = (await self.export())["device"]
            self.assertTrue(current["live_feedback_available"])
            self.assertEqual(current["position"], 0)
            self.assertEqual(current["status_text"], "PED CLOSED")
            self.assertEqual(current["opening_mode"], "closed")

            clock.monotonic = lambda: 60.1
            expired = (await self.export())["device"]
            self.assertFalse(expired["live_feedback_available"])
            self.assertIsNone(expired["position"])
            self.assertIsNone(expired["status_text"])
            self.assertEqual(expired["opening_mode"], "unknown")
            self.assertEqual(current["feedback_state"], "fresh")
            self.assertEqual(expired["feedback_state"], "stale")
            self.assertEqual(self.client.state.position, 0)
            self.assertEqual(self.client.state.opening_mode, "closed")

            self.status()
            restored = (await self.export())["device"]
            self.assertEqual(restored["feedback_state"], "fresh")
            self.assertEqual(restored["position"], 0)

    async def test_missing_and_disconnected_feedback_is_unavailable(self):
        self.client.state.position = 0  # Shadow estimate, not live feedback.
        initial = (await self.export())["device"]
        self.assertFalse(initial["live_feedback_available"])
        self.assertIsNone(initial["position"])
        self.assertEqual(initial["feedback_state"], "unavailable")
        self.status()
        self.client._on_disconnect(None, None, None, 0)
        disconnected = (await self.export())["device"]
        self.assertEqual(disconnected["feedback_state"], "unavailable")
        self.assertFalse(disconnected["mqtt_connected"])
        self.assertIsNone(disconnected["position"])

    async def test_mqtt_disconnect_codes_are_private_and_invalidate_feedback(self):
        class OpaqueReason:
            def __init__(self, value):
                self.value = value

            def __str__(self):
                return "PRIVATE_REASON_TEXT"

            def __int__(self):
                return 128

        for reason, expected in (
            (OpaqueReason(128), "128"), (0, "0"), (255, "255"),
            (OpaqueReason(-1), "unknown"), (OpaqueReason(256), "unknown"),
            (OpaqueReason(True), "unknown"), (OpaqueReason("128"), "unknown"),
            (True, "unknown"), ("128", "unknown"),
            ("PRIVATE_RAW_REASON", "unknown"), (None, "unknown"),
        ):
            self.client._connected.set()
            self.status()
            with self.assertLogs(api.__name__, level="WARNING") as captured:
                self.client._on_disconnect(None, None, None, reason)
            result = (await self.export())["device"]
            self.assertIn(f"code={expected} ", captured.output[0])
            self.assertNotIn("PRIVATE_", " ".join(captured.output))
            self.assertEqual(self.client.last_disconnect_reason, expected)
            self.assertEqual(result["last_disconnect_reason"], expected)
            self.assertFalse(result["mqtt_connected"])
            self.assertFalse(result["live_feedback_available"])
            self.assertIsNone(result["position"])
            self.assertEqual(result["feedback_state"], "unavailable")

    async def test_export_rejects_unvalidated_disconnect_reason(self):
        for reason, expected in (
            (None, None), ("0", "0"), ("255", "255"), ("unknown", "unknown"),
            ("PRIVATE_RAW_REASON", "unknown"), ("256", "unknown"),
            ("-1", "unknown"), ("001", "unknown"), ("1\n", "unknown"),
            (128, "unknown"), (True, "unknown"),
        ):
            self.client._last_disconnect_reason = reason
            result = (await self.export())["device"]
            self.assertEqual(result["last_disconnect_reason"], expected)

    async def test_connect_logs_only_code_and_preserves_failure_handling(self):
        class OpaqueReason:
            def __init__(self, value, is_failure):
                self.value = value
                self.is_failure = is_failure

            def __str__(self):
                return "PRIVATE_CONNECT_REASON"

        self.client._on_disconnect(None, None, None, 128)
        mqtt = self.client._mqtt
        with self.assertLogs(api.__name__, level="INFO") as captured:
            self.client._on_connect(mqtt, None, None, OpaqueReason(135, True))
        self.assertIn("code=135", captured.output[0])
        self.assertNotIn("PRIVATE_", " ".join(captured.output))
        self.assertFalse(self.client.is_connected)
        self.assertEqual(self.client.last_disconnect_reason, "128")
        self.assertEqual(mqtt.subscriptions, [])
        with self.assertLogs(api.__name__, level="INFO") as captured:
            self.client._on_connect(mqtt, None, None, OpaqueReason(0, False))
        self.assertIn("code=0", captured.output[0])
        self.assertNotIn("PRIVATE_", " ".join(captured.output))
        self.assertTrue(self.client.is_connected)
        self.assertIsNone((await self.export())["device"]["last_disconnect_reason"])
        self.assertEqual(len(mqtt.subscriptions), 5)
        self.assertEqual(mqtt.published, [])

    async def test_snapshot_replaced_during_export_is_not_reported_as_fresh(self):
        clock = types.SimpleNamespace(monotonic=lambda: 0.0)
        with patch.object(api, "time", clock):
            self.status()
            clock.monotonic = lambda: 61.0
            fresh = replace(self.client.state, position=100, gate_state=api.STATE_OPEN,
                            status_text="PED OPENED", opening_mode="full",
                            feedback_updated_at=61.0)
            original = type(self.client).live_feedback_available

            def update_then_check(client):
                client.state = fresh
                return original.fget(client)

            with patch.object(type(self.client), "live_feedback_available",
                              new=property(update_then_check)):
                result = await self.diagnostics.async_get_config_entry_diagnostics(
                    self.hass, self.entry,
                )

            self.assertEqual(result["device"]["feedback_state"], "unavailable")
            self.assertFalse(result["device"]["live_feedback_available"])
            self.assertIsNone(result["device"]["position"])
            self.assertIs(self.client.state, fresh)
            self.assertEqual(self.client._mqtt.published, [])

    async def test_invalid_diagnostic_scalar_types_do_not_change_live_feedback(self):
        valid = {"IP": "192.0.2.42", "WiFi MAC": "02:00:00:00:00:AB",
                 "WBT VER": "P3.6", "Connected": True}

        def shadow(reported):
            receive(self.client, self.client._topic_shadow_ok,
                    json.dumps({"state": {"reported": reported}}))

        self.status()
        stamp = self.client.state.feedback_updated_at
        for key, attr, values in (
            ("IP", "ip_address", ([], {"value": "PRIVATE_IP"}, True, 42, "")),
            ("WiFi MAC", "wifi_mac", ([], {"value": "PRIVATE_MAC"}, True, 42, "PRIVATE_MAC")),
            ("WBT VER", "wbt_version", ([], {"value": "PRIVATE_FW"}, True, 3.6, "")),
            ("Connected", "online", ([], {"value": "PRIVATE_ONLINE"}, "true", 1, 1.0)),
        ):
            for index, invalid in enumerate(values):
                with self.subTest(key=key, index=index):
                    shadow(valid)
                    with self.assertLogs(api.__name__, level="DEBUG") as captured:
                        shadow({key: invalid})
                    self.assertIsNone(getattr(self.client.state, attr))
                    self.assertTrue(any(r.levelname == "WARNING" for r in captured.records))
                    self.assertNotIn("PRIVATE_", " ".join(captured.output))
                    self.assertIs(self.client.physical_gate_closed, True)
                    self.assertEqual(self.client.state.feedback_updated_at, stamp)
                    self.assertFalse(self.client.state.feedback_metadata_invalid)
                    result = await self.export()
                    self.assertEqual(result["device"]["feedback_state"], "fresh")
                    self.assertNotIn("PRIVATE_", json.dumps(result))
                    shadow(valid)
                    self.assertEqual(getattr(self.client.state, attr), valid[key])
        self.assertEqual(self.client._mqtt.published, [])

    async def test_diagnostic_metadata_partial_updates_and_explicit_null(self):
        def shadow(reported):
            receive(self.client, self.client._topic_shadow_update,
                    json.dumps({"state": {"reported": reported}}))

        shadow({"IP": "192.0.2.42", "WiFi MAC": "02:00:00:00:00:AB",
                "WBT VER": "P3.6", "Connected": False})
        shadow({"WBT VER": "P3.7"})
        self.assertEqual(self.client.state.ip_address, "192.0.2.42")
        self.assertEqual(self.client.state.wifi_mac, "02:00:00:00:00:AB")
        self.assertEqual(self.client.state.wbt_version, "P3.7")
        self.assertIs(self.client.state.online, False)
        with self.assertNoLogs(api.__name__, level="WARNING"):
            shadow({"IP": None, "WiFi MAC": None, "WBT VER": None, "Connected": None})
        for name in ("ip_address", "wifi_mac", "wbt_version", "online"):
            self.assertIsNone(getattr(self.client.state, name))
        self.assertFalse(self.client.state.feedback_metadata_invalid)
        self.assertEqual(self.client._mqtt.published, [])

    async def test_invalid_metadata_is_unavailable_not_legacy_feedback(self):
        self.status()
        self.assertEqual((await self.export())["device"]["feedback_state"], "fresh")
        with self.assertLogs(api.__name__, level="WARNING") as captured:
            receive(self.client, self.client._topic_shadow_ok, json.dumps({
                "state": {"reported": {"DEV INFO": ["PRIVATE_MODEL"], "UART VER": True}}
            }))
        self.assertNotIn("PRIVATE_", " ".join(captured.output))
        result = await self.export()
        device = result["device"]
        self.assertNotIn("PRIVATE_", json.dumps(result))
        self.assertTrue(device["feedback_metadata_invalid"])
        self.assertEqual(device["feedback_state"], "unavailable")
        self.assertFalse(device["live_feedback_available"])
        self.assertIsNone(device["model"])
        self.assertIsNone(device["uart_version"])
        self.assertIsNone(device["position"])
        self.assertIsNone(device["status_text"])
        self.assertEqual(device["opening_mode"], "unknown")

    async def test_unsupported_model_or_uart_preserves_existing_position(self):
        for model, uart in (("PS20088D", 1), ("PS19001", 2)):
            with self.subTest(model=model, uart=uart):
                self.client.state.device_info = f"P190,{model},V02"
                self.client.state.uart_version = uart
                self.client.state.position = 42
                result = (await self.export())["device"]
                self.assertEqual(result["feedback_state"], "not_applicable")
                self.assertFalse(result["live_feedback_available"])
                self.assertEqual(result["position"], 42)


class RegistryMetadataTests(unittest.TestCase):
    def setUp(self):
        modules = {name: types.ModuleType(name) for name in (
            "homeassistant", "homeassistant.helpers", "homeassistant.helpers.device_registry",
            "powertech_gate.const",
        )}
        registry = modules["homeassistant.helpers.device_registry"]
        registry.CONNECTION_NETWORK_MAC = "mac"
        registry.DeviceInfo = dict
        modules["powertech_gate.const"].DOMAIN = DOMAIN
        modules["powertech_gate.api"] = api
        with patch.dict(sys.modules, modules):
            spec = importlib.util.spec_from_file_location(
                "powertech_gate.device", ROOT / "custom_components/powertech_gate/device.py",
            )
            self.device = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(self.device)
        self.client = make_client()

    def test_mac_registry_accepts_only_complete_hex_address(self):
        expected = "02:00:00:00:00:AB"
        for raw in ("0200000000ab", "02:00:00:00:00:ab", "02-00-00-00-00-ab",
                    "0200.0000.00ab", "02 00 00 00 00 ab", " 02:00:00:00:00:AB "):
            with self.subTest(raw=raw):
                self.assertEqual(self.device.format_mac(raw), expected)
                self.client.state.wifi_mac = raw
                self.assertEqual(self.device.build_device_info(self.client)["connections"],
                                 {("mac", expected)})
        for raw in (None, "", True, 123, [], {"PRIVATE_MAC": True},
                    ["02:00:00:00:00:AB"], "PRIVATE_MAC", "GG:00:00:00:00:AB",
                    "02:00:00:00:00", "02/00/00/00/00/AB",
                    "00:00:00:00:00:00", "FF:FF:FF:FF:FF:FF"):
            with self.subTest(raw=raw):
                self.assertIsNone(self.device.format_mac(raw))
                self.client.state.wifi_mac = raw
                self.assertEqual(self.device.build_device_info(self.client)["connections"], set())
