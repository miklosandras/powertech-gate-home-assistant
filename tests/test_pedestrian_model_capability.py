"""Verify account discovery and cover exposure without provisioning or MQTT."""

import importlib
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import patch

from test_position_feedback import cover, make_client

ROOT = Path(__file__).resolve().parents[1]


def load_backend():
    """Use the real backend and constants without loading Home Assistant."""
    name = "powertech_gate_capability_test"
    package = types.ModuleType(name)
    package.__path__ = [str(ROOT / "custom_components" / "powertech_gate")]
    with patch.dict(sys.modules, {name: package}):
        return importlib.import_module(f"{name}.backend")


class PedestrianCapabilityTests(unittest.IsolatedAsyncioTestCase):
    async def test_discovery_and_cover_exposure(self):
        backend = load_backend()
        expected = {"PS19001": True, "PS20088D": True, "UNKNOWN_TEST_MODEL": False}
        response = {"admin_devices": [
            {"uuid": f"test-{model}", "device_type": model, "endpoint": "test.invalid"}
            for model in expected
        ]}
        with patch.object(backend, "_request", return_value=response) as request:
            devices = backend.get_devices("synthetic-token")

        request.assert_called_once()
        self.assertEqual({device.device_type for device in devices}, set(expected))
        for device in devices:
            with self.subTest(model=device.device_type):
                supported = expected[device.device_type]
                self.assertEqual(device.pedestrian_supported, supported)
                self.assertEqual(device.experimental_model, not supported)
                client = make_client()
                client.device_type = device.device_type
                entry = types.SimpleNamespace(
                    entry_id="test",
                    data={"pedestrian_supported": device.pedestrian_supported},
                )
                hass = types.SimpleNamespace(data={"powertech_gate": {"test": client}})
                entities = []
                await cover.async_setup_entry(
                    hass, entry, lambda added, _update: entities.extend(added))
                self.assertEqual(
                    [type(entity) for entity in entities],
                    [cover.PowertechPW200Cover, cover.PowertechPW200PedestrianCover]
                    if supported else [cover.PowertechPW200Cover],
                )
                self.assertEqual(client._mqtt.published, [])
