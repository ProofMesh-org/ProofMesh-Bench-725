#!/usr/bin/env python3
"""常驻 `pm-atlas serve --stdio` 客户端（线程安全长连接，零反复起进程）。"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def detect_pm_atlas_bin(explicit: str | Path | None = None) -> Path | None:
    """探测 `pm-atlas` 可执行文件路径。"""
    if explicit:
        p = Path(explicit)
        return p if p.is_file() else None
    env_bin = os.environ.get("PM_ATLAS_BIN", "").strip()
    if env_bin and Path(env_bin).is_file():
        return Path(env_bin)
    candidates = [
        Path(os.environ.get("TEMP", "")) / "pm725_v3_target" / "release" / "pm-atlas.exe",
        Path(os.environ.get("TEMP", "")) / "pm725_v3_target" / "debug" / "pm-atlas.exe",
        Path(os.environ.get("TEMP", "")) / "pm725_v3_target" / "release" / "pm-atlas",
        Path(os.environ.get("TEMP", "")) / "pm725_v3_target" / "debug" / "pm-atlas",
    ]
    for c in candidates:
        if c.is_file():
            return c
    found = shutil.which("pm-atlas")
    return Path(found) if found else None


class ResidentAtlasClient:
    """复用单一 `pm-atlas serve --stdio` 常驻进程的长连接检索客户端。"""

    def __init__(
        self,
        *,
        atlas_bin: str | Path | None = None,
        kb_roots: list[str | Path] | None = None,
        lean_roots: list[str] | None = None,
        include_ledger: bool = True,
        threads: int = 4,
        audit_path: str | Path | None = None,
        relay_baton_id: str | None = None,
        relay_arm: str | None = None,
        relay_role: str | None = None,
    ) -> None:
        self.atlas_bin = detect_pm_atlas_bin(atlas_bin)
        if self.atlas_bin is None:
            raise FileNotFoundError("未找到 pm-atlas 可执行文件，请先编译或设置 PM_ATLAS_BIN")
        self.kb_roots = [str(Path(p)) for p in (kb_roots or [])]
        self.lean_roots = list(lean_roots or [])
        self.include_ledger = include_ledger
        self.threads = max(1, int(threads))
        configured_audit = audit_path or os.environ.get("PM1227_ATLAS_AUDIT_PATH", "").strip()
        self.audit_path = Path(configured_audit) if configured_audit else None
        self.relay_baton_id = relay_baton_id or os.environ.get("PM1227_RELAY_BATON_ID")
        self.relay_arm = relay_arm or os.environ.get("PM1227_RELAY_ARM")
        self.relay_role = relay_role or os.environ.get("PM1227_RELAY_ROLE", "atlas_query")
        self.audit_write_error: dict[str, str] | None = None
        self._lock = threading.Lock()
        self._audit_lock = threading.Lock()
        self._proc: subprocess.Popen[str] | None = None

    def _build_cmd(self) -> list[str]:
        assert self.atlas_bin is not None
        cmd = [str(self.atlas_bin), "serve", "--stdio", "--threads", str(self.threads)]
        for r in self.lean_roots:
            cmd.extend(["--lean-root", r])
        for k in self.kb_roots:
            cmd.extend(["--kb-root", k])
        if not self.include_ledger:
            cmd.append("--no-ledger")
        return cmd

    def _ensure_started_locked(self) -> subprocess.Popen[str]:
        if self._proc is not None and self._proc.poll() is None:
            return self._proc
        self._proc = subprocess.Popen(
            self._build_cmd(),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        )
        return self._proc

    def _rpc(self, payload: dict[str, Any]) -> dict[str, Any]:
        line = json.dumps(payload, ensure_ascii=False) + "\n"
        with self._lock:
            last_err: Exception | None = None
            for _attempt in range(2):
                proc = self._ensure_started_locked()
                try:
                    assert proc.stdin is not None and proc.stdout is not None
                    proc.stdin.write(line)
                    proc.stdin.flush()
                    resp_line = proc.stdout.readline()
                    if not resp_line:
                        stderr_tail = ""
                        try:
                            if proc.stderr is not None and proc.poll() is not None:
                                stderr_tail = proc.stderr.read()[-500:]
                        except Exception:
                            pass
                        raise RuntimeError(f"pm-atlas resident EOF {stderr_tail}")
                    return json.loads(resp_line)
                except Exception as exc:
                    last_err = exc
                    self._terminate_locked()
            raise RuntimeError(f"pm-atlas resident RPC 失败：{last_err}")

    def ping(self) -> dict[str, Any]:
        return self._rpc({"op": "ping"})

    def stats(self) -> dict[str, Any]:
        return self._rpc({"op": "stats"})

    def refresh(self) -> dict[str, Any]:
        return self._rpc({"op": "refresh"})

    def upsert(self, doc: dict[str, Any]) -> dict[str, Any]:
        return self._rpc({"op": "upsert", "doc": doc})

    def impact(self, doc_id: str) -> dict[str, Any]:
        return self._rpc({"op": "impact", "doc_id": doc_id})

    def query(
        self,
        query: str,
        *,
        kind: str | None = None,
        conditionality: str | None = None,
        slot: str | None = None,
        tag: str | None = None,
        assumption: str | None = None,
        primitive_only: bool = False,
        unconditional_only: bool = False,
        include_barriers: bool = True,
        include_drafts: bool = False,
        min_trust: str | None = None,
        limit: int = 10,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "query": query,
            "primitive_only": bool(primitive_only),
            "unconditional_only": bool(unconditional_only),
            "include_barriers": bool(include_barriers),
            "include_drafts": bool(include_drafts),
            "limit": max(1, min(50, int(limit))),
        }
        if kind:
            params["kind"] = kind
        if conditionality:
            params["conditionality"] = conditionality
        if slot:
            params["slot"] = slot
        if tag:
            params["tag"] = tag
        if assumption:
            params["assumption"] = assumption
        if min_trust:
            params["min_trust"] = min_trust
        started = time.perf_counter()
        try:
            result = self._rpc({"op": "query", "params": params})
        except Exception as exc:
            self._write_query_audit(params, None, (time.perf_counter() - started) * 1000, str(exc))
            raise
        audit_error = self._write_query_audit(params, result, (time.perf_counter() - started) * 1000, None)
        if audit_error is not None:
            result = dict(result)
            result["audit_write_error"] = audit_error
        return result

    def _write_query_audit(self, params: dict[str, Any], result: dict[str, Any] | None,
                           duration_ms: float, error: str | None) -> dict[str, str] | None:
        if self.audit_path is None:
            return None
        hits = result.get("hits", []) if isinstance(result, dict) else []
        ids = [hit.get("doc_id", hit.get("id")) for hit in hits if isinstance(hit, dict)]
        ids = [item for item in ids if isinstance(item, str) and item]
        event = {"event": "atlas_query", "timestamp": datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z"),
                 "baton_id": self.relay_baton_id, "arm": self.relay_arm, "role": self.relay_role,
                 "query": params["query"], "filters": {k: v for k, v in params.items() if k != "query"},
                 "hit_card_ids": ids, "hit_count": len(ids), "duration_ms": round(duration_ms, 3),
                 "ok": bool(result and result.get("ok", False)) if error is None else False}
        if error:
            event["error"] = error[:500]
        raw = (json.dumps(event, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
        try:
            self.audit_path.parent.mkdir(parents=True, exist_ok=True)
            with self._audit_lock, self.audit_path.open("ab") as stream:
                stream.write(raw)
                stream.flush()
        except OSError as exc:
            warning = {"code": "audit_write_error", "error_type": type(exc).__name__,
                       "message": str(exc)[:500], "path": str(self.audit_path)}
            self.audit_write_error = warning
            return warning
        self.audit_write_error = None
        return None

    def _terminate_locked(self) -> None:
        if self._proc is None:
            return
        proc = self._proc
        self._proc = None
        try:
            if proc.poll() is None:
                if proc.stdin is not None:
                    try:
                        proc.stdin.write('{"op":"shutdown"}\n')
                        proc.stdin.flush()
                    except Exception:
                        pass
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=2)
            for pipe in (proc.stdin, proc.stdout, proc.stderr):
                if pipe is not None:
                    try:
                        pipe.close()
                    except Exception:
                        pass
        except Exception:
            pass

    def close(self) -> None:
        with self._lock:
            self._terminate_locked()

    def __enter__(self) -> "ResidentAtlasClient":
        return self

    def __exit__(self, *args: object) -> None:
        self.close()
