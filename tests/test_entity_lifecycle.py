"""Offline lifecycle tests with a deferred event-loop callback queue."""

import json
import types
import unittest

from test_position_feedback import load_entities, make_client, receive


class QueuedLoop:
    """Run queued callbacks only when explicitly drained."""

    def __init__(self):
        self.callbacks = []

    def call_soon_threadsafe(self, fn, *args):
        self.callbacks.append((fn, args))

    def drain(self):
        while self.callbacks:
            fn, args = self.callbacks.pop(0)
            fn(*args)


class EntityStandIn:
    """Minimal HA lifecycle contract: removal cancels subscriptions."""

    async def async_added_to_hass(self):
        self.removed = False
        self.removers = []
        self.writes = []

    def async_on_remove(self, remove):
        self.removers.append(remove)

    def async_write_ha_state(self):
        if self.removed:
            raise AssertionError("Removed entity must not write a state")
        self.writes.append((
            self.available, getattr(self, "is_on", None),
            getattr(self, "is_closed", None), getattr(self, "native_value", None),
        ))

    async def async_remove(self):
        self.removed = True
        for remove in self.removers:
            remove()


cover = load_entities("cover", EntityStandIn)
sensor = load_entities("sensor", EntityStandIn)
binary_sensor = load_entities("binary_sensor", EntityStandIn)


class EntityLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.client = make_client()
        self.client.device_type = "PS19001"
        self.client.status_feedback_enabled = True
        self.client._connected.set()
        self.loop = QueuedLoop()
        self.client._event_loop = self.loop

    def status(self, text, position):
        receive(self.client, self.client._topic_cmd_tx,
                f"ACK STATUS:{text},{position}")

    def shadow(self, uart):
        receive(self.client, self.client._topic_shadow_ok,
                json.dumps({"state": {"reported": {"UART VER": uart}}}))

    async def start_discovery(self, state="setup_in_progress"):
        removers, entities = [], []
        entry = types.SimpleNamespace(entry_id="entry", state=state,
                                      async_on_unload=removers.append)
        hass = types.SimpleNamespace(data={"powertech_gate": {"entry": self.client}})
        await binary_sensor.async_setup_entry(hass, entry, entities.extend)
        return entry, removers, entities

    async def test_queued_updates_do_not_write_removed_entities(self):
        self.client.state.uart_version = 1
        instances = [
            cover.PowertechPW200Cover(self.client),
            cover.PowertechPW200PedestrianCover(self.client),
            sensor.PowertechPositionSensor(self.client),
            sensor.PowertechPW200IPAddressSensor(self.client),
            sensor.PowertechPW200MacAddressSensor(self.client),
            binary_sensor.PowertechGateStateSensor(self.client),
        ]
        for entity in instances:
            await entity.async_added_to_hass()
        self.status("PED CLOSED", 0)
        self.assertEqual(len(self.loop.callbacks), len(instances))
        for entity in instances:
            await entity.async_remove()
        self.assertFalse(self.client._listeners)

        self.loop.drain()
        self.assertTrue(all(not entity.writes for entity in instances))
        self.assertEqual(self.client._mqtt.published, [])

    async def test_removed_registration_not_revived_by_registering_same_callback(self):
        updates = []

        def listener():
            updates.append("update")

        remove = self.client.add_listener(listener)
        self.client._notify()
        remove()
        remove_again = self.client.add_listener(listener)
        self.loop.drain()
        self.assertEqual(updates, [])
        self.client._notify()
        self.loop.drain()
        self.assertEqual(updates, ["update"])
        remove_again()

    async def test_queued_discovery_does_not_add_after_unsubscribe(self):
        entry, removers, entities = await self.start_discovery("loaded")
        self.shadow(1)
        self.assertTrue(self.loop.callbacks)
        removers[0]()
        self.loop.drain()
        self.assertEqual(entities, [])
        self.assertEqual(self.client._mqtt.published, [])

    async def test_discovery_does_not_add_while_entry_is_unloading(self):
        entry, removers, entities = await self.start_discovery("loaded")
        self.shadow(1)
        entry.state = "unload_in_progress"
        self.loop.drain()
        self.assertEqual(entities, [])
        removers[0]()
        self.assertFalse(self.client._listeners)

    async def test_supported_metadata_adds_once_during_setup(self):
        self.client.state.uart_version = 1
        entry, removers, entities = await self.start_discovery()
        self.assertEqual(len(entities), 1)
        self.shadow(1)
        self.loop.drain()
        self.assertEqual(len(entities), 1)
        removers[0]()

    async def test_late_metadata_adds_once_and_entities_follow_updates(self):
        entry, removers, discovered = await self.start_discovery()
        self.assertEqual(discovered, [])
        entry.state = "loaded"
        self.shadow(1)
        self.shadow(1)
        self.loop.drain()
        self.assertEqual(len(discovered), 1)

        gate_state = discovered[0]
        full = cover.PowertechPW200Cover(self.client)
        pedestrian = cover.PowertechPW200PedestrianCover(self.client)
        position = sensor.PowertechPositionSensor(self.client)
        instances = [gate_state, full, pedestrian, position]
        for entity in instances:
            await entity.async_added_to_hass()

        self.status("SINGLE STOPPED", 25)
        self.loop.drain()
        self.assertEqual(gate_state.writes[-1], (True, True, None, None))
        self.assertEqual(full.writes[-1], (True, None, True, None))
        self.assertEqual(pedestrian.writes[-1], (True, None, False, None))
        self.assertEqual(position.writes[-1], (True, None, None, 25))

        self.status("PED CLOSED", 0)
        self.loop.drain()
        self.assertEqual(gate_state.writes[-1], (True, False, None, None))
        self.assertEqual(full.writes[-1], (True, None, True, None))
        self.assertEqual(pedestrian.writes[-1], (True, None, True, None))
        self.assertEqual(position.writes[-1], (True, None, None, 0))

        self.client._on_disconnect(None, None, None, 0)
        self.loop.drain()
        for entity in instances:
            self.assertEqual(entity.writes[-1], (False, None, None, None))
            await entity.async_remove()
        # The config-entry callback survives the individual entities, not unload.
        removers[0]()
        self.assertFalse(self.client._listeners)
        self.assertEqual(self.client._mqtt.published, [])
