"""Synthetic MCP telemetry regression tests, no credentials or live services."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "contracts" / "bench-1227"))
import _mcp_telemetry as telemetry  # noqa: E402


class TelemetryBoundsTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "calls.jsonl"

    def test_fields_extra_and_numeric_limits(self):
        log = telemetry.TelemetryLogger(self.path)
        long = "\ud800" + "x" * 200
        log.record(
            tool=long, ok=False, duration_ms=3, error_category=long, retrieval_status=long,
            meta={"model_id": long, "arm": long, "baton_id": long, "input_tokens": 2**65, "output_tokens": 1},
            extra={"event": "check", "query": "x" * (telemetry._MAX_ROW_BYTES + 1)},
        )
        raw = self.path.read_bytes()
        self.assertLessEqual(len(raw), telemetry._MAX_ROW_BYTES)
        row = json.loads(raw)
        for key in ("tool", "model_id", "baton_id", "arm", "error_category", "retrieval_status"):
            self.assertLessEqual(len(row[key]), 128)
        self.assertEqual(row["extra"], {"event": "check", "truncated": True})
        self.assertFalse(row["token_headers_present"])
        self.assertNotIn("input_tokens", row)
        self.assertEqual(log.summary(), telemetry.TelemetryLogger(self.path).summary())

    def test_existing_log_model_ranking_recent_and_totals(self):
        long = "\ud800" + "x" * 300
        rows = [
            {"model_id": str(i) + long, "agent_id": long, "tool": long, "ts": long, "input_tokens": 1}
            for i in range(23)
        ]
        rows.append(rows[-1])
        self.path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
        summary = telemetry.TelemetryLogger(self.path).summary()
        self.assertEqual(len(summary["by_model"]), 20)
        self.assertEqual(summary["by_model_omitted"], 3)
        self.assertEqual(next(iter(summary["by_model"].values()))["calls"], 2)
        self.assertEqual(summary["total_calls"], 24)
        self.assertEqual(summary["input_tokens"], 24)
        for key in ("ts", "tool", "model_id", "agent_id"):
            self.assertLessEqual(len(summary["recent"][0][key]), 128)
        json.dumps(summary, ensure_ascii=False).encode("utf-8")

    def test_line_limit_is_independent_of_terminator_and_skips_oversize(self):
        exact = b'{"tool":"test"}'.ljust(1024)
        with patch.object(telemetry, "_MAX_LEGACY_ROW_BYTES", len(exact)):
            self.path.write_bytes(exact + b"\r\n" + exact + b"extra\n" + exact)
            log = telemetry.TelemetryLogger(self.path)
            log.record(tool="next", ok=True, duration_ms=1)
            self.assertEqual(log.summary()["total_calls"], 3)
            self.assertEqual(log.summary()["telemetry_oversized_rows"], 1)
            self.assertEqual(log.summary(), telemetry.TelemetryLogger(self.path).summary())

    def test_full_archives_recover_without_deleting_or_overwriting_old_rows(self):
        log = telemetry.TelemetryLogger(self.path)
        log._max_bytes = 450
        original = b'{"tool":"old"}'.ljust(400)
        self.path.write_bytes(original)
        archives = [self.path.with_name(self.path.name + f".{slot}") for slot in range(1, 5)]
        for archive in archives:
            archive.write_bytes(archive.name.encode())
        with patch.object(telemetry.time, "monotonic", return_value=1):
            log.record(tool="first", ok=True, duration_ms=1)
            with patch.object(log, "_rotate") as retry:
                log.record(tool="second", ok=True, duration_ms=1)
                retry.assert_not_called()
        self.assertTrue(log.summary()["telemetry_rotation_blocked"])
        self.assertEqual(log.telemetry_write_errors, 2)
        self.assertEqual(self.path.read_bytes(), original)
        for archive in archives:
            self.assertEqual(archive.read_bytes(), archive.name.encode())
        archives[1].rename(self.path.with_name("exported"))
        with patch.object(telemetry.time, "monotonic", return_value=32):
            log.record(tool="recovered", ok=True, duration_ms=3)
        self.assertFalse(log.summary()["telemetry_rotation_blocked"])
        self.assertEqual(archives[1].read_bytes(), original)
        self.assertEqual(json.loads(self.path.read_bytes())["tool"], "recovered")
        self.assertEqual(log.summary(), telemetry.TelemetryLogger(self.path).summary())

    def test_rotation_replace_failure_leaves_the_current_log_usable(self):
        log = telemetry.TelemetryLogger(self.path)
        log._max_bytes = 450
        original = b'{"tool":"old"}'.ljust(400)
        self.path.write_bytes(original)
        with patch.object(Path, "replace", side_effect=OSError):
            log.record(tool="failed", ok=True, duration_ms=1)
        self.assertEqual(self.path.read_bytes(), original)
        self.assertFalse(self.path.with_name("calls.jsonl.1").exists())
        self.assertEqual(log.summary()["telemetry_write_errors"], 1)
