"""Runtime setup and cleanup errors must not expose secrets or change retry semantics."""

import ssl
import traceback
import unittest
from unittest.mock import Mock

from test_init_background_tasks import FakeClient, FakeEntry, FakeHass, _load_integration


PRIVATE_DETAIL = "SYNTHETIC_PRIVATE_RUNTIME_DETAIL"


class PermanentSetupError(RuntimeError):
    pass


class TemporarySetupError(RuntimeError):
    pass


class RuntimeErrorPrivacyTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.integration = _load_integration()
        # The stand-in loader normally aliases both HA exception classes to
        # RuntimeError. Distinct local types let us test classification.
        self.integration.ConfigEntryError = PermanentSetupError
        self.integration.ConfigEntryNotReady = TemporarySetupError
        self.client = FakeClient()
        self.integration._create_client = Mock(return_value=self.client)
        self.hass = FakeHass()
        self.entry = FakeEntry()

    async def assert_setup_error(self, expected_type, expected_message):
        try:
            await self.integration.async_setup_entry(self.hass, self.entry)
        except expected_type as error:
            self.assertEqual(str(error), expected_message)
            self.assertNotIn(PRIVATE_DETAIL, "".join(traceback.format_exception(error)))
        else:
            self.fail("Expected setup failure")
        self.assertEqual(self.hass.data, {})
        self.assertEqual(self.entry.background_tasks, [])
        self.assertFalse(hasattr(self.hass.config_entries, "forwarded"))

    async def test_certificate_loading_errors_stay_permanent_and_private(self):
        for error_type, message in (
            (FileNotFoundError, "Powertech certificate, key, or CA file is missing, unreadable, or invalid"),
            (PermissionError, "Powertech certificate, key, or CA file is missing, unreadable, or invalid"),
            (ssl.SSLError, "Powertech certificate, key, or CA file is missing, unreadable, or invalid"),
            (OSError, "Powertech TLS credentials could not be loaded"),
        ):
            with self.subTest(error_type=error_type.__name__):
                self.integration._create_client.side_effect = error_type(PRIVATE_DETAIL)
                await self.assert_setup_error(PermanentSetupError, message)
                self.assertFalse(self.client.started or self.client.stopped)

    async def test_tls_connection_error_stays_permanent_and_stops_client(self):
        self.client.start = Mock(side_effect=ssl.SSLError(PRIVATE_DETAIL))
        await self.assert_setup_error(PermanentSetupError,
            "Powertech TLS connection failed because the configured certificate or key was rejected")
        self.assertTrue(self.client.stopped)

    async def test_connection_error_stays_retryable_and_stops_client(self):
        self.client.start = Mock(side_effect=ConnectionError(PRIVATE_DETAIL))
        await self.assert_setup_error(TemporarySetupError,
            "Powertech AWS IoT endpoint is temporarily unavailable")
        self.assertTrue(self.client.stopped)

    async def test_cleanup_log_is_private(self):
        self.client.stop = Mock(side_effect=OSError(PRIVATE_DETAIL))
        with self.assertLogs(self.integration._LOGGER, level="ERROR") as captured:
            await self.integration._async_stop_client_safely(self.hass, self.client)
        self.client.stop.assert_called_once_with()
        self.assertEqual(len(captured.records), 1)
        self.assertIn("Could not stop Powertech client after setup failure", captured.output[0])
        self.assertNotIn(PRIVATE_DETAIL, captured.output[0])
        self.assertIsNone(captured.records[0].exc_info)

    async def test_stop_failure_does_not_mask_retryable_connection_error(self):
        self.client.start = Mock(side_effect=ConnectionError(PRIVATE_DETAIL))
        def stop():
            raise OSError(PRIVATE_DETAIL)
        self.client.stop = Mock(side_effect=stop)
        with self.assertLogs(self.integration._LOGGER, level="ERROR") as captured:
            await self.assert_setup_error(TemporarySetupError,
                "Powertech AWS IoT endpoint is temporarily unavailable")
        self.client.stop.assert_called_once_with()
        self.assertEqual(len(captured.records), 1)
        self.assertIn("Could not stop Powertech client after setup failure", captured.output[0])
        self.assertNotIn(PRIVATE_DETAIL, captured.output[0])
        self.assertIsNone(captured.records[0].exc_info)

    async def test_registry_update_failure_is_private_and_does_not_break_setup(self):
        self.hass.device_registry.async_get_device = Mock(side_effect=ValueError(PRIVATE_DETAIL))
        with self.assertLogs(self.integration._LOGGER, level="ERROR") as captured:
            self.assertTrue(await self.integration.async_setup_entry(self.hass, self.entry))
        self.assertEqual(len(captured.records), 1)
        self.assertIn("Could not refresh Powertech device registry metadata", captured.output[0])
        self.assertNotIn(PRIVATE_DETAIL, captured.output[0])
        self.assertIsNone(captured.records[0].exc_info)
        self.assertIs(self.hass.data["powertech_gate"][self.entry.entry_id], self.client)
        self.assertEqual(len(self.entry.background_tasks), 2)
        self.assertTrue(await self.integration.async_unload_entry(self.hass, self.entry))
        self.assertTrue(self.client.stopped and self.client.listener_removed)
