#!/usr/bin/env python3
"""1227 数学研究台（V3.0）轻量化 MCP Server（stdio JSON-RPC 2.0）。

暴露 37 个核心工具，另有 2 个仅限网关鉴权的校准工具，并支持按需动态挂载 `ext_*` 拓展工具，零重型决策引擎依赖：
1.  `pm1227_atlas_query`       — Rust 常驻倒排检索（四态可信度 + 条件强隔离 + 失活标记）
2.  `pm1227_atlas_refresh`     — 增量刷新 `kb/v3/` 与 Lean 语料（忽略 `_drafts/`）
3.  `pm1227_pm_list_work`      — 读取 ProofMesh `/api/v4/projects/{p}/work`
4.  `pm1227_pm_get_work`       — 读取工单详情（含 `spec` / `source` / `sources[]` / `events`）
5.  `pm1227_pm_get_delivery`   — 读取上游交付原文与复核状态（支持零聊天记录接棒）
6.  `pm1227_pm_create_work`    — 创建或派生工单（单来源或最多 64 项多合一，可跨研究台/证明台）
7.  `pm1227_pm_claim`          — 认领租约
8.  `pm1227_pm_submit_handoff` — 先交 PM 成功后落盘 `_drafts/`（未复核绝不进入正式 `kb/v3/`）
9.  `pm1227_pm_review`         — 非作者独立复核，通过/证伪后将草稿晋级入正式 `kb/v3/`
10. `pm1227_lean_verify`       — 按需 Lean 4.36.0 校验或三路重放

所有工具调用与异常全量追加写入 `telemetry_calls.jsonl`（无 100 条截断）。
"""

from __future__ import annotations

import difflib
import json
import math
import stat
import os
import sys
import time
from collections import Counter, deque
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_THIS_DIR = Path(__file__).resolve().parent
_PM_BRIDGE_DIR = _THIS_DIR.parent / "pm-bridge"
for _p in (str(_THIS_DIR), str(_PM_BRIDGE_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import calibration  # noqa: E402
import variant_matrix  # noqa: E402
import client as pm_bridge  # noqa: E402
from atlas_client import ResidentAtlasClient, query_atlas  # noqa: E402
from blackboard import BlackboardStore, resolve_kb_repo_dir  # noqa: E402
from extensions import ExtensionContext, ExtensionRegistry, resolve_extension_dirs  # noqa: E402
from handoff import handoff_from_dict, review_pm_handoff  # noqa: E402
from verifier import (  # noqa: E402
    DEFAULT_LEAN_TIMEOUT_SECS, LeanAdmissionError, _effective_timeout_bounds, check_online_lean, online_lean_budget,
    sanitize_lean_result, three_way_replay, verify_lean_source,
)

from _mcp_specs import TOOL_SPECS, _CALIBRATION_SPECS
from _mcp_telemetry import TelemetryLogger, _TelemetryStats
from _mcp_tools import _call_blackboard_tool, _call_pm_tool, _mcp_tool_result
from _public_errors import (  # noqa: E402
    describe_exception, errno_name, log_server_error, new_trace_id, public_error, redact_paths, system_error,
)

MCP_PROTOCOL_VERSION = "2024-11-05"
SERVER_INFO = {"name": "proofmesh-research-1227", "version": "3.0.0"}



def _scrub_failed_result(res: Any) -> Any:
    """Strip server paths from error text that pm-atlas returns (e.g. corrupt_kb_json: <path>)."""
    if isinstance(res, dict) and not res.get("ok", True):
        res = dict(res)
        for key in ("error", "message", "detail", "stderr"):
            if isinstance(res.get(key), str):
                res[key] = redact_paths(res[key])
    return res


class Research1227App:
    """1227 研究台 MCP 工具运行时上下文。"""

    def __init__(
        self,
        *,
        pm_client: pm_bridge.PMBridgeClient | None = None,
        atlas_client: ResidentAtlasClient | None = None,
        kb_v3_root: str | Path | None = None,
        blackboard: BlackboardStore | None = None,
        telemetry_path: str | Path | None = None,
        lean_command: list[str] | None = None,
        lean_max_concurrency: int = 1,
        extension_registry: ExtensionRegistry | None = None,
        repo_root: str | Path | None = None,
    ) -> None:
        self.pm_client = pm_client
        self.atlas_client = atlas_client
        self.repo_root = Path(repo_root) if repo_root else Path(__file__).resolve().parents[2]
        self.kb_v3_root = Path(kb_v3_root) if kb_v3_root else None
        self.blackboard = blackboard
        self.telemetry = TelemetryLogger(Path(telemetry_path or "telemetry_calls.jsonl"))
        self.lean_command = lean_command
        # Keep the constructor compatible. Multiple apps cannot multiply the single process slot.
        self.lean_max_concurrency = 1
        self.extension_ctx = ExtensionContext(
            repo_root=self.repo_root,
            kb_v3_root=self.kb_v3_root or (blackboard.root if blackboard else self.repo_root) / "kb" / "v3",
            blackboard=self.blackboard,
            atlas_client=self.atlas_client,
        )
        self.extension_registry = extension_registry or ExtensionRegistry()

    @contextmanager
    def lean_slot(self, meta: dict[str, Any] | None, requested: Any = None):
        """Shared admission for explicit checks, board reviews and actual Host leaf checks."""
        if os.environ.get("PM1227_DISABLE_LEAN_VERIFIED", "").strip().lower() in {"1", "true", "yes"}:
            raise LeanAdmissionError("lean_verify_disabled")
        meta = meta or {}
        identity = meta.get("identity") or {}
        allow_raw = os.environ.get("PM1227_LEAN_ALLOWLIST", "").strip()
        allowed_ids = {x.strip() for x in allow_raw.split(",") if x.strip()}
        cancelled = meta.get("lean_cancelled")
        if cancelled is not None and (not allowed_ids or "*" in allowed_ids):
            raise LeanAdmissionError("lean_verify_restricted")
        if allow_raw and allow_raw != "*":
            caller_id = str(identity.get("agent_id") or meta.get("agent_id") or "").strip()
            if not identity.get("can_curate", False) and caller_id not in allowed_ids:
                raise LeanAdmissionError("lean_verify_restricted")
        if meta.get("retry_count") or meta.get("lean_retry_invalid"):
            raise LeanAdmissionError("lean_retry_blocked")
        default, ceiling = _effective_timeout_bounds()
        if requested is None:
            seconds = min(default, DEFAULT_LEAN_TIMEOUT_SECS)
        elif (type(requested) not in (int, float) or requested <= 0
              or (isinstance(requested, float) and not math.isfinite(requested))):
            raise LeanAdmissionError("invalid_timeout")
        else:
            seconds = float(min(requested, ceiling, 600.0))
        with online_lean_budget(seconds, cancelled):
            yield seconds

    def _require_blackboard(self) -> BlackboardStore:
        if self.blackboard is None:
            raise RuntimeError("未挂载独立科研知识大仓（请设置 PM1227_KB_REPO_DIR）")
        return self.blackboard

    def _require_pm(self) -> pm_bridge.PMBridgeClient:
        if self.pm_client is None:
            raise RuntimeError("未配置 ProofMesh 客户端（请设置 PM_BASE_URL 或启用 dry-run）")
        return self.pm_client

    def _require_atlas(self) -> ResidentAtlasClient:
        if self.atlas_client is None:
            raise RuntimeError("未配置常驻 pm-atlas 客户端")
        return self.atlas_client

    def call_tool(
        self,
        name: str,
        arguments: dict[str, Any] | None,
        *,
        meta: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        args = dict(arguments or {})
        # Gateway metadata is out-of-band, never copied from JSON-RPC arguments.
        identity = (meta or {}).get("identity") or {}
        t0 = (meta or {}).get("request_started")
        if t0 is None:
            t0 = time.perf_counter()
        retrieval_status: str | None = None
        query_details = None
        try:
            if name in (calibration.GET_CHALLENGE, calibration.SUBMIT_REVIEW):
                calibrate = (meta or {}).get("calibrate")
                if not identity or not calibrate:
                    raise PermissionError("authenticated gateway required")
                try:
                    res = calibrate(identity["agent_id"], name, args)
                except (KeyError, OSError, RuntimeError, ValueError):
                    res = {"ok": False, "error": "calibration_unavailable"}
                promotion = res.get("can_review") is True
                self.telemetry.record(
                    tool=name, ok=res["ok"], duration_ms=(time.perf_counter() - t0) * 1000,
                    error_category=res.get("error", "none"), meta=meta,
                    extra={"event": "reviewer_promoted", "source": "calibration",
                           "target_agent_id": identity["agent_id"]} if promotion else None,
                )
                return _mcp_tool_result(res, is_error=not res["ok"])

            if name in ("pm1227_list_variant_subgoals", "pm1227_verify_variant_submission"):
                if name == "pm1227_list_variant_subgoals":
                    res = {"variants": variant_matrix.list_variant_subgoals()}
                    extra = None
                else:
                    res = variant_matrix.verify_variant_submission(args.get("variant_id"), args.get("answer"))
                    extra = {"variant_id": args.get("variant_id"), "passed": bool(res.get("passed"))}
                self.telemetry.record(
                    tool=name, ok=True, duration_ms=(time.perf_counter() - t0) * 1000, extra=extra, meta=meta
                )
                return _mcp_tool_result(res)

            if name == "pm1227_atlas_query":
                retrieval_status = "query_failed"
                query_details = {
                    "query": str(args.get("query", "")), "status": "error", "hit_card_ids": [], "hit_count": 0,
                    "include_drafts": args.get("include_drafts") is True,
                }
                root = self.kb_v3_root
                if root is None and self.blackboard is not None:
                    root = self.blackboard.root / "kb" / "v3"
                m = meta or {}
                audit_ctx = {
                    k: m[k]
                    for k in ("request_id", "agent_id", "baton_id", "arm", "role")
                    if m.get(k) is not None
                }
                res = query_atlas(
                    self._require_atlas(), root,
                    str(args["query"]),
                    kind=args.get("kind"),
                    conditionality=args.get("conditionality"),
                    slot=args.get("slot"),
                    tag=args.get("tag"),
                    assumption=args.get("assumption"),
                    primitive_only=bool(args.get("primitive_only", False)),
                    unconditional_only=bool(args.get("unconditional_only", False)),
                    include_barriers=bool(args.get("include_barriers", True)),
                    include_drafts=args.get("include_drafts", False),
                    min_trust=args.get("min_trust"),
                    limit=int(args.get("limit", 10)),
                    audit_context=audit_ctx or None,
                )
                retrieval_status = str(res.get("retrieval_status") or "query_failed")
                ok = bool(res.get("ok", False))
                if ok:
                    ids = [hit.get("doc_id", hit.get("id")) for hit in res.get("hits") or [] if isinstance(hit, dict)]
                    ids = [key for key in ids if isinstance(key, str) and key]
                    query_details.update(status=retrieval_status, hit_card_ids=ids, hit_count=len(ids))
                self.telemetry.record(
                    tool=name,
                    ok=ok,
                    duration_ms=(time.perf_counter() - t0) * 1000.0,
                    error_category="none" if ok else "atlas_error",
                    retrieval_status=retrieval_status,
                    extra=query_details,
                    meta=meta,
                )
                return _mcp_tool_result(_scrub_failed_result(res), is_error=not ok)

            if name == "pm1227_atlas_refresh":
                res = self._require_atlas().refresh()
                ok = bool(res.get("ok", False))
                self.telemetry.record(
                    tool=name,
                    ok=ok,
                    duration_ms=(time.perf_counter() - t0) * 1000.0,
                    error_category="none" if ok else "atlas_error",
                    meta=meta,
                )
                return _mcp_tool_result(_scrub_failed_result(res), is_error=not ok)

            result = _call_pm_tool(self, name, args, t0, meta)
            if result is not None:
                return result

            if name == "pm1227_lean_verify":
                with self.lean_slot(meta, args.get("timeout_secs")) as timeout_secs:
                    if args.get("removed_source") is not None:
                        res = three_way_replay(
                            str(args["source"]),
                            str(args["removed_source"]),
                            str(args["replacement_source"]) if args.get("replacement_source") is not None else None,
                            declaration=str(args["declaration"]),
                            command=self.lean_command,
                            timeout=timeout_secs,
                        )
                        ok = res["verdict"] in ("verified_irreplaceable", "replaceable_wrapper")
                    else:
                        res = verify_lean_source(
                            str(args["source"]),
                            declaration=str(args["declaration"]),
                            command=self.lean_command,
                            timeout=timeout_secs,
                        )
                        ok = res["status"] == "kernel_checked"
                    check_online_lean()
                self.telemetry.record(
                    tool=name,
                    ok=ok,
                    duration_ms=(time.perf_counter() - t0) * 1000.0,
                    error_category="none" if ok else "lean_verify_nonpass",
                    meta=meta,
                )
                return _mcp_tool_result(sanitize_lean_result(res), is_error=not ok)

            result = _call_blackboard_tool(self, name, args, identity, t0, meta)
            if result is not None:
                return result

            if name == "pm1227_extensions_list":
                res = self.extension_registry.describe()
                self.telemetry.record(tool=name, ok=True, duration_ms=(time.perf_counter() - t0) * 1000.0, meta=meta)
                return _mcp_tool_result(res)

            if self.extension_registry.has_tool(name):
                res = self.extension_registry.call(name, args, self.extension_ctx)
                ok = bool(res.get("ok", True))
                self.telemetry.record(
                    tool=name,
                    ok=ok,
                    duration_ms=(time.perf_counter() - t0) * 1000.0,
                    error_category="none" if ok else "extension_error",
                    meta=meta,
                )
                return _mcp_tool_result(res, is_error=not ok)

            known_names = sorted(
                {s["name"] for s in TOOL_SPECS}
                | ({s["name"] for s in _CALIBRATION_SPECS} if (meta or {}).get("calibrate") else set())
                | {s["name"] for s in self.extension_registry.tool_specs()}
            )
            suggestions: list[str] = []
            for prefixed in (f"pm1227_{name}", f"ext_{name}"):
                if prefixed in known_names and prefixed not in suggestions:
                    suggestions.append(prefixed)
            for cand in difflib.get_close_matches(name, known_names, n=3, cutoff=0.45):
                if cand not in suggestions:
                    suggestions.append(cand)
            suggestions = suggestions[:3]
            self.telemetry.record(
                tool=name,
                ok=False,
                duration_ms=(time.perf_counter() - t0) * 1000.0,
                error_category="unknown_tool",
                error_message=f"未知工具：{name}",
                meta=meta,
            )
            return _mcp_tool_result(
                {
                    "ok": False,
                    "error": f"unknown_tool:{name}",
                    "message": f"未知工具：{name}",
                    "suggestions": suggestions,
                },
                is_error=True,
            )

        except LeanAdmissionError as exc:
            reason = str(exc)
            self.telemetry.record(tool=name, ok=False, duration_ms=(time.perf_counter() - t0) * 1000,
                                  error_category=reason, meta=meta)
            failed = reason in {"timeout", "lean_disconnected", "lean_cleanup_unconfirmed", "lean_supervisor_unavailable"}
            return _mcp_tool_result(
                {"ok": False, "status": "unverified" if failed else "rejected", "reason": reason, "retryable": False,
                 **({"verdict": "unverified"} if failed and args.get("removed_source") is not None else {}),
                 "message": "请勿自动重试。请先确认上次核验状态、白名单权限和可用时段。"},
                is_error=True,
            )
        except pm_bridge.BridgeError as exc:
            self.telemetry.record(
                tool=name,
                ok=False,
                duration_ms=(time.perf_counter() - t0) * 1000.0,
                error_category=exc.error_code or "bridge_error",
                retrieval_status=retrieval_status,
                error_message=describe_exception(exc),
                extra=query_details,
                meta=meta,
            )
            net_err = system_error(exc)
            if net_err is not None:
                # Network/OS failure talking to the PM service: fixed text, detail stays server-side.
                message = f"上游 PM 服务网络错误（{errno_name(net_err) or type(net_err).__name__}）。"
            else:
                message = redact_paths(str(exc))
            return _mcp_tool_result(
                {"ok": False, "error": exc.error_code or "bridge_error", "message": message},
                is_error=True,
            )
        except Exception as exc:
            err_cat = type(exc).__name__
            # The gateway request id doubles as the trace id; stdio calls get a fresh one.
            trace_id = (meta or {}).get("request_id") or new_trace_id()
            if system_error(exc) is not None:
                log_server_error(trace_id, f"tool:{name}", exc)
            self.telemetry.record(
                tool=name,
                ok=False,
                duration_ms=(time.perf_counter() - t0) * 1000.0,
                error_category=err_cat,
                retrieval_status=retrieval_status,
                error_message=describe_exception(exc),
                extra=query_details,
                meta={**(meta or {}), "request_id": trace_id},
            )
            # Full text stays server-side (telemetry, stderr); clients never see server paths.
            return _mcp_tool_result(public_error(exc, trace_id=trace_id), is_error=True)

    def handle_jsonrpc(
        self,
        msg: dict[str, Any],
        *,
        meta: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """处理单条 MCP JSON-RPC 2.0 消息（通知返回 None）。"""
        method = msg.get("method", "")
        msg_id = msg.get("id")
        if method.startswith("notifications/"):
            return None
        if method == "initialize":
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "protocolVersion": MCP_PROTOCOL_VERSION,
                    "serverInfo": SERVER_INFO,
                    "capabilities": {"tools": {}},
                },
            }
        if method == "ping":
            return {"jsonrpc": "2.0", "id": msg_id, "result": {}}
        if method == "tools/list":
            gated = _CALIBRATION_SPECS if (meta or {}).get("calibrate") else []
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {"tools": TOOL_SPECS + gated + self.extension_registry.tool_specs()},
            }
        if method == "tools/call":
            params = msg.get("params") or {}
            res = self.call_tool(str(params.get("name") or ""), params.get("arguments"), meta=meta)
            return {"jsonrpc": "2.0", "id": msg_id, "result": res}
        if msg_id is None:
            return None
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }


def build_app_from_env() -> Research1227App:
    """从环境变量构建默认 1227 MCP 运行时（零硬编码凭据）。"""
    repo_root = Path(__file__).resolve().parents[2]
    base_url = os.environ.get("PM_BASE_URL", "").strip()
    token = os.environ.get("PM_TOKEN", "").strip() or None
    outbox_dir = Path(os.environ.get("PM_OUTBOX_DIR", str(repo_root / ".pm1227_outbox")))
    dry_run = os.environ.get("PM_DRY_RUN", "0") == "1"
    pm_client = (
        pm_bridge.PMBridgeClient(
            base_url=base_url,
            token=token,
            outbox_dir=outbox_dir,
            dry_run=dry_run,
        )
        if base_url
        else None
    )
    kb_repo_dir = resolve_kb_repo_dir(repo_root)
    env_kb_v3 = os.environ.get("PM1227_KB_V3_ROOT", "").strip()
    if env_kb_v3:
        kb_v3_root = Path(env_kb_v3)
    elif kb_repo_dir is not None:
        kb_v3_root = kb_repo_dir / "kb" / "v3"
    else:
        kb_v3_root = repo_root / "kb" / "v3"
    blackboard = (
        BlackboardStore(
            kb_repo_dir,
            github_repo_url=os.environ.get("PM1227_KB_GITHUB_URL"),
            github_ref=os.environ.get("PM1227_KB_GITHUB_REF", "main"),
        )
        if kb_repo_dir is not None
        else None
    )
    lean_roots_raw = os.environ.get("PM1227_LEAN_ROOTS", "").strip()
    lean_roots = [x.strip() for x in lean_roots_raw.split(";") if x.strip()] if lean_roots_raw else []
    atlas_client: ResidentAtlasClient | None = None
    try:
        atlas_client = ResidentAtlasClient(
            kb_roots=[kb_v3_root],
            lean_roots=lean_roots,
            include_ledger=os.environ.get("PM1227_INCLUDE_LEDGER", "1") != "0",
        )
    except FileNotFoundError:
        atlas_client = None
    telemetry_path = Path(
        os.environ.get("PM1227_TELEMETRY_PATH", str(repo_root / ".pm1227_telemetry_calls.jsonl"))
    )
    ext_dirs = resolve_extension_dirs(repo_root, kb_repo_dir)
    ext_registry = ExtensionRegistry(enabled=bool(ext_dirs))
    if ext_dirs:
        ext_ctx = ExtensionContext(
            repo_root=repo_root,
            kb_v3_root=kb_v3_root,
            blackboard=blackboard,
            atlas_client=atlas_client,
        )
        for ext_dir in ext_dirs:
            ext_registry.load_dir(ext_dir, ext_ctx)
    lean_max_concurrency = max(1, int(os.environ.get("PM1227_LEAN_MAX_CONCURRENCY", "1") or "1"))
    return Research1227App(
        pm_client=pm_client,
        atlas_client=atlas_client,
        kb_v3_root=kb_v3_root,
        blackboard=blackboard,
        telemetry_path=telemetry_path,
        lean_max_concurrency=lean_max_concurrency,
        extension_registry=ext_registry,
        repo_root=repo_root,
    )


def serve_stdio(app: Research1227App) -> int:
    try:
        for line in sys.stdin:
            stripped = line.strip()
            if not stripped:
                continue
            try:
                msg = json.loads(stripped)
            except json.JSONDecodeError as exc:
                resp = {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32700, "message": f"Parse error: {exc}"},
                }
            else:
                resp = app.handle_jsonrpc(msg)
            if resp is not None:
                sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
                sys.stdout.flush()
    finally:
        if app.atlas_client is not None:
            app.atlas_client.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(serve_stdio(build_app_from_env()))
