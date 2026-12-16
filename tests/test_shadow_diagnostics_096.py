"""Offline MQTT shadow diagnostics tests; no Home Assistant or gate required."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]

pkg = types.ModuleType('powertech_gate')
pkg.__path__ = [str(ROOT / 'custom_components' / 'powertech_gate')]
sys.modules['powertech_gate'] = pkg
const = types.ModuleType('powertech_gate.const')
const.DEFAULT_PORT = 8883
for name in ('CLOSED', 'CLOSING', 'FACTORY', 'OPEN', 'OPENING', 'PARTIAL_OPEN',
             'PARTIAL_OPENING', 'STOPPED', 'UNKNOWN'):
    setattr(const, 'STATE_' + name, name.lower())
sys.modules['powertech_gate.const'] = const

class FakePublishInfo:
    def __init__(self, rc=0):
        self.rc = rc
    def wait_for_publish(self, timeout=None):
        return True

class FakeMQTTClient:
    def __init__(self, *args, **kwargs):
        self.subscriptions = []
        self.published = []
        self.mid = 0
        self.publish_rc = 0
        self.subscribe_rc_by_topic = {}
    def reconnect_delay_set(self, **kwargs): pass
    def tls_set(self, **kwargs): pass
    def subscribe(self, topic, qos=0):
        self.mid += 1
        self.subscriptions.append((self.mid, topic))
        return self.subscribe_rc_by_topic.get(topic, 0), self.mid
    def publish(self, topic, payload, qos=0):
        self.published.append((topic, payload, qos))
        return FakePublishInfo(self.publish_rc)
    def connect(self, *args, **kwargs): return 0
    def loop_start(self): pass
    def disconnect(self): pass
    def loop_stop(self): pass

mqtt_mod = types.ModuleType('paho.mqtt.client')
mqtt_mod.Client = FakeMQTTClient
mqtt_mod.CallbackAPIVersion = types.SimpleNamespace(VERSION2=2)
mqtt_mod.MQTTv311 = 4
mqtt_mod.MQTT_ERR_SUCCESS = 0
sys.modules['paho'] = types.ModuleType('paho')
sys.modules['paho.mqtt'] = types.ModuleType('paho.mqtt')
sys.modules['paho.mqtt.client'] = mqtt_mod
sys.modules['paho.mqtt'].client = mqtt_mod

spec = importlib.util.spec_from_file_location(
    'powertech_gate.api',
    ROOT / 'custom_components' / 'powertech_gate' / 'api.py',
)
api = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = api
spec.loader.exec_module(api)

class FakeLoop:
    def call_soon_threadsafe(self, fn): fn()

class ShadowDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        self.client = api.PW200Client(
            endpoint='test.invalid', thing_id='test-thing', source_id='test-source',
            cert_path='/not/used', key_path='/not/used', ca_path=None,
            event_loop=FakeLoop(),
        )
        self.mqtt = self.client._mqtt
        self.client.SHADOW_RETRY_INTERVAL_SECONDS = 0.025

    def connect(self):
        self.client._on_connect(
            self.mqtt, None, None, types.SimpleNamespace(is_failure=False), None
        )

    def ack(self, kind, accepted=True):
        for mid, topic in reversed(self.mqtt.subscriptions):
            if kind in topic and mid in self.client._pending_subscriptions:
                self.client._on_subscribe(
                    self.mqtt, None, mid,
                    [types.SimpleNamespace(is_failure=not accepted)], None
                )
                return
        self.fail(f'No subscription for {kind}')

    def shadow_requests(self):
        return [x for x in self.mqtt.published if x[0].endswith('/shadow/get')]

    def test_initial_get_waits_for_both_response_subacks(self):
        self.connect()
        self.assertEqual(self.shadow_requests(), [])
        self.assertFalse(self.client.request_shadow())
        self.ack('get/accepted')
        self.assertEqual(self.shadow_requests(), [])
        self.ack('get/rejected')
        self.assertEqual(len(self.shadow_requests()), 1)
        self.assertTrue(self.client._shadow_subscribed.is_set())
        self.assertTrue(all(topic.endswith('/shadow/get') for topic, _, _ in self.mqtt.published))

    def test_rejected_suback_does_not_request_shadow(self):
        self.connect()
        self.ack('get/accepted')
        self.ack('get/rejected', accepted=False)
        self.assertFalse(self.client._shadow_subscribed.is_set())
        self.assertEqual(self.shadow_requests(), [])

    def test_subscribe_request_failure_is_logged_and_blocks_get(self):
        self.mqtt.subscribe_rc_by_topic[self.client._topic_shadow_err] = 4
        self.connect()
        self.ack('get/accepted')
        self.assertFalse(self.client._shadow_subscribed.is_set())
        self.assertEqual(self.shadow_requests(), [])

    def test_retries_after_subacks_and_timeout_summary(self):
        self.connect()
        self.ack('get/accepted')
        self.ack('get/rejected')
        with self.assertLogs(api.__name__, level='WARNING') as captured:
            valid, capabilities = self.client.wait_for_shadow_capabilities(0.14)
        self.assertFalse(valid)
        self.assertFalse(capabilities['dev_status'])
        self.assertGreaterEqual(len(self.shadow_requests()), 2)
        self.assertTrue(any('shadow validation timed out' in line for line in captured.output))
        self.assertTrue(any('get_accepted=0' in line for line in captured.output))
        self.assertEqual(len(self.mqtt.published), len(self.shadow_requests()))

    def test_get_accepted_enables_validation(self):
        self.connect()
        self.ack('get/accepted')
        self.ack('get/rejected')
        msg = types.SimpleNamespace(
            topic=self.client._topic_shadow_ok,
            payload=json.dumps({'state': {'reported': {
                'DEV INFO': 'P190U,PS20088D,V02',
                'DEV STATUS': '60,64,AA,00,40,00,00,40,00',
            }}}).encode(),
        )
        self.client._on_message(self.mqtt, None, msg)
        valid, capabilities = self.client.wait_for_shadow_capabilities(0.05)
        self.assertTrue(valid)
        self.assertTrue(capabilities['dev_info'])
        self.assertTrue(capabilities['dev_status'])
        self.assertEqual(self.client._shadow_get_accepted, 1)

    def test_status_decoder_rejects_non_byte_tokens(self):
        invalid = (None, True, 0, [], {}, "", "00,00,00", "00,00,00,100",
                   "00,00,100,00", "00,00,-100,00", "00,00,+0,00",
                   "00,00,0x0,00", "00,00,0_0,00", "00,00,０,00",
                   "00,00,00,00,", "00,00,00,00,100",
                   "00,00,00,00,PRIVATE_INVALID_STATUS")
        for value in invalid:
            with self.subTest(value=value):
                self.assertEqual(api.PW200Client.decode_gate_state(value), api.STATE_UNKNOWN)
        for value, expected in (
            ("00,00,00,00", api.STATE_CLOSED),
            ("00,00,00,80", api.STATE_OPEN),
            ("0, a, 40, 0", api.STATE_CLOSING),
            ("00,00,50,80,00,00,00,00,00", api.STATE_PARTIAL_OPENING),
            ("80,00,00,00", api.STATE_FACTORY),
            ("00,00,30,00", api.STATE_PARTIAL_OPEN),
            ("00,00,60,80", api.STATE_STOPPED),
            ("00,00,40,80", api.STATE_OPENING),
        ):
            with self.subTest(value=value):
                self.assertEqual(api.PW200Client.decode_gate_state(value), expected)

    def test_only_valid_status_enables_passive_validation(self):
        self.client._connected.set()
        def shadow(reported):
            self.client._on_message(self.mqtt, None, types.SimpleNamespace(
                topic=self.client._topic_shadow_ok,
                payload=json.dumps({"state": {"reported": reported}}).encode(),
            ))

        shadow({"DEV INFO": "P190,PS20088D,V02", "DEV STATUS": "00,00,00,80"})
        self.assertTrue(self.client.wait_for_shadow_capabilities(0.01)[0])
        shadow({"Connected": True})
        self.assertTrue(self.client.wait_for_shadow_capabilities(0.01)[0])

        for value in ("00,00,100,00", "PRIVATE_INVALID_STATUS", "", None, False, []):
            with self.subTest(value=value):
                with self.assertLogs(api.__name__, level="DEBUG") as captured:
                    shadow({"DEV STATUS": value})
                self.assertIsNone(self.client.state.raw_status)
                self.assertTrue(any(record.levelname == "WARNING" for record in captured.records))
                self.assertNotIn("PRIVATE_", " ".join(captured.output))
                with patch.object(api.time, "monotonic", side_effect=[100., 101., 102., 131.]):
                    with patch.object(api.time, "sleep"), self.assertLogs(api.__name__, level="WARNING"):
                        valid, capabilities = self.client.wait_for_shadow_capabilities(0.01)
                self.assertFalse(valid)
                self.assertFalse(capabilities["dev_status"])
                shadow({"Connected": False})
                self.assertFalse(self.client._shadow_capabilities()["dev_status"])
                shadow({"DEV STATUS": "00,00,00,80"})
                self.assertTrue(self.client.wait_for_shadow_capabilities(0.01)[0])
        self.assertEqual(self.mqtt.published, [])

    def test_pin_decoder_accepts_only_six_hex_bytes_for_ascii_digits(self):
        pin = "901234"
        encoded = ",".join(f"{(-ord(char) - 2 * (i % 2)) % 256:02x}"
                           for i, char in enumerate(pin))
        first, rest = encoded.split(",", 1)
        valid = (encoded, encoded.upper(), " " + encoded.replace(",", ", ") + " ")
        for value in valid:
            self.assertEqual(api.PW200Client.decode_wbt_pin(value), pin)
        invalid = (None, True, [], {}, 0, "", "00,00,00,00,00,00",
                   encoded + ",00", first + "," + rest.rsplit(",", 1)[0],
                   "1" + first + "," + rest, "+" + first + "," + rest,
                   "0x" + first + "," + rest, first[0] + "_" + first[1] + "," + rest,
                   "PRIVATE_PIN_PAYLOAD")
        for value in invalid:
            with self.subTest(value=value):
                self.assertIsNone(api.PW200Client.decode_wbt_pin(value))

    def test_invalid_pin_report_never_becomes_missing_pin(self):
        self.client._connected.set()
        pin = "901234"
        encoded = ",".join(f"{(-ord(char) - 2 * (i % 2)) % 256:02x}"
                           for i, char in enumerate(pin))

        def shadow(reported):
            self.client._on_message(self.mqtt, None, types.SimpleNamespace(
                topic=self.client._topic_shadow_ok,
                payload=json.dumps({"state": {"reported": reported}}).encode(),
            ))

        def check_rejected():
            with patch.object(api.time, "monotonic", side_effect=[100., 101., 102., 131.]):
                with patch.object(api.time, "sleep"), self.assertLogs(api.__name__, level="WARNING"):
                    valid, capabilities = self.client.wait_for_shadow_capabilities(0.01)
            self.assertFalse(valid)
            self.assertTrue(capabilities["pin_invalid"])
            self.assertFalse(capabilities["pin_verification"])
            self.assertIsNone(self.client.decoded_pin)

        shadow({"DEV INFO": "P190,PS20088D,V02", "DEV STATUS": "00,00,00,80"})
        self.assertTrue(self.client.wait_for_shadow_capabilities(0.01)[0])
        self.assertIsNone(self.client.decoded_pin)
        for value in (None, [], False, "", "PRIVATE_PIN_PAYLOAD", "00,00,00,00,00,00"):
            with self.subTest(value=value):
                with self.assertLogs(api.__name__, level="DEBUG") as captured:
                    shadow({"WBT PIN": value})
                self.assertTrue(any(record.levelname == "WARNING" for record in captured.records))
                self.assertNotIn("PRIVATE_", " ".join(captured.output))
                check_rejected()
                shadow({"Connected": True})
                check_rejected()
                shadow({"WBT PIN": encoded})
                self.assertEqual(self.client.decoded_pin, pin)
                valid, capabilities = self.client.wait_for_shadow_capabilities(0.01)
                self.assertTrue(valid)
                self.assertTrue(capabilities["pin_verification"])
                self.assertFalse(capabilities["pin_invalid"])
                shadow({"Connected": False})
                self.assertEqual(self.client.decoded_pin, pin)
        self.assertEqual(self.mqtt.published, [])

    def test_get_rejected_logs_only_numeric_code(self):
        msg = types.SimpleNamespace(
            topic=self.client._topic_shadow_err,
            payload=b'{"code":403,"message":"SECRET_RESPONSE_DO_NOT_LOG"}',
        )
        with self.assertLogs(api.__name__, level='WARNING') as captured:
            self.client._on_message(self.mqtt, None, msg)
        self.assertIn('code=403', captured.output[0])
        self.assertNotIn('SECRET_RESPONSE_DO_NOT_LOG', captured.output[0])
        self.assertEqual(self.client._shadow_get_rejected, 1)

    def test_invalid_shadow_envelopes_leave_existing_state_untouched(self):
        self.connect()
        self.client.device_type = "PS19001"
        self.client.status_feedback_enabled = True
        self.client._on_message(self.mqtt, None, types.SimpleNamespace(
            topic=self.client._topic_shadow_ok,
            payload=json.dumps({"state": {"reported": {
                "DEV INFO": "P190,PS19001,V02", "UART VER": 1,
                "DEV STATUS": "00,00,00,80", "Connected": True,
            }}}).encode(),
        ))
        self.client._on_message(self.mqtt, None, types.SimpleNamespace(
            topic=self.client._topic_cmd_tx, payload=b"ACK STATUS:FULL OPENED,100",
        ))
        self.assertEqual(self.client.state.position, 100)
        self.assertTrue(self.client.live_feedback_available)
        state = self.client.state
        pin = self.client.decoded_pin
        notifications = []
        remove = self.client.add_listener(lambda: notifications.append(True))
        self.addCleanup(remove)
        invalid = (None, [], 42, True, "PRIVATE_ROOT", {"state": None},
                   {"state": []}, {"state": "PRIVATE_STATE"},
                   {"state": {"reported": None}}, {"state": {"reported": []}},
                   {"state": {"reported": "PRIVATE_REPORTED"}})
        for topic in (self.client._topic_shadow_ok, self.client._topic_shadow_update):
            for index, envelope in enumerate(invalid):
                with self.subTest(topic=topic, index=index):
                    with self.assertLogs(api.__name__, level="WARNING") as captured:
                        self.client._on_message(self.mqtt, None, types.SimpleNamespace(
                            topic=topic, payload=json.dumps(envelope).encode(),
                        ))
                    self.assertEqual(len(captured.records), 1)
                    self.assertIn("Invalid Powertech shadow structure", captured.output[0])
                    self.assertNotIn("PRIVATE_", captured.output[0])
                    self.assertIs(self.client.state, state)
                    self.assertEqual(self.client.decoded_pin, pin)
                    self.assertEqual(notifications, [])
                    self.assertTrue(self.client.live_feedback_available)
                    self.assertEqual(self.mqtt.published, [])
        # The counters represent deliveries on the accepted GET topic, not
        # successfully parsed or validated feedback.
        self.assertEqual(self.client._shadow_get_accepted, 1 + len(invalid))

    def test_shadow_without_reported_state_is_a_noop(self):
        state = self.client.state
        notifications = []
        remove = self.client.add_listener(lambda: notifications.append(True))
        self.addCleanup(remove)
        for topic in (self.client._topic_shadow_ok, self.client._topic_shadow_update):
            for envelope in ({}, {"state": {}},
                             {"state": {"desired": {"DEV STATUS": "00,00,00,00"}}}):
                with self.subTest(topic=topic, envelope=envelope):
                    with self.assertNoLogs(api.__name__, level="WARNING"):
                        self.client._on_message(self.mqtt, None, types.SimpleNamespace(
                            topic=topic, payload=json.dumps(envelope).encode(),
                        ))
                    self.assertIs(self.client.state, state)
                    self.assertEqual(notifications, [])
                    self.assertFalse(self.client._shadow_capabilities()["dev_status"])
        self.assertEqual(self.mqtt.published, [])

    def test_shadow_json_parser_limits_do_not_escape_callback(self):
        depth = max(3000, sys.getrecursionlimit() + 20)
        payloads = [b"PRIVATE_INVALID_JSON", b"[" * depth + b"]" * depth]
        digit_limit = sys.get_int_max_str_digits()
        if digit_limit:
            payloads.append(b'{"code":' + b"9" * (digit_limit + 1) + b"}")
        state = self.client.state
        for topic in (self.client._topic_shadow_ok, self.client._topic_shadow_update,
                      self.client._topic_shadow_err):
            for index, payload in enumerate(payloads):
                with self.subTest(topic=topic, index=index):
                    with self.assertLogs(api.__name__, level="WARNING") as captured:
                        self.client._on_message(self.mqtt, None, types.SimpleNamespace(
                            topic=topic, payload=payload,
                        ))
                    self.assertEqual(len(captured.records), 1)
                    expected = ("Powertech shadow request rejected; code=None"
                                if topic == self.client._topic_shadow_err
                                else "Invalid Powertech shadow JSON")
                    if index == 1 and topic != self.client._topic_shadow_err:
                        self.assertTrue(any(message in captured.output[0] for message in (
                            expected, "Invalid Powertech shadow structure",
                        )))
                    else:
                        self.assertIn(expected, captured.output[0])
                    self.assertNotIn("PRIVATE_", captured.output[0])
                    self.assertIs(self.client.state, state)
        self.assertEqual(self.client._shadow_get_rejected, len(payloads))
        self.assertEqual(self.client._shadow_get_accepted, len(payloads))
        self.assertEqual(self.mqtt.published, [])

    def test_reconnect_requires_new_subacks(self):
        self.connect()
        self.ack('get/accepted')
        self.ack('get/rejected')
        self.client._on_disconnect(self.mqtt, None, None, 'normal', None)
        self.assertFalse(self.client.request_shadow())
        self.connect()
        self.assertFalse(self.client.request_shadow())
        self.ack('get/accepted')
        self.assertFalse(self.client._shadow_subscribed.is_set())
        self.ack('get/rejected')
        self.assertTrue(self.client._shadow_subscribed.is_set())
        self.assertEqual(len(self.shadow_requests()), 2)

    def test_failed_shadow_publish_reports_failure_without_gate_commands(self):
        self.connect()
        self.ack('get/accepted')
        self.mqtt.publish_rc = 4
        with self.assertLogs(api.__name__, level='WARNING'):
            self.ack('get/rejected')
        self.assertEqual(self.client._shadow_publish_failures, 1)
        self.assertEqual(len(self.shadow_requests()), 1)
        self.assertNotIn('/wbt01Rx', self.mqtt.published[0][0])

    def test_routine_ack_and_position_activity_is_debug_only(self):
        ack = types.SimpleNamespace(
            topic=self.client._topic_cmd_tx,
            payload=b'ACK FULL OPEN',
        )
        position = types.SimpleNamespace(
            topic=self.client._topic_position,
            payload=b'45%',
        )
        with self.assertLogs(api.__name__, level='DEBUG') as captured:
            self.client._on_message(self.mqtt, None, ack)
            self.client._on_message(self.mqtt, None, position)
        self.assertEqual(self.client.state.last_ack, 'ACK FULL OPEN')
        self.assertEqual(self.client.state.position, 45)
        self.assertEqual(self.client._passive_command_ack_messages, 1)
        self.assertEqual(self.client._passive_position_messages, 1)
        self.assertTrue(all(record.levelname == 'DEBUG' for record in captured.records))
        self.assertTrue(any('topic_kind=command_ack' in line for line in captured.output))
        self.assertTrue(any('topic_kind=position' in line for line in captured.output))
        self.assertEqual(self.mqtt.published, [])

    def test_invalid_position_still_warns_without_state_update(self):
        msg = types.SimpleNamespace(
            topic=self.client._topic_position,
            payload=b'not-a-position',
        )
        with self.assertLogs(api.__name__, level='DEBUG') as captured:
            self.client._on_message(self.mqtt, None, msg)
        self.assertEqual(self.client._passive_position_messages, 1)
        self.assertIsNone(self.client.state.position)
        self.assertTrue(any(
            record.levelname == 'WARNING'
            and 'Invalid Powertech position payload' in record.getMessage()
            for record in captured.records
        ))
        self.assertEqual(self.mqtt.published, [])

    def test_successful_reconnect_is_info_not_warning(self):
        with self.assertLogs(api.__name__, level='INFO') as captured:
            self.connect()
            self.connect()
        self.assertTrue(any(
            record.levelname == 'INFO'
            and 'Powertech MQTT reconnected' in record.getMessage()
            for record in captured.records
        ))
        self.assertFalse(any(record.levelname == 'WARNING' for record in captured.records))
        self.assertEqual(self.mqtt.published, [])

    def test_passive_validation_start_and_reconnect_attempt_are_debug(self):
        from unittest import mock

        self.mqtt.reconnect = lambda: 0
        with mock.patch.object(api.time, 'monotonic', side_effect=[100.0, 101.0, 102.0, 131.0]):
            with mock.patch.object(api.time, 'sleep', return_value=None):
                with self.assertLogs(api.__name__, level='DEBUG') as captured:
                    valid, _ = self.client.wait_for_shadow_capabilities(0.01)
        self.assertFalse(valid)
        self.assertTrue(any(
            record.levelname == 'DEBUG'
            and 'observation window started' in record.getMessage()
            for record in captured.records
        ))
        self.assertTrue(any(
            record.levelname == 'DEBUG'
            and 'reconnect attempt; attempt=' in record.getMessage()
            for record in captured.records
        ))
        self.assertTrue(any(
            record.levelname == 'WARNING'
            and 'shadow validation timed out' in record.getMessage()
            for record in captured.records
        ))
        self.assertEqual(self.client._manual_reconnect_attempts, 1)
        self.assertEqual(self.mqtt.published, [])

    def test_disconnect_remains_warning(self):
        with self.assertLogs(api.__name__, level='WARNING') as captured:
            self.client._on_disconnect(self.mqtt, None, None, 'normal', None)
        self.assertTrue(any(
            'Powertech MQTT disconnected' in record.getMessage()
            for record in captured.records
        ))
        self.assertEqual(self.mqtt.published, [])

    def test_non_response_subacks_do_not_trigger_get(self):
        self.connect()
        self.ack('/position')
        self.ack('/wbt01Tx')
        self.ack('update/accepted')
        self.assertEqual(self.shadow_requests(), [])

if __name__ == '__main__':
    unittest.main(verbosity=2)
