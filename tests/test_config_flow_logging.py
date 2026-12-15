"""Offline regression for candidate-validation logging without HA or MQTT."""

import ast
import hashlib
import logging
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

FLOW = Path(__file__).resolve().parents[1] / "custom_components/powertech_gate/config_flow.py"


class ConfigFlowLoggingTests(unittest.IsolatedAsyncioTestCase):
    async def validate(self, candidate, logger):
        tree = ast.parse(FLOW.read_text(encoding="utf-8"))
        fingerprint = next(node for node in tree.body if isinstance(node, ast.FunctionDef)
                           and node.name == "_device_fingerprint")
        flow = next(node for node in tree.body if isinstance(node, ast.ClassDef)
                    and node.name == "PowertechPW200ConfigFlow")
        validate = next(node for node in flow.body if isinstance(node, ast.AsyncFunctionDef)
                        and node.name == "_async_validate_candidate")

        async def executor(function, *args):
            return function(*args)

        namespace = {
            "hashlib": hashlib, "_LOGGER": logger,
            "PW200Client": Mock(return_value=candidate), "DEFAULT_SOURCE_ID": "test-source",
        }
        module = ast.Module(body=[fingerprint, validate], type_ignores=[])
        exec(compile(ast.fix_missing_locations(module), str(FLOW), "exec"), namespace)
        thing = "PRIVATE_IDENTIFIER_FOR_TEST"
        with self.assertLogs(logger, level="DEBUG") as captured:
            result = await namespace["_async_validate_candidate"](
                SimpleNamespace(hass=SimpleNamespace(async_add_executor_job=executor, loop=None)),
                endpoint="test.invalid", thing_id=thing, cert_path="synthetic-cert.pem",
                key_path="synthetic-key.pem", device_label="Synthetic gate", device_type="PS19001",
            )
        return result, "\n".join(captured.output), thing

    async def test_candidate_validation_logs_fingerprint_not_identifier(self):
        capabilities = {"dev_info": True, "dev_status": True, "pin_verification": True,
                        "pin_invalid": False}
        candidate = Mock(decoded_pin="987654")
        candidate.wait_for_shadow_capabilities.return_value = (True, capabilities)
        candidate.shadow_validation_result.return_value = (True, capabilities, candidate.decoded_pin)
        logger = logging.getLogger("candidate_validation_test")
        result, output, thing = await self.validate(candidate, logger)
        self.assertEqual(result, (True, capabilities, "987654"))
        candidate.start.assert_called_once_with()
        candidate.wait_for_shadow_capabilities.assert_called_once_with(12.0)
        candidate.stop.assert_called_once_with()
        self.assertNotIn(thing[:8], output)
        self.assertIn(hashlib.sha256(thing.encode()).hexdigest()[:10], output)
        self.assertNotIn(candidate.decoded_pin, output)

    async def test_candidate_validation_rechecks_pin_after_wait(self):
        candidate = Mock(decoded_pin=None)
        previous = {"dev_info": True, "dev_status": True, "pin_verification": True,
                    "pin_invalid": False}
        latest = {**previous, "pin_verification": False, "pin_invalid": True}
        candidate.wait_for_shadow_capabilities.return_value = (True, previous)
        candidate.shadow_validation_result.return_value = (False, latest, None)
        result, output, _ = await self.validate(
            candidate, logging.getLogger("candidate_pin_observation_test")
        )
        self.assertEqual(result, (False, latest, None))
        self.assertIn("valid=False", output)
        candidate.stop.assert_called_once_with()

    async def test_candidate_pin_observation_includes_updates_during_stop(self):
        candidate = Mock(decoded_pin="987654")
        previous = {"dev_info": True, "dev_status": True, "pin_verification": True,
                    "pin_invalid": False}
        latest = {**previous, "pin_verification": False, "pin_invalid": True}
        candidate.wait_for_shadow_capabilities.return_value = (True, previous)
        candidate.shadow_validation_result.return_value = (True, previous, candidate.decoded_pin)

        def stop():
            candidate.decoded_pin = None
            candidate.shadow_validation_result.return_value = (False, latest, None)

        candidate.stop.side_effect = stop
        result, _, _ = await self.validate(
            candidate, logging.getLogger("candidate_pin_observation_test")
        )
        self.assertEqual(result, (False, latest, None))
        candidate.stop.assert_called_once_with()

    async def test_candidate_timeout_cannot_be_upgraded_by_late_pin(self):
        candidate = Mock(decoded_pin="987654")
        previous = {"dev_info": True, "dev_status": True, "pin_verification": False,
                    "pin_invalid": True}
        latest = {**previous, "pin_verification": True, "pin_invalid": False}
        candidate.wait_for_shadow_capabilities.return_value = (False, previous)
        candidate.shadow_validation_result.return_value = (True, latest, candidate.decoded_pin)
        result, output, _ = await self.validate(
            candidate, logging.getLogger("candidate_pin_observation_test")
        )
        self.assertEqual(result, (False, latest, "987654"))
        self.assertNotIn("987654", output)
