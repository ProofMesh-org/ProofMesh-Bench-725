#!/usr/bin/env python3
"""常驻 `pm-atlas serve --stdio` 客户端（线程安全长连接，零反复起进程）。"""

from __future__ import annotations

import contextlib
import hashlib
import inspect
import itertools
import json
import os
import re
import shutil
import stat
import subprocess
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from _public_errors import errno_name, log_server_error, new_trace_id
from variant_matrix import contains_held_out

DRAFT_WARNING = "[UNVERIFIED DRAFT — NOT CURATED OR VERIFIED]"
_MAX_DRAFT_BYTES = 128 * 1024
_MAX_DRAFT_ENTRIES = 512
_DRAFT_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}\.json")


def _draft_documents(root: Path) -> Iterator[tuple[str, dict[str, Any]]]:
    """Read only flat, bounded JSON cards. Neither queries nor card metadata select paths."""
    directory = root.absolute() / "_drafts"
    try:
        if directory.is_symlink() or not directory.is_dir():
            return
        resolved_dir = directory.resolve(strict=True)
        resolved_root = root.resolve(strict=True)
        if os.path.normcase(str(resolved_dir)) != os.path.normcase(str(resolved_root / "_drafts")):
            return
        with contextlib.ExitStack() as stack:
            # Pin the directory across concurrent renames on POSIX.
            fd = None
            if os.name == "posix":
                fd = os.open(resolved_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                stack.callback(os.close, fd)
            entries = stack.enter_context(os.scandir(resolved_dir if fd is None else fd))
            for entry in itertools.islice(entries, _MAX_DRAFT_ENTRIES):
                if not _DRAFT_NAME.fullmatch(entry.name) or ".." in entry.name:
                    continue
                try:
                    path = resolved_dir / entry.name if fd is None else entry.name
                    # Windows DirEntry.stat() returns st_ino=st_dev=st_nlink=0; use lstat there.
                    info = entry.stat(follow_symlinks=False) if os.name == "posix" else os.lstat(path)
                    if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_DRAFT_BYTES or info.st_nlink != 1:
                        continue
                    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
                    with os.fdopen(os.open(path, flags, dir_fd=fd), "rb") as stream:
                        finfo = os.fstat(stream.fileno())
                        if not os.path.samestat(info, finfo) or finfo.st_nlink != 1:
                            continue
                        raw = stream.read(_MAX_DRAFT_BYTES + 1)
                    if len(raw) > _MAX_DRAFT_BYTES:
                        continue
                    doc = json.loads(raw.decode("utf-8"))
                    key = entry.name[:-5]
                    if isinstance(doc, dict) and all(doc.get(k, key) == key for k in ("entry_id", "id")):
                        yield key, doc
                except (OSError, ValueError, RecursionError):
                    continue
    except (OSError, RuntimeError):
        return


def _draft_strings(doc: dict[str, Any], key: str) -> list[str]:
    value = doc.get(key)
    if isinstance(value, str):
        return [value]
    return [item for item in value if isinstance(item, str)] if isinstance(value, list) else []


def _draft_hits(root: Path, query: str, limit: int, filters: dict[str, Any]) -> list[dict[str, Any]]:
    # Unreviewed claims cannot satisfy a strict trust, primitive or unconditional request.
    if (limit <= 0 or filters.get("min_trust") not in (None, "", "draft")
            or filters.get("unconditional_only") or filters.get("primitive_only")):
        return []
    needle = query.strip().casefold()
    assumption = str(filters.get("assumption") or "").casefold()
    hits = []
    for key, doc in _draft_documents(root):
        kind = doc.get("kind") or str(doc.get("category", "")).removesuffix("s")
        if not filters.get("include_barriers", True) and (
            kind in ("barrier", "counterexample", "ledger_failure")
            or doc.get("conditionality") in ("refuted", "barrier")
        ):
            continue
        if any(filters.get(k) and str(filters[k]).casefold() != str(v).casefold() for k, v in (
            ("kind", kind), ("conditionality", doc.get("conditionality")), ("slot", doc.get("slot_id")),
        )):
            continue
        tags = _draft_strings(doc, "tags")
        assumptions = _draft_strings(doc, "assumptions")
        if filters.get("tag") and str(filters["tag"]).casefold() not in (t.casefold() for t in tags):
            continue
        if assumption and not any(assumption in a.casefold() for a in assumptions):
            continue
        fields = ("title", "goal", "findings", "statement", "evidence", "barriers", "next_steps")
        body = " ".join([key, *(s for field in fields for s in _draft_strings(doc, field)), *tags, *assumptions])
        match = body.casefold().find(needle)
        if match < 0:
            continue
        # JSON escapes can introduce lone surrogates even in valid UTF-8 files.
        try:
            body.encode("utf-8")
        except UnicodeEncodeError:
            continue
        start = max(0, match - 60)
        excerpt = " ".join(body[start:start + 240].split())
        hits.append({
            "doc_id": key, "source_path": f"kb/v3/_drafts/{key}.json",
            "trust_level": "unverified_draft", "watermarked_warning": DRAFT_WARNING,
            "snippet": f"{DRAFT_WARNING} {excerpt}",
        })
        if len(hits) >= limit:
            break
    return hits


def query_atlas(atlas: ResidentAtlasClient, root: Path | None, query: str, *,
                include_drafts: bool = False, limit: int = 10,
                audit_context: dict[str, Any] | None = None, **filters: Any) -> dict[str, Any]:
    """Keep resident rankings and telemetry isolated from opt-in local draft excerpts."""
    if not isinstance(include_drafts, bool):
        raise ValueError("include_drafts must be a boolean")
    limit = max(1, min(50, int(limit)))
    call_kwargs: dict[str, Any] = {"include_drafts": False, "limit": limit, **filters}
    if audit_context is not None:
        try:
            sig = inspect.signature(atlas.query)
            if "audit_context" in sig.parameters or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            ):
                call_kwargs["audit_context"] = audit_context
        except (TypeError, ValueError):
            pass
    result = atlas.query(query, **call_kwargs)
    if include_drafts and result.get("ok"):
        remaining = limit - len(result.get("hits") or [])
        drafts = _draft_hits(root, query, remaining, filters) if root is not None else []
        result = {**result, "draft_hits": drafts}
        if drafts and hasattr(atlas, "_record_draft_delivery"):
            try:
                atlas._record_draft_delivery(
                    query=query,
                    draft_ids=[d["doc_id"] for d in drafts if isinstance(d, dict) and d.get("doc_id")],
                    audit_context=audit_context,
                )
            except Exception:
                pass
    # A stale index or an opt-in excerpt may differ from the preflight snapshot.
    if contains_held_out(result):
        return {"ok": False, "error": "held_out_content", "retrieval_status": "query_failed"}
    return result


def detect_pm_atlas_bin(explicit: str | Path | None = None) -> Path | None:
    """探测 `pm-atlas` 可执行文件路径。"""
    if explicit:
        p = Path(explicit)
        return p if p.is_file() else None
    env_bin = os.environ.get("PM_ATLAS_BIN", "").strip()
    if env_bin and Path(env_bin).is_file():
        return Path(env_bin)
    repo_root = Path(__file__).resolve().parents[2]
    candidates = [
        repo_root / "rust" / "target" / "release" / "pm-atlas",
        repo_root / "rust" / "target" / "debug" / "pm-atlas",
        repo_root / "rust" / "target" / "release" / "pm-atlas.exe",
        repo_root / "rust" / "target" / "debug" / "pm-atlas.exe",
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
            # Fixed public text: the cause (stderr tail, OS errors) can carry server paths and is
            # kept as __cause__ for server-side telemetry.
            raise RuntimeError("pm-atlas resident RPC 失败（常驻检索服务不可用）") from last_err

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
        audit_context: dict[str, Any] | None = None,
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
            self._write_query_audit(
                params, None, (time.perf_counter() - started) * 1000, str(exc), audit_context=audit_context
            )
            raise
        audit_error = self._write_query_audit(
            params, result, (time.perf_counter() - started) * 1000, None, audit_context=audit_context
        )
        if audit_error is not None:
            result = dict(result)
            result["audit_write_error"] = audit_error
        return result

    def _resolve_hit_sha256(self, source_path: str | None) -> str | None:
        if not isinstance(source_path, str) or not source_path.strip():
            return None
        norm = source_path.replace("\\", "/").lstrip("/")
        cand = Path(source_path)
        if cand.is_file():
            try:
                return hashlib.sha256(cand.read_bytes()).hexdigest()
            except OSError:
                return None
        for root_str in self.kb_roots:
            root = Path(root_str)
            for candidate in (root / norm, root.parent.parent / norm, root.parent / norm):
                if candidate.is_file():
                    try:
                        return hashlib.sha256(candidate.read_bytes()).hexdigest()
                    except OSError:
                        return None
        return None

    def _record_draft_delivery(
        self, *, query: str, draft_ids: list[str], audit_context: dict[str, Any] | None = None
    ) -> None:
        if self.audit_path is None or not draft_ids:
            return
        ctx = audit_context or {}
        event: dict[str, Any] = {
            "event": "atlas_query",
            "timestamp": datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z"),
            "baton_id": ctx.get("baton_id") if ctx.get("baton_id") is not None else self.relay_baton_id,
            "arm": ctx.get("arm") if ctx.get("arm") is not None else self.relay_arm,
            "role": ctx.get("role") if ctx.get("role") is not None else self.relay_role,
            "query": query,
            "filters": {"include_drafts": True, "draft_delivery_only": True},
            "hit_card_ids": [],
            "hit_count": 0,
            "delivered_draft_ids": list(draft_ids),
            "duration_ms": 0.0,
            "ok": True,
        }
        if ctx.get("request_id") is not None:
            event["request_id"] = ctx["request_id"]
        if ctx.get("agent_id") is not None:
            event["agent_id"] = ctx["agent_id"]
        raw = (json.dumps(event, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
        try:
            self.audit_path.parent.mkdir(parents=True, exist_ok=True)
            with self._audit_lock, self.audit_path.open("ab") as stream:
                stream.write(raw)
                stream.flush()
        except OSError:
            pass

    def _write_query_audit(
        self,
        params: dict[str, Any],
        result: dict[str, Any] | None,
        duration_ms: float,
        error: str | None,
        *,
        audit_context: dict[str, Any] | None = None,
    ) -> dict[str, str] | None:
        if self.audit_path is None:
            return None
        ctx = audit_context or {}
        hits = result.get("hits", []) if isinstance(result, dict) else []
        ids: list[str] = []
        versions: list[dict[str, Any]] = []
        for hit in hits:
            if not isinstance(hit, dict):
                continue
            doc_id = hit.get("doc_id", hit.get("id"))
            if isinstance(doc_id, str) and doc_id:
                ids.append(doc_id)
                versions.append({
                    "id": doc_id,
                    "sha256": hit.get("sha256") or self._resolve_hit_sha256(hit.get("source_path")),
                })
        event: dict[str, Any] = {
            "event": "atlas_query",
            "timestamp": datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z"),
            "baton_id": ctx.get("baton_id") if ctx.get("baton_id") is not None else self.relay_baton_id,
            "arm": ctx.get("arm") if ctx.get("arm") is not None else self.relay_arm,
            "role": ctx.get("role") if ctx.get("role") is not None else self.relay_role,
            "query": params["query"],
            "filters": {k: v for k, v in params.items() if k != "query"},
            "hit_card_ids": ids,
            "hit_card_versions": versions,
            "hit_count": len(ids),
            "duration_ms": round(duration_ms, 3),
            "ok": bool(result and result.get("ok", False)) if error is None else False,
        }
        if ctx.get("request_id") is not None:
            event["request_id"] = ctx["request_id"]
        if ctx.get("agent_id") is not None:
            event["agent_id"] = ctx["agent_id"]
        if error:
            event["error"] = error[:500]
        raw = (json.dumps(event, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
        try:
            self.audit_path.parent.mkdir(parents=True, exist_ok=True)
            with self._audit_lock, self.audit_path.open("ab") as stream:
                stream.write(raw)
                stream.flush()
        except OSError as exc:
            # Returned inside query results, so no path or OS text; the detail goes to stderr.
            log_server_error(new_trace_id(), "atlas_audit_write", exc)
            warning = {"code": "audit_write_error", "error_type": type(exc).__name__, "errno": errno_name(exc)}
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
