"""Append-only MCP event logging and rolling telemetry summaries."""

from __future__ import annotations

import json
import math
import os
import stat
import threading
from collections import Counter, deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_BOUNDARY_BYTES = 64


class _TelemetryStats:
    """Whole-log totals and bounded per-tool/model detail. Owned by the logger lock."""

    def __init__(self) -> None:
        self.calls = self.missing = self.timed = self.retries = 0
        self.elapsed = 0.0
        self.total_errors = self.total_inputs = self.total_outputs = 0
        self.window: deque[dict[str, Any]] = deque(maxlen=2000)
        self.tools: Counter[str] = Counter()
        self.agents: Counter[str] = Counter()
        self.models: dict[str, dict[str, int]] = {}
        self.errors = self.inputs = self.outputs = 0

    def _adjust(self, row: dict[str, Any], delta: int) -> None:
        self.errors += delta * (not row["ok"])
        self.inputs += delta * row["input_tokens"]
        self.outputs += delta * row["output_tokens"]
        for counts, key in ((self.tools, row["tool"]), (self.agents, row["agent_id"])):
            if key:
                counts[key] += delta
                if not counts[key]:
                    del counts[key]
        model = row["model_id"]
        if model:
            counts = self.models.setdefault(model, {"calls": 0, "input_tokens": 0, "output_tokens": 0})
            counts["calls"] += delta
            for key in ("input_tokens", "output_tokens"):
                counts[key] += delta * row[key]
            if not counts["calls"]:
                del self.models[model]

    def add(self, event: dict[str, Any]) -> None:
        def count(key: str) -> int:
            value = event.get(key)
            return value if type(value) is int and value >= 0 else 0

        duration = event.get("duration_ms")
        try:
            if type(duration) not in (int, float) or duration < 0 or not math.isfinite(self.elapsed + duration):
                duration = None
        except OverflowError:  # Huge JSON integers need not fit a float.
            duration = None
        row = {
            "ts": event.get("ts"), "tool": str(event.get("tool") or "unknown"),
            "ok": bool(event.get("ok", True)), "duration_ms": duration,
            "agent_id": str(event.get("agent_id") or "").strip() or None,
            "model_id": str(event.get("model_id") or "").strip() or None,
            "retry_count": count("retry_count"),
            "input_tokens": count("input_tokens"), "output_tokens": count("output_tokens"),
        }
        self.calls += 1
        self.total_errors += int(not row["ok"])
        self.total_inputs += row["input_tokens"]
        self.total_outputs += row["output_tokens"]
        present = event.get("token_headers_present")
        if present is None:  # Old logs predate the presence flag.
            present = all(event.get(k) is not None for k in ("input_tokens", "output_tokens"))
        self.missing += not present
        self.retries += row["retry_count"]
        if duration is not None:
            self.timed += 1
            self.elapsed += duration
        if len(self.window) == self.window.maxlen:
            self._adjust(self.window.popleft(), -1)
        self._adjust(row, 1)
        self.window.append(row)

    def snapshot(self) -> dict[str, Any]:
        win_calls = len(self.window)
        return {
            # 全量无截断累计（同一分母 total_calls）
            "total_calls": self.calls,
            "error_calls": self.total_errors,
            "error_rate": self.total_errors / self.calls if self.calls else 0.0,
            "input_tokens": self.total_inputs,
            "output_tokens": self.total_outputs,
            "total_tokens": self.total_inputs + self.total_outputs,
            "token_telemetry_mode": "reference_only",
            "token_header_missing_rate": self.missing / self.calls if self.calls else 0.0,
            "avg_duration_ms": round(self.elapsed / self.timed, 3) if self.timed else 0.0,
            "total_retries": self.retries,
            # 最近 2000 条滚动窗口明细（独立分母 window_calls）
            "rolling_window": {
                "window_calls": win_calls,
                "window_capacity": self.window.maxlen,
                "window_error_calls": self.errors,
                "window_error_rate": self.errors / win_calls if win_calls else 0.0,
                "window_input_tokens": self.inputs,
                "window_output_tokens": self.outputs,
                "window_tokens": self.inputs + self.outputs,
                "window_start_ts": self.window[0].get("ts") if win_calls else None,
                "window_end_ts": self.window[-1].get("ts") if win_calls else None,
            },
            "by_tool": dict(self.tools.most_common(12)),
            "by_model": {k: v.copy() for k, v in self.models.items()},
            "by_agent": dict(self.agents.most_common(20)),
            "recent": [self.window[-i].copy() for i in range(1, min(15, win_calls) + 1)],
        }


class TelemetryLogger:
    """全量无截断 JSONL 遥测记录器（覆盖所有成功、业务拒绝与内部异常）。"""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()
        self._stats = _TelemetryStats()
        self._file_id: tuple[int, int] | None = None
        self._offset = 0  # First unconsumed byte, possibly before a partial last line.
        self._size = 0  # Last observed size, including any partial line.
        self._head = self._tail = b""
        self._mtime = 0
        self._errors_path = self.path.with_name(self.path.name + ".errors.json")
        self.telemetry_write_errors = self._load_write_errors()
        self._refresh()

    def _load_write_errors(self) -> int:
        try:
            data = json.loads(self._errors_path.read_text(encoding="utf-8"))
            val = data.get("telemetry_write_errors", 0)
            return int(val) if type(val) is int and val >= 0 else 0
        except (OSError, ValueError, TypeError, AttributeError):
            return 0

    def _persist_write_errors(self) -> None:
        try:
            self._errors_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._errors_path.with_name(self._errors_path.name + ".tmp")
            tmp.write_text(json.dumps({"telemetry_write_errors": self.telemetry_write_errors}) + "\n", encoding="utf-8")
            tmp.replace(self._errors_path)
        except OSError:
            pass

    def _refresh(self) -> None:
        """Read only new bytes, rebuilding on replacement or truncation."""
        try:
            info = self.path.stat()
            if not stat.S_ISREG(info.st_mode):
                return
            file_id = (info.st_dev, info.st_ino)
            if file_id == self._file_id and info.st_size == self._size and info.st_mtime_ns == self._mtime:
                return
            reset = file_id != self._file_id or info.st_size <= self._size
            with self.path.open("rb") as stream:
                if not reset and self._tail:
                    # A copy-truncated file may already be larger. Check bounded
                    # samples without reparsing the previous events on append.
                    reset = stream.read(len(self._head)) != self._head
                    stream.seek(self._size - len(self._tail))
                    reset = reset or stream.read(len(self._tail)) != self._tail
                    if not reset and self._offset == self._size and not self._tail.endswith(b"\n"):
                        # A valid final JSON value was already counted. If the
                        # writer extended it with junk, that row is now invalid.
                        suffix = stream.readline()
                        if suffix.strip(b" \t\r\n"):
                            reset = True
                        else:
                            self._offset += len(suffix)
                if reset:
                    self._stats = _TelemetryStats()
                    self._offset = 0
                self._file_id = file_id
                self._mtime = info.st_mtime_ns
                stream.seek(self._offset)
                for line in stream:
                    try:
                        event = json.loads(line)
                    except (ValueError, OverflowError, RecursionError):
                        if not line.endswith(b"\n"):
                            # A concurrent writer may still be completing the JSON or UTF-8.
                            break
                    else:
                        # MCP logs a missing tool name as "" on rejected calls.
                        if isinstance(event, dict) and (event.get("tool") or event.get("tool") == ""):
                            self._stats.add(event)
                    self._offset += len(line)
                self._size = stream.tell()
                n = min(_BOUNDARY_BYTES, self._size)
                if reset or len(self._head) < n:
                    stream.seek(0)
                    self._head = stream.read(n)
                stream.seek(self._size - n)
                self._tail = stream.read(n)
        except FileNotFoundError:
            if self._file_id is not None:
                self._file_id = None
                self._offset = self._size = 0
                self._head = self._tail = b""
                self._stats = _TelemetryStats()
        except OSError:
            # A broken log must not take down health checks or tool handling.
            pass

    def summary(self, *, health_only: bool = False) -> dict[str, Any]:
        with self._lock:
            self._refresh()
            result = {"total_calls": self._stats.calls} if health_only else self._stats.snapshot()
            result["telemetry_write_errors"] = self.telemetry_write_errors
            return result

    def record(
        self,
        *,
        tool: str,
        ok: bool,
        duration_ms: float,
        error_category: str = "none",
        retrieval_status: str | None = None,
        error_message: str | None = None,
        extra: dict[str, Any] | None = None,
        meta: dict[str, Any] | None = None,
    ) -> None:
        meta = meta or {}
        retry_count = meta.get("retry_count", 0)
        event: dict[str, Any] = {
            "token_telemetry_mode": "reference_only",
            "token_headers_present": all(meta.get(k) is not None for k in ("input_tokens", "output_tokens")),
            "retry_count": retry_count if type(retry_count) is int and retry_count >= 0 else 0,
            "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
            "tool": tool,
            "ok": bool(ok),
            "duration_ms": round(duration_ms, 3),
            "error_category": error_category,
            "retrieval_status": retrieval_status,
        }
        if error_message:
            event["error_message"] = error_message[:500]
        if extra:
            event["extra"] = extra
        for k in ("request_id", "agent_id", "model_id", "input_tokens", "output_tokens", "baton_id", "arm", "role"):
            if meta.get(k) is not None:
                event[k] = meta[k]
        with self._lock:
            try:
                raw = (json.dumps(event, ensure_ascii=False) + "\n").encode("utf-8")
                self._refresh()
                self.path.parent.mkdir(parents=True, exist_ok=True)
                if self._tail and not self._tail.endswith(b"\n"):
                    # Keep an unterminated or damaged last row separate from this event.
                    raw = b"\n" + raw
                with self.path.open("ab") as f:
                    f.write(raw)
                    f.flush()
                    info = os.fstat(f.fileno())
                file_id = (info.st_dev, info.st_ino)
                if self._file_id in (None, file_id) and info.st_size == self._size + len(raw):
                    self._stats.add(event)
                    self._file_id = file_id
                    self._offset = self._size = info.st_size
                    if len(self._head) < _BOUNDARY_BYTES:
                        self._head += raw[:_BOUNDARY_BYTES - len(self._head)]
                    self._tail = raw[-_BOUNDARY_BYTES:]
                    self._mtime = info.st_mtime_ns
                else:
                    self._refresh()  # Another writer or rotation raced the append.
            except Exception:
                # Do not turn a committed tool call into an error or retry logging it.
                self.telemetry_write_errors += 1
                self._persist_write_errors()
