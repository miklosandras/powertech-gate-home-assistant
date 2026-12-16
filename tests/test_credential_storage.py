"""Filesystem-only regressions for staged credentials; no real certificates."""

from pathlib import Path
from stat import S_IMODE
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from test_pedestrian_model_capability import load_backend


class CredentialStorageTests(unittest.TestCase):
    def setUp(self):
        self.backend = load_backend()
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name) / "accounts"

    def save(self, tag):
        return self.backend.save_credentials(
            str(self.base), uuid="synthetic-device",
            certificate_pem=f"SYNTHETIC_CERT_{tag}", private_key=f"SYNTHETIC_KEY_{tag}",
        )

    def test_second_pair_does_not_overwrite_first(self):
        first = tuple(map(Path, self.save("OLD")))
        second = tuple(map(Path, self.save("NEW")))
        self.assertNotEqual(first[0].parent, second[0].parent)
        self.assertEqual(first[0].read_text(), "SYNTHETIC_CERT_OLD\n")
        self.assertEqual(first[1].read_text(), "SYNTHETIC_KEY_OLD\n")
        self.assertEqual(second[0].read_text(), "SYNTHETIC_CERT_NEW\n")
        self.assertEqual(second[1].read_text(), "SYNTHETIC_KEY_NEW\n")
        for pair in (first, second):
            self.assertEqual(S_IMODE(pair[0].parent.stat().st_mode), 0o700)
            self.assertTrue(all(S_IMODE(path.stat().st_mode) == 0o600 for path in pair))

    def test_discard_candidate_keeps_other_pair_and_is_idempotent(self):
        first = self.save("OLD")
        second = self.save("NEW")
        self.backend.discard_candidate_credentials(str(self.base), *second)
        self.backend.discard_candidate_credentials(str(self.base), *second)
        self.assertTrue(all(Path(path).is_file() for path in first))
        self.assertFalse(Path(second[0]).parent.exists())

    def test_partial_write_failure_leaves_existing_pair_intact(self):
        first = self.save("OLD")
        original_open = self.backend.os.open

        def fail_key(path, flags, mode=0o777, **kwargs):
            if Path(path).name == "client.key.pem":
                raise OSError("Synthetic write failure")
            return original_open(path, flags, mode, **kwargs)

        with patch.object(self.backend.os, "open", side_effect=fail_key):
            with self.assertRaises(OSError):
                self.save("NEW")
        self.assertEqual(list(self.base.iterdir()), [Path(first[0]).parent])
        self.assertEqual(Path(first[0]).read_text(), "SYNTHETIC_CERT_OLD\n")
        self.assertEqual(Path(first[1]).read_text(), "SYNTHETIC_KEY_OLD\n")

    def test_cleanup_refuses_legacy_or_mismatched_paths(self):
        legacy = self.base / "synthetic-device"
        legacy.mkdir(parents=True)
        paths = (legacy / "client.crt.pem", legacy / "client.key.pem")
        for path in paths:
            path.write_text("SYNTHETIC_LEGACY")
        first = self.save("FIRST")
        second = self.save("SECOND")
        for candidate in ((str(paths[0]), str(paths[1])), (first[0], second[1])):
            with self.assertRaises(ValueError):
                self.backend.discard_candidate_credentials(str(self.base), *candidate)
        self.assertTrue(all(path.is_file() for path in paths))
        self.assertTrue(all(Path(path).is_file() for path in (*first, *second)))

    def test_untrusted_device_identifier_is_not_used_as_path(self):
        paths = self.backend.save_credentials(
            str(self.base), uuid="../synthetic-escape",
            certificate_pem="SYNTHETIC_CERT", private_key="SYNTHETIC_KEY",
        )
        self.assertEqual(Path(paths[0]).parent.parent, self.base)
        self.assertFalse((self.base.parent / "synthetic-escape").exists())
