"""Reproduce sensitive exception leakage using fake HTTP and config flow stubs."""

from __future__ import annotations

import ast
import io
import logging
from pathlib import Path
import traceback
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch
from urllib.error import HTTPError, URLError

from test_pedestrian_model_capability import load_backend


SECRET = "SYNTHETIC_PRIVATE_ERROR_DETAIL"
FLOW = Path(__file__).resolve().parents[1] / "custom_components/powertech_gate/config_flow.py"


class BackendErrorPrivacyTests(unittest.TestCase):
    def setUp(self):
        self.backend = load_backend()

    def assert_private_exception(self, error, message):
        self.assertEqual(str(error), message)
        self.assertNotIn(SECRET, "".join(traceback.format_exception(error)))

    def test_transport_errors_do_not_expose_original_detail(self):
        for error in (URLError(SECRET), TimeoutError(SECRET), OSError(SECRET)):
            with self.subTest(error_type=type(error).__name__):
                with patch.object(self.backend.urllib.request, "urlopen", side_effect=error):
                    with self.assertRaises(self.backend.CannotConnect) as caught:
                        self.backend._request("GET", "/synthetic")
                self.assert_private_exception(caught.exception, "Powertech backend request failed")

    def test_http_errors_keep_classification_and_status_code(self):
        for code in (401, 403, 503):
            with self.subTest(code=code):
                error = HTTPError("https://test.invalid/" + SECRET, code, SECRET,
                                  {}, io.BytesIO(SECRET.encode()))
                expected = self.backend.InvalidAuth if code in (401, 403) else self.backend.CannotConnect
                message = ("Powertech authentication failed" if code in (401, 403)
                           else f"Powertech backend HTTP error {code}")
                with patch.object(self.backend.urllib.request, "urlopen", side_effect=error):
                    with self.assertRaises(expected) as caught:
                        self.backend._request("GET", "/synthetic")
                self.assert_private_exception(caught.exception, message)

    def test_invalid_json_and_shape_do_not_expose_request_path(self):
        for payload, message in (
            (b"not json", "Invalid JSON returned by Powertech backend"),
            (b"[]", "Unexpected JSON type returned by Powertech backend"),
        ):
            with self.subTest(payload=payload):
                with patch.object(self.backend.urllib.request, "urlopen", return_value=io.BytesIO(payload)):
                    with self.assertRaises(self.backend.CannotConnect) as caught:
                        self.backend._request("GET", "/" + SECRET)
                self.assert_private_exception(caught.exception, message)

    def test_incomplete_certificate_reports_only_known_missing_fields(self):
        with patch.object(self.backend, "_request", return_value={"endpoint": "test.invalid", SECRET: SECRET}):
            with self.assertRaises(self.backend.CertificateProvisionError) as caught:
                self.backend.create_user_certificate("synthetic-token")
        self.assert_private_exception(caught.exception,
            "Incomplete certificate response. Missing fields: certificate_arn, certificate_pem, private_key")


    def test_discovery_debug_filters_untrusted_keys_and_type_values(self):
        item = {"uuid": "synthetic-gate", "device_type": SECRET, "uuid_type": SECRET,
                "product_type": {"private": SECRET}, SECRET: 1,
                "devies_info": {SECRET: 2, "thing_id": SECRET}}
        known = {"uuid": "second-gate", "device_type": "PS19001", "uuid_type": 5}
        response = {"admin_devices": [item, known], "custom_info": {SECRET: SECRET}}
        with patch.object(self.backend, "_request", return_value=response):
            with self.assertLogs(self.backend.__name__, level="DEBUG") as logs:
                devices = self.backend.get_devices("synthetic-token")
        self.assertNotIn(SECRET, "\n".join(logs.output))
        self.assertIn("PS19001", "\n".join(logs.output))
        self.assertTrue(any(device.uuid == "synthetic-gate" for device in devices))
        self.assertTrue(any(device.device_type == "PS19001" and device.pedestrian_supported
                            for device in devices))

    def test_unexpected_endpoint_region_is_not_logged(self):
        for endpoint in (
            self.backend.OFFICIAL_WBT_AWS_ENDPOINT,
            f"test.iot.{SECRET}.amazonaws.com",
        ):
            with self.subTest(endpoint_matches=endpoint == self.backend.OFFICIAL_WBT_AWS_ENDPOINT):
                response = {"endpoint": endpoint, "certificateArn": "synthetic-arn",
                            "certificatePem": "synthetic-cert", "privateKey": "synthetic-key"}
                with patch.object(self.backend, "_request", return_value=response):
                    with self.assertLogs(self.backend.__name__, level="DEBUG") as logs:
                        result = self.backend.create_user_certificate("synthetic-token")
                self.assertEqual(result[0], endpoint)
                self.assertNotIn(SECRET, "\n".join(logs.output))
                self.assertIn("certificate_region=" + (
                    "eu-central-1" if endpoint == self.backend.OFFICIAL_WBT_AWS_ENDPOINT else "None"
                ), "\n".join(logs.output))

    def test_policy_wrapper_does_not_forward_arbitrary_error_text(self):
        for error in (self.backend.InvalidAuth(SECRET), self.backend.CannotConnect(SECRET)):
            with self.subTest(error_type=type(error).__name__):
                with patch.object(self.backend, "_request", side_effect=error) as request:
                    with self.assertRaises(self.backend.PolicyAttachError) as caught:
                        self.backend.attach_policy("synthetic-token", endpoint="test.invalid",
                                                   certificate_arn="synthetic-arn", uuid="synthetic-device")
                request.assert_called_once()
                self.assert_private_exception(caught.exception, "Powertech AWS policy attach failed")


class ConfigFlowErrorPrivacyTests(unittest.IsolatedAsyncioTestCase):
    async def test_provisioning_log_preserves_error_reason_without_exception_text(self):
        backend = load_backend()
        tree = ast.parse(FLOW.read_text(encoding="utf-8"))
        flow = next(node for node in tree.body if isinstance(node, ast.ClassDef)
                    and node.name == "PowertechPW200ConfigFlow")
        method = next(node for node in flow.body if isinstance(node, ast.AsyncFunctionDef)
                      and node.name == "_async_provision_device")
        future = next(node for node in tree.body if isinstance(node, ast.ImportFrom)
                      and node.module == "__future__")
        logger = logging.getLogger("synthetic_provisioning_privacy")
        async def executor(function, *args):
            return function(*args)

        for error_type, reason, message in (
            (backend.CertificateProvisionError, "certificate_failed", "Powertech certificate creation failed"),
            (backend.PolicyAttachError, "policy_failed", "Powertech AWS policy attach failed"),
            (backend.CannotConnect, "cannot_connect", "Powertech backend provisioning failed"),
            (backend.InvalidAuth, "cannot_connect", "Powertech backend provisioning failed"),
            (RuntimeError, "provision_failed", "Unexpected Powertech provisioning error"),
        ):
            with self.subTest(error_type=error_type.__name__):
                def fail(**kwargs):
                    try:
                        raise OSError(SECRET)
                    except OSError as cause:
                        raise error_type(SECRET) from cause

                namespace = {
                    "slugify": str, "_LOGGER": logger, "provision": Mock(side_effect=fail),
                    "CertificateProvisionError": backend.CertificateProvisionError,
                    "PolicyAttachError": backend.PolicyAttachError,
                    "CannotConnect": backend.CannotConnect, "InvalidAuth": backend.InvalidAuth,
                }
                module = ast.Module(body=[future, method], type_ignores=[])
                exec(compile(ast.fix_missing_locations(module), str(FLOW), "exec"), namespace)
                fake = SimpleNamespace(
                    _access_token="synthetic-token", async_set_unique_id=AsyncMock(),
                    _abort_if_unique_id_configured=Mock(), async_abort=Mock(side_effect=lambda **kw: kw),
                    hass=SimpleNamespace(async_add_executor_job=executor,
                                         config=SimpleNamespace(path=lambda *args: "synthetic")),
                    _async_prepare_candidate=AsyncMock(side_effect=lambda *args: fail()),
                )
                with self.assertLogs(logger, level="ERROR") as captured:
                    result = await namespace["_async_provision_device"](fake, SimpleNamespace(uuid="synthetic-device"))
                self.assertEqual(result, {"reason": reason})
                fake.async_abort.assert_called_once_with(reason=reason)
                self.assertEqual(len(captured.records), 1)
                self.assertIn(message, captured.output[0])
                self.assertNotIn(SECRET, captured.output[0])
                self.assertIsNone(captured.records[0].exc_info)
