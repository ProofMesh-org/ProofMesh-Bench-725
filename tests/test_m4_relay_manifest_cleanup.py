"""Failure paths must not leave either a temp file or a partial receipt."""

import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from benchmarks.m4_relay import manifest


class ManifestCleanupTests(unittest.TestCase):
    def test_write_failure(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "receipt.json"
            original = tempfile.NamedTemporaryFile

            def failing_tempfile(**kwargs):
                tmp = original(**kwargs)
                tmp.write = self._fail_write
                return tmp

            with patch.object(tempfile, "NamedTemporaryFile", failing_tempfile):
                with self.assertRaisesRegex(OSError, "write failed"):
                    manifest.write(path, {"a": 1})
            self.assertEqual(list(path.parent.iterdir()), [])

    @staticmethod
    def _fail_write(data: bytes) -> None:
        raise OSError("write failed")

    def test_sync_failure(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "receipt.json"
            with patch.object(os, "fsync", side_effect=OSError("sync failed")):
                with self.assertRaisesRegex(OSError, "sync failed"):
                    manifest.write(path, {"a": 1})
            self.assertEqual(list(path.parent.iterdir()), [])

    def test_no_clobber_and_no_temporary_alias(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "receipt.json"
            manifest.write(path, {"a": 1})
            with self.assertRaises(FileExistsError):
                manifest.write(path, {"a": 2})
            self.assertEqual(path.read_bytes(), b'{"a":1}\n')
            self.assertFalse(path.stat().st_mode & 0o222)
            self.assertEqual(list(path.parent.iterdir()), [path])
