"""Exercise whole-gateway closure independently of the access-mode covers."""

import asyncio
import json
from pathlib import Path
import types
import unittest
from unittest.mock import patch

from test_position_feedback import api, cover, load_entities, make_client, receive, sensor

binary_sensor = load_entities("binary_sensor")


class PhysicalGateClosedTests(unittest.TestCase):
    def setUp(self):
        self.client = make_client()
        self.client.device_type = "PS19001"
        self.client.state.uart_version = 1
        self.client.status_feedback_enabled = True
        self.client._connected.set()
        self.entity = binary_sensor.PowertechGateStateSensor(self.client)

    def status(self, text, value):
        receive(self.client, self.client._topic_cmd_tx, f"ACK STATUS:{text},{value}")

    def request_status(self):
        self.client._shadow_subscription_status["command_ack"] = True
        self.assertTrue(self.client.request_fresh_system_status())
        self.assertEqual(self.client._mqtt.published[-1], (
            self.client._topic_cmd_rx, "c=READ STATUS;src=test-source", 0))

    def test_captured_cycles_report_not_closed_regardless_of_access_mode(self):
        cycles = json.loads((Path(__file__).parent / "legacy_status_cycles.json").read_text())
        for cycle in cycles:
            self.setUp()
            for reply in cycle["replies"]:
                self.status(reply["status"], reply["position"])
                self.assertTrue(self.entity.available)
                self.assertEqual(self.entity.is_on, not reply["status"].endswith("CLOSED"))
            self.assertFalse(self.entity.is_on)
            self.assertEqual(self.client._mqtt.published, [])

    def test_unknown_mode_and_closing_zero_are_not_confirmed_closed(self):
        self.status("PED OPENING", 0)
        self.assertEqual(self.client.state.opening_mode, "unknown")
        self.assertTrue(self.entity.is_on)
        self.status("PED CLOSING", 0)
        self.assertTrue(self.entity.is_on)
        self.status("PED CLOSED", 0)
        self.assertFalse(self.entity.is_on)

    def test_ack_metadata_never_refreshes_independent_closure(self):
        full = cover.PowertechPW200Cover(self.client)
        pedestrian = cover.PowertechPW200PedestrianCover(self.client)
        with patch.object(api.time, "monotonic", return_value=100):
            receive(self.client, self.client._topic_cmd_tx,
                    "ACK STATUS:PED CLOSED,0;src=PRIVATE_ACK_METADATA")
        self.assertEqual(self.client.state.last_ack, "ACK STATUS:PED CLOSED,0")
        with patch.object(api.time, "monotonic", return_value=159):
            for value in ("ACK PED CLOSE", "ACK FULL CLOSE_INVALID", "PRIVATE_UNKNOWN_ACK"):
                receive(self.client, self.client._topic_cmd_tx, value)
                self.assertFalse(self.entity.is_on)
                self.assertEqual(self.client.state.feedback_updated_at, 100)
                for entity in (full, pedestrian):
                    self.assertNotIn("PRIVATE_", json.dumps(entity.extra_state_attributes))
            self.assertIsNone(self.client.state.last_ack)
        with patch.object(api.time, "monotonic", return_value=161):
            self.assertIsNone(self.entity.is_on)
        self.assertEqual(self.client._mqtt.published, [])

    def test_invalid_position_does_not_change_live_read_boundary_or_freshness(self):
        invalid = ("-1", "101", "+0", "-0", "0_0", "００", "0000", "0%%", "0 %")
        with patch.object(api.time, "monotonic", return_value=100):
            self.status("PED CLOSED", 0)
        before = self.client.state
        generation = self.client._live_position_generation
        with patch.object(api.time, "monotonic", return_value=159):
            for payload in invalid:
                receive(self.client, self.client._topic_position, payload)
                self.assertEqual(self.client.state, before)
                self.assertEqual(self.client._live_position_generation, generation)
                self.assertFalse(self.entity.is_on)
        with patch.object(api.time, "monotonic", return_value=161):
            self.assertIsNone(self.entity.is_on)
            receive(self.client, self.client._topic_position, "0%")
            self.assertIsNone(self.entity.is_on)
            self.assertEqual(self.client.state.position, 0)
        self.assertEqual(self.client._mqtt.published, [])

    def test_no_feedback_or_command_ack_does_not_confirm_closure(self):
        self.assertFalse(self.entity.available)
        self.assertIsNone(self.entity.is_on)
        receive(self.client, self.client._topic_cmd_tx, "ACK FULL CLOSE")
        self.assertIsNone(self.entity.is_on)

    def test_stale_closed_value_does_not_remain_confirmed(self):
        with patch.object(api.time, "monotonic", return_value=100):
            self.status("PED CLOSED", 0)
        with patch.object(api.time, "monotonic", return_value=160):
            self.assertFalse(self.entity.is_on)
        with patch.object(api.time, "monotonic", return_value=160.001):
            self.assertFalse(self.entity.available)
            self.assertIsNone(self.entity.is_on)

    def test_disconnect_does_not_retain_confirmed_closed(self):
        self.status("PED CLOSED", 0)
        self.client._connected.clear()
        self.assertFalse(self.entity.available)
        self.assertIsNone(self.entity.is_on)

    def reconnect(self):
        self.client._on_disconnect(self.client._mqtt, None, None, 0)
        self.client._on_connect(
            self.client._mqtt, None, None, types.SimpleNamespace(is_failure=False))

    def test_disconnected_feedback_does_not_confirm_physical_closure(self):
        self.status("PED CLOSED", 0)
        self.client._on_disconnect(self.client._mqtt, None, None, 0)
        self.assertFalse(self.client.live_feedback_available)
        self.assertIsNone(self.client.physical_gate_closed)
        full = cover.PowertechPW200Cover(self.client)
        self.assertIsNone(full.extra_state_attributes["physical_gate_closed"])

    def test_reconnect_requires_new_physical_feedback(self):
        for source in ("status", "position"):
            with self.subTest(source=source):
                self.setUp()
                full = cover.PowertechPW200Cover(self.client)
                ped = cover.PowertechPW200PedestrianCover(self.client)
                position = sensor.PowertechPositionSensor(self.client)
                with patch.object(api.time, "monotonic", return_value=100):
                    if source == "status":
                        self.status("PED CLOSED", 0)
                    else:
                        receive(self.client, self.client._topic_position, "0")
                    if source == "status":
                        self.assertFalse(self.entity.is_on)
                    else:
                        self.assertIsNone(self.entity.is_on)
                with patch.object(api.time, "monotonic", return_value=101):
                    self.reconnect()
                    self.assertTrue(self.client.is_connected)
                    self.assertFalse(self.entity.available)
                    self.assertIsNone(self.entity.is_on)
                    for entity in (full, ped, position):
                        self.assertFalse(entity.available)
                    self.assertIsNone(full.is_closed)
                    self.assertIsNone(ped.is_closed)
                    self.assertIsNone(position.native_value)
                    self.client._on_message(None, None, types.SimpleNamespace(
                        topic=self.client._topic_position, payload=b"0", retain=True))
                    self.client._on_message(None, None, types.SimpleNamespace(
                        topic=self.client._topic_cmd_tx,
                        payload=b"ACK STATUS:PED CLOSED,0", retain=True))
                    receive(self.client, self.client._topic_shadow_ok,
                            '{"state":{"reported":{"DEV STATUS":"00,00,10,00,00,00,00,00,00"}}}')
                    self.assertFalse(self.entity.available)
                    self.assertIsNone(full.extra_state_attributes["physical_gate_closed"])
                    receive(self.client, self.client._topic_position, "40")
                    self.assertTrue(self.entity.is_on)
                    self.request_status()
                    self.status("PED CLOSED", 0)
                    self.assertFalse(self.entity.is_on)
                self.assertEqual(len(self.client._mqtt.published), 1)

    def test_reconnect_does_not_reuse_previous_access_mode(self):
        self.status("PED OPENED", 98)
        self.assertEqual(self.client.state.opening_mode, "full")
        self.reconnect()
        receive(self.client, self.client._topic_position, "25")
        self.assertTrue(self.entity.is_on)
        self.assertEqual(self.client.state.opening_mode, "unknown")
        self.assertIsNone(cover.PowertechPW200Cover(self.client).is_closed)
        self.assertIsNone(cover.PowertechPW200PedestrianCover(self.client).is_closed)
        self.assertEqual(self.client._mqtt.published, [])

    def test_expired_access_mode_is_not_reused_by_ambiguous_status(self):
        for previous, previous_position, previous_mode in (
            ("PED OPENED", 98, "full"),
            ("SINGLE STOPPED", 25, "pedestrian"),
        ):
            for status in ("PED OPENING", "PED CLOSING", "PED STOPPED"):
                with self.subTest(previous=previous, status=status):
                    self.setUp()
                    full = cover.PowertechPW200Cover(self.client)
                    ped = cover.PowertechPW200PedestrianCover(self.client)
                    with patch.object(api.time, "monotonic", return_value=100):
                        self.status(previous, previous_position)
                        self.assertEqual(self.client.state.opening_mode, previous_mode)
                    with patch.object(api.time, "monotonic", return_value=161):
                        self.assertFalse(self.entity.available)
                        self.status(status, 25)
                        self.assertTrue(self.entity.is_on)
                        self.assertEqual(self.client.state.opening_mode, "unknown")
                        self.assertIsNone(full.is_closed)
                        self.assertIsNone(ped.is_closed)
                        self.status("SINGLE STOPPED", 25)
                        self.assertTrue(full.is_closed)
                        self.assertFalse(ped.is_closed)
                    self.assertEqual(self.client._mqtt.published, [])

    def test_expired_access_mode_is_not_reused_by_nonzero_position(self):
        for previous, previous_position in (("PED OPENED", 98), ("SINGLE STOPPED", 25)):
            with self.subTest(previous=previous):
                self.setUp()
                full = cover.PowertechPW200Cover(self.client)
                ped = cover.PowertechPW200PedestrianCover(self.client)
                with patch.object(api.time, "monotonic", return_value=100):
                    self.status(previous, previous_position)
                with patch.object(api.time, "monotonic", return_value=161):
                    self.assertIsNone(self.entity.is_on)
                    receive(self.client, self.client._topic_position, "40")
                    self.assertTrue(self.entity.is_on)
                    self.assertEqual(self.client.state.opening_mode, "unknown")
                    self.assertIsNone(full.is_closed)
                    self.assertIsNone(ped.is_closed)
                    self.request_status()
                    self.status("PED OPENED", 98)
                    self.assertFalse(full.is_closed)
                    self.assertTrue(ped.is_closed)
                self.assertEqual(len(self.client._mqtt.published), 1)

    def test_fresh_access_mode_is_preserved_during_known_cycle(self):
        with patch.object(api.time, "monotonic", return_value=100):
            self.status("SINGLE STOPPED", 25)
        with patch.object(api.time, "monotonic", return_value=160):
            self.status("PED CLOSING", 15)
            self.assertEqual(self.client.state.opening_mode, "pedestrian")
            receive(self.client, self.client._topic_position, "10")
            self.assertEqual(self.client.state.opening_mode, "pedestrian")
            self.assertTrue(self.entity.is_on)
            self.request_status()
            self.status("PED CLOSED", 0)
            self.assertFalse(self.entity.is_on)
        self.assertEqual(len(self.client._mqtt.published), 1)

    def test_bad_retained_and_shadow_updates_cannot_confirm_closure(self):
        self.status("SINGLE STOPPED", 25)
        for payload in ("ACK STATUS:PED CLOSED,101", "ACK FULL CLOSE"):
            receive(self.client, self.client._topic_cmd_tx, payload)
        self.client._on_message(None, None, types.SimpleNamespace(
            topic=self.client._topic_cmd_tx, payload=b"ACK STATUS:PED CLOSED,0", retain=True))
        receive(self.client, self.client._topic_shadow_ok,
                '{"state":{"reported":{"DEV STATUS":"00,00,10,00,00,00,00,00,00"}}}')
        self.assertTrue(self.entity.is_on)

    def test_fresh_position_event_requires_closed_status_at_zero(self):
        receive(self.client, self.client._topic_position, "40")
        self.assertTrue(self.entity.is_on)
        receive(self.client, self.client._topic_position, "0")
        self.assertIsNone(self.entity.is_on)
        self.assertIsNone(self.client.physical_gate_closed)
        self.request_status()
        self.status("PED CLOSED", 0)
        self.assertFalse(self.entity.is_on)

    def test_zero_position_cannot_override_nonclosed_status(self):
        for status, position in (("PED OPENING", 0), ("PED CLOSING", 0),
                                 ("PED STOPPED", 0), ("SINGLE STOPPED", 25),
                                 ("PED OPENED", 98)):
            with self.subTest(status=status):
                self.setUp()
                full = cover.PowertechPW200Cover(self.client)
                ped = cover.PowertechPW200PedestrianCover(self.client)
                self.status(status, position)
                self.assertTrue(self.entity.is_on)
                # Repeated zero events cannot establish closure even after
                # the first event has cleared the previous direction.
                for _ in range(2):
                    receive(self.client, self.client._topic_position, "0")
                    self.assertIsNone(self.entity.is_on)
                    self.assertIsNone(full.is_closed)
                    self.assertIsNone(ped.is_closed)
                    self.assertIsNone(full.extra_state_attributes["physical_gate_closed"])
                    self.assertEqual(full.extra_state_attributes["physical_gate_state"], "unknown")
                self.request_status()
                self.status(status, position)
                self.assertTrue(self.entity.is_on)
                self.status("PED CLOSED", 0)
                self.assertFalse(self.entity.is_on)
                self.assertTrue(full.is_closed)
                self.assertTrue(ped.is_closed)
                self.assertEqual(len(self.client._mqtt.published), 1)

    def test_zero_position_without_status_or_after_reconnect_is_unknown(self):
        for reconnect in (False, True):
            with self.subTest(reconnect=reconnect):
                self.setUp()
                if reconnect:
                    self.status("PED CLOSED", 0)
                    self.reconnect()
                receive(self.client, self.client._topic_position, "0")
                self.assertIsNone(self.entity.is_on)
                self.assertIsNone(self.client.physical_gate_closed)
                self.assertTrue(self.entity.available)
                self.request_status()
                self.status("PED CLOSED", 0)
                self.assertFalse(self.entity.is_on)

    def test_consistent_zero_preserves_but_does_not_extend_closed_status(self):
        with patch.object(api.time, "monotonic", return_value=100):
            self.status("PED CLOSED", 1)
        with patch.object(api.time, "monotonic", return_value=159):
            receive(self.client, self.client._topic_position, "0")
            self.assertFalse(self.entity.is_on)
            self.assertEqual(self.client.state.feedback_updated_at, 100)
            self.assertEqual(self.client.state.position, 0)
        with patch.object(api.time, "monotonic", return_value=161):
            self.assertIsNone(self.entity.is_on)
            receive(self.client, self.client._topic_position, "0")
            self.assertIsNone(self.entity.is_on)
            self.request_status()
            self.status("PED CLOSED", 0)
            self.assertFalse(self.entity.is_on)

    def test_nonzero_after_closed_status_invalidates_closure(self):
        self.status("PED CLOSED", 0)
        self.assertFalse(self.entity.is_on)
        receive(self.client, self.client._topic_position, "40")
        self.assertTrue(self.entity.is_on)
        receive(self.client, self.client._topic_position, "0")
        self.assertIsNone(self.entity.is_on)
        self.request_status()
        self.status("PED CLOSED", 0)
        self.assertFalse(self.entity.is_on)

    def test_late_status_before_new_read_does_not_override_new_position(self):
        self.client._shadow_subscription_status["command_ack"] = True
        self.assertTrue(self.client.request_fresh_system_status())
        self.status("PED CLOSING", 20)
        receive(self.client, self.client._topic_position, "40")
        before = self.client.state.feedback_updated_at
        for status in ("PED CLOSING", "PED STOPPED", "PED CLOSED"):
            self.status(status, 0)
            self.assertTrue(self.entity.is_on)
            self.assertEqual(self.client.state.position, 40)
            self.assertEqual(self.client.state.gate_state, "unknown")
            self.assertEqual(self.client.state.feedback_updated_at, before)
        self.assertTrue(self.client.request_fresh_system_status())
        self.status("PED OPENING", 55)
        self.assertTrue(self.entity.is_on)
        self.assertEqual(self.client.state.gate_state, "opening")
        receive(self.client, self.client._topic_position, "0")
        self.status("PED CLOSED", 0)
        self.assertIsNone(self.entity.is_on)
        self.assertTrue(self.client.request_fresh_system_status())
        self.status("PED CLOSED", 0)
        self.assertFalse(self.entity.is_on)
        self.assertTrue(all(payload == "c=READ STATUS;src=test-source"
                            for _, payload, _ in self.client._mqtt.published))

    def test_disconnected_late_feedback_cannot_reappear_on_reconnect(self):
        self.status("PED CLOSED", 0)
        self.client._on_disconnect(self.client._mqtt, None, None, 0)
        self.status("PED CLOSED", 0)
        receive(self.client, self.client._topic_position, "0")
        self.client._on_connect(
            self.client._mqtt, None, None, types.SimpleNamespace(is_failure=False))
        self.assertFalse(self.entity.available)
        self.assertIsNone(self.entity.is_on)
        self.status("PED CLOSED", 0)
        self.assertIsNone(self.entity.is_on)
        self.client._shadow_subscription_status["command_ack"] = True
        self.assertTrue(self.client.request_fresh_system_status())
        self.status("PED CLOSED", 0)
        self.assertFalse(self.entity.is_on)

    def test_duplicate_closed_reply_never_confirms_or_refreshes(self):
        self.status("PED OPENING", 20)
        generation = self.client.system_status_generation
        self.client._on_message(None, None, types.SimpleNamespace(
            topic=self.client._topic_cmd_tx, payload=b"ACK STATUS:PED CLOSED,0",
            retain=False, dup=True))
        self.assertTrue(self.entity.is_on)
        self.assertEqual(self.client.system_status_generation, generation)
        with patch.object(api.time, "monotonic", return_value=100):
            self.status("PED CLOSED", 0)
        with patch.object(api.time, "monotonic", return_value=159):
            self.client._on_message(None, None, types.SimpleNamespace(
                topic=self.client._topic_cmd_tx, payload=b"ACK STATUS:PED CLOSED,0",
                retain=False, dup=True))
            self.client._on_message(None, None, types.SimpleNamespace(
                topic=self.client._topic_cmd_tx, payload=b"ACK STATUS:CLOSED,0",
                retain=False, dup=True))
            self.client._on_message(None, None, types.SimpleNamespace(
                topic=self.client._topic_position, payload=b"0", retain=False, dup=True))
            self.assertFalse(self.entity.is_on)
            self.assertEqual(self.client.state.feedback_updated_at, 100)
        with patch.object(api.time, "monotonic", return_value=161):
            self.assertIsNone(self.entity.is_on)

    def test_duplicate_adverse_feedback_revokes_confirmed_closure(self):
        for topic, payload in ((self.client._topic_cmd_tx, b"ACK STATUS:PED OPENING,10"),
                               (self.client._topic_position, b"20")):
            with self.subTest(topic=topic):
                self.setUp()
                self.status("PED CLOSED", 0)
                self.assertFalse(self.entity.is_on)
                self.client._on_message(None, None, types.SimpleNamespace(
                    topic=topic, payload=payload, retain=False, dup=True))
                self.assertIsNone(self.entity.is_on)
        self.assertEqual(self.client._mqtt.published, [])

    def test_failed_read_cannot_advance_observation_boundary(self):
        self.status("PED OPENING", 20)
        receive(self.client, self.client._topic_position, "40")
        self.client._shadow_subscription_status["command_ack"] = True
        self.client._mqtt.publish_rc = 1
        self.assertFalse(self.client.request_fresh_system_status())
        self.status("PED CLOSED", 0)
        self.assertTrue(self.entity.is_on)
        self.assertEqual(self.client.state.position, 40)
        self.client._mqtt.publish_rc = 0
        self.request_status()
        self.status("PED CLOSED", 0)
        self.assertFalse(self.entity.is_on)

    def test_position_received_during_publish_keeps_boundary_invalid(self):
        self.client._shadow_subscription_status["command_ack"] = True
        publish = self.client._mqtt.publish

        def publish_with_position(*args, **kwargs):
            receive(self.client, self.client._topic_position, "40")
            return publish(*args, **kwargs)

        with patch.object(self.client._mqtt, "publish", side_effect=publish_with_position):
            self.request_status()
        self.status("PED CLOSED", 0)
        self.assertTrue(self.entity.is_on)
        self.assertEqual(self.client.state.position, 40)
        self.request_status()
        self.status("PED CLOSED", 0)
        self.assertFalse(self.entity.is_on)


    def test_immediate_status_is_committed_only_after_successful_publish(self):
        for outcome in ("success", "failure", "exception"):
            with self.subTest(outcome=outcome):
                self.setUp()
                receive(self.client, self.client._topic_position, "0")
                self.client._shadow_subscription_status["command_ack"] = True
                self.client._mqtt.publish_rc = int(outcome == "failure")
                publish = self.client._mqtt.publish
                before = self.client.system_status_generation

                def immediate(*args, **kwargs):
                    self.status("PED CLOSED", 0)
                    self.assertIsNone(self.entity.is_on)
                    if outcome == "exception":
                        raise OSError("synthetic publish failure")
                    return publish(*args, **kwargs)

                with patch.object(self.client._mqtt, "publish", side_effect=immediate):
                    if outcome == "exception":
                        with self.assertRaises(OSError):
                            self.client.request_fresh_system_status()
                    else:
                        self.assertEqual(self.client.request_fresh_system_status(), outcome == "success")
                self.assertEqual(self.client.system_status_generation, before + 1)
                if outcome == "success":
                    self.assertIs(self.entity.is_on, False)
                else:
                    self.assertIsNone(self.entity.is_on)
                    self.status("PED CLOSED", 0)
                    self.assertIsNone(self.entity.is_on)
                self.client._mqtt.publish_rc = 0
                self.request_status()
                self.status("PED CLOSED", 0)
                self.assertIs(self.entity.is_on, False)

    def test_immediate_status_cannot_survive_intervening_observation(self):
        for change in ("position", "disconnect", "invalid_metadata", "duplicate"):
            with self.subTest(change=change):
                self.setUp()
                receive(self.client, self.client._topic_position, "0")
                self.client._shadow_subscription_status["command_ack"] = True
                publish = self.client._mqtt.publish

                def immediate(*args, **kwargs):
                    self.client._on_message(None, None, types.SimpleNamespace(
                        topic=self.client._topic_cmd_tx, payload=b"ACK STATUS:PED CLOSED,0",
                        retain=False, dup=change == "duplicate",
                    ))
                    if change == "position":
                        receive(self.client, self.client._topic_position, "40")
                    elif change == "disconnect":
                        self.reconnect()
                    elif change == "invalid_metadata":
                        receive(self.client, self.client._topic_shadow_ok,
                                json.dumps({"state": {"reported": {"UART VER": None}}}))
                    return publish(*args, **kwargs)

                with patch.object(self.client._mqtt, "publish", side_effect=immediate):
                    self.assertTrue(self.client.request_fresh_system_status())
                self.assertIsNot(self.entity.is_on, False)
                if change == "position":
                    self.assertEqual(self.client.state.position, 40)
                    self.assertTrue(self.entity.is_on)

    def test_uncorrelated_adverse_status_revokes_confirmed_closure(self):
        self.status("PED CLOSED", 0)
        receive(self.client, self.client._topic_position, "0")
        self.assertFalse(self.entity.is_on)
        self.status("PED OPENING", 30)
        self.assertIsNone(self.entity.is_on)
        self.assertEqual(self.client.state.gate_state, "unknown")
        self.assertEqual(self.client._mqtt.published, [])

    def test_unsupported_model_or_uart_unavailable(self):
        self.status("PED CLOSED", 0)
        self.client.state.uart_version = 2
        self.assertFalse(self.entity.available)
        self.assertIsNone(self.entity.is_on)
        self.client.state.uart_version = 1
        self.client.device_type = "PS20088D"
        self.assertFalse(self.entity.available)

    def test_metadata_scope_change_invalidates_previous_physical_feedback(self):
        for unsupported in ({"UART VER": 2}, {"DEV INFO": "P190,PS20088D,V02"}):
            with self.subTest(unsupported=unsupported):
                self.setUp()
                full = cover.PowertechPW200Cover(self.client)
                ped = cover.PowertechPW200PedestrianCover(self.client)
                def shadow(reported):
                    receive(self.client, self.client._topic_shadow_ok,
                            json.dumps({"state": {"reported": reported}}))

                self.status("PED CLOSED", 0)
                self.assertFalse(self.entity.is_on)
                shadow(unsupported)
                self.assertFalse(self.entity.available)
                # Neither status replies nor position events in the unsupported
                # scope can confirm closure when the supported scope returns.
                self.status("PED CLOSED", 0)
                receive(self.client, self.client._topic_position, "0")
                shadow({"UART VER": 1, "DEV INFO": "P190,PS19001,V02"})
                self.assertFalse(self.entity.available)
                self.assertIsNone(self.entity.is_on)
                self.assertIsNone(full.is_closed)
                self.assertIsNone(ped.is_closed)
                self.assertIsNone(self.client.state.feedback_updated_at)

                self.request_status()
                self.status("PED OPENING", 25)
                self.assertTrue(self.entity.available)
                self.assertTrue(self.entity.is_on)
                self.assertEqual(self.client.state.opening_mode, "unknown")
                self.status("PED CLOSED", 0)
                self.assertFalse(self.entity.is_on)
                self.assertEqual(len(self.client._mqtt.published), 1)

    def shadow(self, reported):
        receive(self.client, self.client._topic_shadow_ok,
                json.dumps({"state": {"reported": reported}}))

    def assert_invalid_metadata_unavailable(self):
        full = cover.PowertechPW200Cover(self.client)
        ped = cover.PowertechPW200PedestrianCover(self.client)
        position = sensor.PowertechPositionSensor(self.client)
        self.assertFalse(self.client.uses_access_mode_feedback)
        self.assertIsNone(self.client.physical_gate_closed)
        for entity in (full, ped, position, self.entity):
            self.assertFalse(entity.available)
        self.assertIsNone(full.is_closed)
        self.assertIsNone(ped.is_closed)
        self.assertIsNone(position.native_value)
        self.assertIsNone(self.entity.is_on)
        self.assertIsNone(self.client.state.feedback_updated_at)
        self.client._shadow_subscription_status["command_ack"] = True
        self.assertFalse(self.client.request_fresh_system_status())

    def test_explicit_invalid_uart_cannot_qualify_as_valid_feedback(self):
        for value in (True, False, 1.0, "1", -1, 256, None, [], {"private": "PRIVATE_UART"}):
            with self.subTest(value=value):
                self.setUp()
                self.shadow({"DEV INFO": "P190,PS19001,V02"})
                self.status("PED CLOSED", 0)
                self.assertFalse(self.entity.is_on)
                with self.assertLogs(api.__name__, level="DEBUG") as captured:
                    self.shadow({"UART VER": value, "DEV STATUS": "00,00,00,00"})
                self.assert_invalid_metadata_unavailable()
                self.assertIsNone(self.client.state.uart_version)
                self.assertFalse(self.client._shadow_capabilities()["uart_version"])
                self.assertTrue(any(record.levelname == "WARNING" for record in captured.records))
                self.assertNotIn("PRIVATE_", " ".join(captured.output))
                self.status("PED CLOSED", 0)
                receive(self.client, self.client._topic_cmd_tx, "ACK FULL CLOSE")
                receive(self.client, self.client._topic_position, "0")
                self.shadow({"DEV STATUS": "00,00,00,00"})
                self.assert_invalid_metadata_unavailable()
                self.assertEqual(self.client._mqtt.published, [])
                self.shadow({"UART VER": 1})
                self.assertTrue(self.client.uses_access_mode_feedback)
                self.assertIsNone(self.entity.is_on)
                self.status("PED CLOSED", 0)
                self.assertIsNone(self.entity.is_on)
                self.request_status()
                self.status("PED CLOSED", 0)
                self.assertFalse(self.entity.is_on)
                self.assertEqual(len(self.client._mqtt.published), 1)

    def test_invalid_device_info_never_falls_back_to_configured_model(self):
        for value in ([], {}, True, 123, None, "", " , , ", ["PRIVATE_MODEL"]):
            with self.subTest(value=value):
                self.setUp()
                self.shadow({"DEV INFO": "P190,PS19001,V02"})
                self.status("PED CLOSED", 0)
                self.assertFalse(self.entity.is_on)
                with self.assertLogs(api.__name__, level="DEBUG") as captured:
                    self.shadow({"DEV INFO": value})
                self.assert_invalid_metadata_unavailable()
                self.assertIsNone(self.client.state.device_info)
                self.assertNotEqual(self.client.display_model, "PS19001")
                self.assertFalse(self.client.uses_position_feedback)
                self.assertFalse(self.client._shadow_capabilities()["dev_info"])
                self.assertTrue(any(record.levelname == "WARNING" for record in captured.records))
                self.assertNotIn("PRIVATE_", " ".join(captured.output))
                receive(self.client, self.client._topic_cmd_tx, "ACK PED CLOSE")
                receive(self.client, self.client._topic_position, "0")
                self.shadow({"DEV STATUS": "00,00,00,00"})
                self.assert_invalid_metadata_unavailable()
                self.shadow({"DEV INFO": "P190,PS19001,V02"})
                self.assertTrue(self.client.uses_access_mode_feedback)
                self.status("PED CLOSED", 0)
                self.assertIsNone(self.entity.is_on)
                self.request_status()
                self.status("PED CLOSED", 0)
                self.assertFalse(self.entity.is_on)

    def test_malformed_shadow_does_not_create_or_refresh_physical_closure(self):
        self.shadow({"DEV INFO": "P190,PS19001,V02", "UART VER": 1})
        self.shadow({"DEV STATUS": "00,00,100,00"})
        self.assertIsNone(self.entity.is_on)
        self.assertIsNone(self.client.state.raw_status)
        self.assertIsNone(self.client.state.position)
        with patch.object(api.time, "monotonic", return_value=100):
            self.status("PED CLOSED", 0)
        with patch.object(api.time, "monotonic", return_value=159):
            self.shadow({"DEV STATUS": "PRIVATE_INVALID_STATUS"})
            self.assertIsNone(self.client.state.raw_status)
            self.assertFalse(self.entity.is_on)
            self.assertEqual(self.client.state.feedback_updated_at, 100)
        with patch.object(api.time, "monotonic", return_value=161):
            self.shadow({"DEV STATUS": "00,00,00,00"})
            self.assertIsNone(self.entity.is_on)
        self.assertEqual(self.client._mqtt.published, [])

    def test_metadata_invalidation_during_read_needs_another_read(self):
        self.shadow({"DEV INFO": "P190,PS19001,V02", "UART VER": 1})
        self.status("PED CLOSED", 0)
        self.assertFalse(self.entity.is_on)
        publish = self.client._mqtt.publish

        def publish_with_bad_metadata(*args, **kwargs):
            self.shadow({"UART VER": True})
            self.shadow({"UART VER": 1})
            return publish(*args, **kwargs)

        with patch.object(self.client._mqtt, "publish", side_effect=publish_with_bad_metadata):
            with self.assertLogs(api.__name__, level="WARNING"):
                self.request_status()
        self.status("PED CLOSED", 0)
        self.assertIsNone(self.entity.is_on)
        self.request_status()
        self.status("PED CLOSED", 0)
        self.assertFalse(self.entity.is_on)
        self.assertEqual(len(self.client._mqtt.published), 2)

    def test_metadata_fields_recover_independently_and_need_new_validation(self):
        self.shadow({"DEV INFO": "P190,PS19001,V02",
                     "UART VER": 1, "DEV STATUS": "00,00,00,80"})
        self.assertTrue(self.client.wait_for_shadow_capabilities(0.01)[0])
        with self.assertLogs(api.__name__, level="DEBUG"):
            self.shadow({"DEV INFO": None, "UART VER": True})
        self.assert_invalid_metadata_unavailable()
        self.shadow({"DEV INFO": "P190,PS19001,V02"})
        self.assert_invalid_metadata_unavailable()
        self.shadow({"UART VER": 1})
        self.assertTrue(self.client.uses_access_mode_feedback)
        self.assertIsNone(self.client.state.raw_status)
        with patch.object(api.time, "monotonic", side_effect=[100.0, 101.0, 102.0, 131.0]):
            with patch.object(api.time, "sleep"), self.assertLogs(api.__name__, level="WARNING"):
                valid, capabilities = self.client.wait_for_shadow_capabilities(0.01)
        self.assertFalse(valid)
        self.assertFalse(capabilities["dev_status"])
        self.assertEqual(self.client._mqtt.published, [])
        self.shadow({"DEV STATUS": "00,00,00,80"})
        self.assertTrue(self.client.wait_for_shadow_capabilities(0.01)[0])
        self.assertIsNone(self.entity.is_on)

    def test_discovery_waits_for_validated_metadata_and_adds_only_once(self):
        listeners, removals, entities = [], [], []
        self.client.add_listener = lambda listener: (listeners.append(listener) or (lambda: listeners.remove(listener)))
        entry = types.SimpleNamespace(entry_id="test", state="loaded", async_on_unload=removals.append)
        hass = types.SimpleNamespace(data={"powertech_gate": {"test": self.client}})
        self.client.state.uart_version = None
        asyncio.run(binary_sensor.async_setup_entry(hass, entry, entities.extend))
        self.assertEqual(entities, [])
        self.client.state.uart_version = 1
        listeners[0]()
        listeners[0]()
        self.assertEqual(len(entities), 1)
        self.assertEqual(entities[0]._attr_unique_id, "test-thing_physical_gate_closed")
        removals[0]()
        self.assertEqual(listeners, [])

    def test_opening_class_and_name_match_inverted_state(self):
        self.assertEqual(self.entity._attr_device_class, "opening")
        self.assertEqual(self.entity._attr_translation_key, "gate_state")
        self.assertEqual(self.entity._attr_unique_id, "test-thing_physical_gate_closed")

    def test_other_model_has_no_entity(self):
        self.client.device_type = "PS20088D"
        self.client.add_listener = lambda listener: lambda: None
        entry = types.SimpleNamespace(entry_id="test", state="loaded", async_on_unload=lambda fn: None)
        hass = types.SimpleNamespace(data={"powertech_gate": {"test": self.client}})
        entities = []
        asyncio.run(binary_sensor.async_setup_entry(hass, entry, entities.extend))
        self.assertEqual(entities, [])


if __name__ == "__main__":
    unittest.main()
