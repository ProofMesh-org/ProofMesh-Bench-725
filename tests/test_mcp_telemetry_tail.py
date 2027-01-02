"""Offline checks for incremental JSONL telemetry and restart consistency."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "contracts" / "bench-1227"))
from _mcp_telemetry import TelemetryLogger  # noqa: E402
from mcp_server import Research1227App  # noqa: E402


class TelemetryTailTests(unittest.TestCase):
    def test_jsonrpc_rejected_empty_tool_names_survive_restart(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "calls.jsonl"
            app = Research1227App(repo_root=tmp, telemetry_path=log)
            for i, params in enumerate(({"name": "pm1227_extensions_list"}, {}, {"name": ""})):
                result = app.handle_jsonrpc({"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": params})
                self.assertEqual(result["result"]["isError"], i != 0)
            snap = app.telemetry.summary()
            self.assertEqual((snap["total_calls"], snap["error_calls"]), (3, 2))
            self.assertEqual(snap["by_tool"], {"pm1227_extensions_list": 1, "unknown": 2})
            self.assertEqual(snap, TelemetryLogger(log).summary())

    def test_oversized_duration_does_not_partially_update_stats(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "calls.jsonl"
            log.write_bytes(json.dumps({"tool": "large", "duration_ms": 10**310}).encode())
            tel = TelemetryLogger(log)
            self.assertIsNone(tel.summary()["recent"][0]["duration_ms"])
            with log.open("ab") as f:
                f.write(b'\n{"tool":"next","duration_ms":7}\n')
            snap = tel.summary()
            self.assertEqual(snap["total_calls"], 2)
            self.assertEqual(snap["rolling_window"]["window_calls"], 2)
            self.assertEqual(snap["avg_duration_ms"], 7)
            self.assertEqual(snap, TelemetryLogger(log).summary())

    def test_external_append_only_parses_new_rows(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "calls.jsonl"
            log.write_bytes(b'{"tool":"old"}\n' * 2100)
            tel = TelemetryLogger(log)
            tel.record(tool="local", ok=True, duration_ms=2)
            with log.open("ab") as f:
                f.write(b'{"tool":"external"}\n')
            with patch.object(json, "loads", wraps=json.loads) as loads:
                snap = tel.summary()
                self.assertEqual(tel.summary(health_only=True)["total_calls"], 2102)
                loads.assert_called_once_with(b'{"tool":"external"}\n')
            self.assertEqual(snap, TelemetryLogger(log).summary())

    def test_copytruncate_regrowth_replaces_a_complete_log(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "calls.jsonl"
            shared = b'{"tool":"shared"}\n' * 10
            log.write_bytes(b'{"tool":"old"}\n' + shared)
            tel = TelemetryLogger(log)
            log.write_bytes(b'{"tool":"new"}\n' + shared + b'{"tool":"after"}\n')
            self.assertEqual(tel.summary()["by_tool"], {"new": 1, "shared": 10, "after": 1})
            self.assertEqual(tel.summary(), TelemetryLogger(log).summary())

    def test_external_junk_invalidates_a_previously_valid_unterminated_row(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "calls.jsonl"
            log.write_bytes(b'{"tool":"prior"}')
            tel = TelemetryLogger(log)
            self.assertEqual(tel.summary()["total_calls"], 1)
            with log.open("ab") as f:
                f.write(b" \t")
            self.assertEqual(tel.summary(), TelemetryLogger(log).summary())
            with log.open("ab") as f:
                f.write(b'junk\n{"tool":"next"}\n')
            self.assertEqual(tel.summary()["by_tool"], {"next": 1})
            self.assertEqual(tel.summary(), TelemetryLogger(log).summary())

    def test_split_utf8_record_is_counted_once_when_completed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "calls.jsonl"
            event = {"tool": "检索", "input_tokens": 13, "output_tokens": 2, "ok": False}
            raw = json.dumps(event, ensure_ascii=False).encode("utf-8")
            split = raw.index("检".encode("utf-8")) + 1
            log.write_bytes(b'{"tool":"first"}\n' + raw[:split])
            tel = TelemetryLogger(log)
            self.assertEqual(tel.summary(health_only=True)["total_calls"], 1)
            with patch.object(Path, "open", side_effect=AssertionError("reread unchanged log")):
                self.assertEqual(tel.summary()["total_calls"], 1)

            with log.open("ab") as f:
                f.write(raw[split:] + b'\r\nbad line\n{"tool":"last"}\n')
            snap = tel.summary()
            self.assertEqual(snap["total_calls"], 3)
            self.assertEqual(snap["error_calls"], 1)
            self.assertEqual(snap["total_tokens"], 15)
            self.assertEqual(snap["rolling_window"]["window_calls"], 3)
            self.assertEqual(snap, TelemetryLogger(log).summary())

    def test_local_append_separates_unterminated_tail_and_survives_restart(self) -> None:
        for tail, expected in ((b'{"tool":"prior"}', 2), (b'{"tool":"cut', 1)):
            with self.subTest(tail=tail), tempfile.TemporaryDirectory() as tmp:
                log = Path(tmp) / "calls.jsonl"
                log.write_bytes(tail)
                tel = TelemetryLogger(log)
                self.assertEqual(tel.summary()["total_calls"], expected - 1)
                tel.record(tool="next", ok=True, duration_ms=2, meta={"input_tokens": 5})
                snap = tel.summary()
                self.assertEqual(snap["total_calls"], expected)
                self.assertEqual(snap["input_tokens"], 5)
                self.assertEqual(snap, TelemetryLogger(log).summary())
                self.assertTrue(log.read_bytes().startswith(tail + b"\n"))

    def test_copytruncate_regrowth_replaces_an_unfinished_log(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "calls.jsonl"
            log.write_bytes(b'{"tool":"old"}\n{"tool":"unf')
            tel = TelemetryLogger(log)
            log.write_bytes(b'{"tool":"new"}\n{"tool":"new2"}\n')
            self.assertEqual(tel.summary()["by_tool"], {"new": 1, "new2": 1})
            self.assertEqual(tel.summary(), TelemetryLogger(log).summary())

    def test_truncation_discards_pending_tail(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "calls.jsonl"
            log.write_bytes(b'{"tool":"old"}\n{"tool":"unfinished')
            tel = TelemetryLogger(log)
            log.write_bytes(b'{"tool":"replacement"}\n')
            self.assertEqual(tel.summary()["by_tool"], {"replacement": 1})
            self.assertEqual(tel.summary(), TelemetryLogger(log).summary())
