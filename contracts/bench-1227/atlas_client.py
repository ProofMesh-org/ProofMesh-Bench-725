#!/usr/bin/env python3
"""常驻 `pm-atlas serve --stdio` 客户端（线程安全长连接，零反复起进程）。"""

from __future__ import annotations

import json
import math
import os
import shutil
import subprocess
import threading
from pathlib import Path
from typing import Any


def detect_pm_atlas_bin(explicit: str | Path | None = None) -> Path | None:
    """探测 `pm-atlas` 可执行文件路径。"""
    if explicit:
        p = Path(explicit)
        return p if p.is_file() else None
    env_bin = os.environ.get("PM_ATLAS_BIN", "").strip()
    if env_bin:
        return Path(env_bin) if Path(env_bin).is_file() else None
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


def checked_query_response(res: dict[str, Any]) -> dict[str, Any]:
    """仅接受与命中列表一致的成功状态，其余均归类为检索失败。"""
    hits = res.get("hits")
    status = res.get("retrieval_status")
    if res.get("ok") is True and isinstance(hits, list) and not res.get("error"):
        if (status == "direct_hit" and hits) or (status in ("zero_direct_hits", "kb_empty") and not hits):
            return res
    return {"ok": False, "retrieval_status": "query_failed", "hits": [],
            "error": res.get("error") or "invalid atlas response",
            "error_category": res.get("error_category") or "atlas_error"}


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
        timeout: float = 30.0,
    ) -> None:
        self.atlas_bin = detect_pm_atlas_bin(atlas_bin)
        self.kb_roots = [str(Path(p)) for p in (kb_roots or [])]
        self.lean_roots = list(lean_roots or [])
        self.include_ledger = include_ledger
        self.threads = max(1, int(threads))
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("timeout must be finite and positive")
        self.timeout = timeout
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[str] | None = None

    def _build_cmd(self) -> list[str]:
        if self.atlas_bin is None:
            raise FileNotFoundError("未找到 pm-atlas 可执行文件，请先编译或设置 PM_ATLAS_BIN")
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
        self._terminate_locked()
        self._proc = subprocess.Popen(
            self._build_cmd(),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="strict",
            bufsize=1,
        )
        return self._proc

    def _rpc(self, payload: dict[str, Any]) -> dict[str, Any]:
        line = json.dumps(payload, ensure_ascii=False) + "\n"
        if len(line.encode("utf-8")) > 8 * 1024 * 1024:
            raise ValueError("pm-atlas request too large")
        with self._lock:
            proc = self._ensure_started_locked()
            # 同时覆盖阻塞写和读。超时销毁整个会话，防止迟到的响应错配下一请求。
            expired = threading.Event()

            def abort() -> None:
                expired.set()
                proc.kill()

            timer = threading.Timer(self.timeout, abort)
            timer.daemon = True
            timer.start()
            try:
                assert proc.stdin is not None and proc.stdout is not None
                proc.stdin.write(line)
                proc.stdin.flush()
                reply = proc.stdout.readline()
                if not reply.endswith("\n"):
                    raise RuntimeError("pm-atlas resident EOF")
                if expired.is_set():
                    raise TimeoutError("pm-atlas RPC timeout")
                result = json.loads(reply)
                if not isinstance(result, dict):
                    raise ValueError("invalid atlas response")
                return result
            except Exception as exc:
                self._terminate_locked()
                if expired.is_set():
                    raise TimeoutError("pm-atlas RPC timeout") from exc
                raise
            finally:
                timer.cancel()

    def ping(self) -> dict[str, Any]:
        return self._rpc({"op": "ping"})

    def stats(self) -> dict[str, Any]:
        return self._rpc({"op": "stats"})

    def refresh(self) -> dict[str, Any]:
        return self._rpc({"op": "refresh"})

    def upsert(self, doc: dict[str, Any]) -> dict[str, Any]:
        return self._rpc({"op": "upsert", "doc": doc})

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
        limit: int = 10,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "query": query,
            "primitive_only": bool(primitive_only),
            "unconditional_only": bool(unconditional_only),
            "include_barriers": bool(include_barriers),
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
        try:
            return checked_query_response(self._rpc({"op": "query", "params": params}))
        except Exception as exc:
            return {"ok": False, "retrieval_status": "query_failed", "hits": [],
                    "error": str(exc), "error_category": type(exc).__name__}

    def _terminate_locked(self) -> None:
        if self._proc is None:
            return
        proc = self._proc
        self._proc = None
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=2)
        for pipe in (proc.stdin, proc.stdout):
            if pipe is not None:
                try:
                    pipe.close()
                except BrokenPipeError:
                    pass

    def close(self) -> None:
        with self._lock:
            self._terminate_locked()

    def __enter__(self) -> "ResidentAtlasClient":
        return self

    def __exit__(self, *args: object) -> None:
        self.close()
