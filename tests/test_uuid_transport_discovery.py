"""Offline regression for EyeOpen UUID transport diagnostics (issue #19)."""

import json
import unittest
from unittest.mock import patch

from test_pedestrian_model_capability import load_backend


class UuidTransportDiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.backend = load_backend()

    def test_exact_eyeopen_transport_codes_and_names(self):
        mappings = {
            "aws_wbt": (5, "5", "WBT01"),
            "bluetooth_only": (6, "6", "WBT01_ONLY_BT"),
            "tuya": (7, "7", 8, "8", 9, "9", "TUYA"),
            "ouranos_p2p": (1, "1", "OURANOS"),
            "other_known": (2, "2", "IPCam",
                            3, "3", "DoorBell", 4, "4", "APHCAM"),
        }
        for transport, values in mappings.items():
            for value in values:
                for key in ("uuid_type", "uuidType", "UUIDType"):
                    with self.subTest(value=value, key=key):
                        item = {key: value, "device_type": "PS19001"}
                        metadata = self.backend._redact_device_for_debug(item)
                        self.assertEqual(metadata["uuid_transport"], transport)
                        expected = int(value) if type(value) is str and value.isdigit() else value
                        self.assertEqual(metadata["uuid_type"], expected)

    def test_unknown_and_conflicting_metadata_remains_conservative(self):
        for item, expected in (
            ({}, "missing"),
            ({"uuid_type": None}, "missing"),
            ({"uuid_type": ""}, "missing"),
            ({"uuid_type": True}, "unknown"),
            ({"uuid_type": 6.0}, "unknown"),
            ({"uuid_type": {"private": "SYNTHETIC_SECRET"}}, "unknown"),
            ({"uuid_type": "SYNTHETIC_SECRET"}, "unknown"),
            ({"uuid_type": "WBT01_OTHER"}, "unknown"),
            ({"uuid_type": "6", "uuidType": "5"}, "conflicting"),
            ({"uuid_type": "1", "uuidType": "5"}, "conflicting"),
            ({"uuid_type": "1", "uuidType": "OURANOS"}, "ouranos_p2p"),
            ({"uuid_type": "6", "uuidType": "SYNTHETIC_SECRET"}, "unknown"),
            ({"uuid_type": "5", "uuidType": "WBT01"}, "aws_wbt"),
            ({"uuid_type": "7", "uuidType": 9}, "tuya"),
        ):
            with self.subTest(item=item):
                metadata = self.backend._redact_device_for_debug(item)
                self.assertEqual(metadata["uuid_transport"], expected)
                self.assertNotIn("SYNTHETIC_SECRET", str(metadata))

    def test_only_unambiguous_non_aws_without_endpoint_is_excluded(self):
        records = [
            {"uuid": "test-aws", "uuid_type": "5"},
            {"uuid": "test-bluetooth", "uuid_type": "6"},
            {"uuid": "test-bluetooth-name", "UUIDType": "WBT01_ONLY_BT"},
            {"uuid": "test-tuya", "uuidType": "7"},
            {"uuid": "test-tuya-name", "UUIDType": "TUYA"},
            {"uuid": "test-unknown", "uuid_type": "SYNTHETIC_SECRET"},
            {"uuid": "test-missing"},
            {"uuid": "test-other", "uuid_type": 2},
            {"uuid": "test-ouranos", "uuid_type": 1},
            {"uuid": "test-ouranos-name", "UUIDType": "OURANOS"},
            {"uuid": "test-ouranos-conflict", "uuid_type": "1", "uuidType": "5"},
            {"uuid": "test-ouranos-endpoint", "uuid_type": "1",
             "iot_endpoint": "example.invalid"},
            {"uuid": "test-conflict", "uuid_type": "6", "uuidType": 5},
            {"uuid": "test-conflict-unknown", "uuid_type": "6",
             "uuidType": "SYNTHETIC_SECRET"},
            {"uuid": "test-endpoint", "uuid_type": "6",
             "iot_endpoint": "example.invalid"},
        ]
        for item in records:
            item["device_type"] = "PS19001"
        with patch.object(self.backend, "_request", return_value={"admin_devices": records}) as request:
            with self.assertLogs(self.backend.__name__, level="DEBUG") as logs:
                devices = self.backend.get_devices("synthetic-token")

        request.assert_called_once_with("GET", "/v4.0/user/devices/",
                                        authorization="Bearer synthetic-token")
        self.assertEqual({device.uuid for device in devices}, {
            "test-aws", "test-unknown", "test-missing", "test-other",
            "test-conflict", "test-conflict-unknown", "test-endpoint",
            "test-ouranos-conflict", "test-ouranos-endpoint",
        })
        self.assertTrue(all(device.pedestrian_supported for device in devices))
        self.assertEqual({device.uuid: device.endpoint for device in devices}["test-endpoint"],
                         "example.invalid")
        output = "\n".join(logs.output)
        self.assertIn("uuid_type=5 uuid_transport=aws_wbt", output)
        self.assertIn("uuid_type=6 uuid_transport=bluetooth_only", output)
        self.assertIn("uuid_transport=tuya", output)
        self.assertIn("uuid_type=1 uuid_transport=ouranos_p2p", output)
        self.assertIn("uuid_type=OURANOS uuid_transport=ouranos_p2p", output)
        self.assertIn("uuid_transport=conflicting", output)
        self.assertIn("uuid_transport=missing", output)
        self.assertNotIn("SYNTHETIC_SECRET", output)
        self.assertNotIn("synthetic-token", output)
        self.assertNotIn("test-aws", output)
        self.assertNotIn("example.invalid", output)

    def test_ouranos_only_account_is_reported_without_provisioning(self):
        for value in (1, "1", "OURANOS"):
            with self.subTest(value=value):
                response = {"admin_devices": [
                    {"uuid": "SYNTHETIC_OURANOS_SECRET", "device_type": "PS19001",
                     "uuid_type": value},
                ]}
                with patch.object(self.backend, "_request", return_value=response) as request:
                    with self.assertLogs(self.backend.__name__, level="DEBUG") as logs:
                        with self.assertRaises(self.backend.UnsupportedOuranosTransport) as caught:
                            self.backend.get_devices("synthetic-token")
                request.assert_called_once_with("GET", "/v4.0/user/devices/",
                                                authorization="Bearer synthetic-token")
                self.assertIn("uuid_transport=ouranos_p2p", "\n".join(logs.output))
                self.assertNotIn("SYNTHETIC_OURANOS_SECRET", str(caught.exception))
                self.assertNotIn("SYNTHETIC_OURANOS_SECRET", "\n".join(logs.output))
                self.assertNotIn("synthetic-token", "\n".join(logs.output))

    def test_nested_shared_candidate_is_classified_and_logged(self):
        response = {"share_devices": [{"devies_info": json.dumps([
            {"uuid": "synthetic-shared-wbt", "uuid_type": "5", "device_type": "PS19001"},
            {"uuid": "synthetic-shared-ouranos", "uuid_type": "1", "device_type": "PS19001"},
            {"uuid": "synthetic-shared-bt", "uuid_type": "6", "device_type": "PS19001"},
            {"uuid": "synthetic-shared-unknown", "device_type": "PS17066"},
        ])}]}
        with patch.object(self.backend, "_request", return_value=response):
            with self.assertLogs(self.backend.__name__, level="DEBUG") as logs:
                devices = self.backend.get_devices("synthetic-token")
        self.assertEqual({device.uuid for device in devices},
                         {"synthetic-shared-wbt", "synthetic-shared-unknown"})
        output = "\n".join(logs.output)
        self.assertIn("uuid_type=5 uuid_transport=aws_wbt", output)
        self.assertIn("uuid_type=6 uuid_transport=bluetooth_only", output)
        self.assertNotIn("synthetic-shared", output)


if __name__ == "__main__":
    unittest.main()
