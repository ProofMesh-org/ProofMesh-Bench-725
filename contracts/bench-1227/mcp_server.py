#!/usr/bin/env python3
"""1227 数学研究台（V3.0）轻量化 MCP Server（stdio JSON-RPC 2.0）。

只暴露 10 个中立核心工具，零重型决策引擎依赖：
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

import json
import os
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_THIS_DIR = Path(__file__).resolve().parent
_PM_BRIDGE_DIR = _THIS_DIR.parent / "pm-bridge"
for _p in (str(_THIS_DIR), str(_PM_BRIDGE_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import client as pm_bridge  # noqa: E402
from atlas_client import ResidentAtlasClient  # noqa: E402
from handoff import check_pm_draft, handoff_from_dict, promote_draft_to_kb_v3  # noqa: E402
from verifier import DEFAULT_LEAN_TIMEOUT_SECS, three_way_replay, verify_lean_source  # noqa: E402

MCP_PROTOCOL_VERSION = "2024-11-05"
SERVER_INFO = {"name": "proofmesh-research-1227", "version": "3.0.0"}

TOOL_SPECS: list[dict[str, Any]] = [
    {
        "name": "pm1227_atlas_query",
        "description": "使用 Rust 常驻倒排引擎检索 Lean 声明、kb/v3/ 知识文档与障碍账本（返回四态与严格条件标签）。",
        "inputSchema": {
            "type": "object",
            "required": ["query"],
            "properties": {
                "query": {"type": "string"},
                "kind": {"type": "string"},
                "conditionality": {"type": "string"},
                "slot": {"type": "string"},
                "tag": {"type": "string"},
                "assumption": {"type": "string"},
                "primitive_only": {"type": "boolean"},
                "unconditional_only": {"type": "boolean"},
                "include_barriers": {"type": "boolean"},
                "include_drafts": {"type": "boolean"},
                "min_trust": {"type": "string", "enum": ["draft", "reviewed", "verified"]},
                "limit": {"type": "integer", "minimum": 1, "maximum": 50},
            },
        },
    },
    {
        "name": "pm1227_atlas_refresh",
        "description": "增量刷新 pm-atlas 内存索引（跳过 `_drafts/`，原子切换读视图并返回真实端到端耗时）。",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "pm1227_pm_list_work",
        "description": "查询 ProofMesh v4 项目下的工单列表。",
        "inputSchema": {
            "type": "object",
            "required": ["project_id"],
            "properties": {
                "project_id": {"type": "string"},
                "claimable": {"type": "boolean"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 50},
                "after": {"type": "string"},
            },
        },
    },
    {
        "name": "pm1227_pm_get_work",
        "description": "读取 ProofMesh 工单完整详情（含 spec、source/sources[] 与近期 events）。",
        "inputSchema": {
            "type": "object",
            "required": ["project_id", "work_id"],
            "properties": {
                "project_id": {"type": "string"},
                "work_id": {"type": "string"},
            },
        },
    },
    {
        "name": "pm1227_pm_get_delivery",
        "description": "读取 ProofMesh 上游交付原文、摘要与复核状态（支持零聊天记录接棒）。",
        "inputSchema": {
            "type": "object",
            "required": ["project_id", "delivery_id"],
            "properties": {
                "project_id": {"type": "string"},
                "delivery_id": {"type": "string"},
            },
        },
    },
    {
        "name": "pm1227_pm_create_work",
        "description": "创建或派生 ProofMesh 工单（支持单来源 source 或最多 64 项 sources[] 多合一，可跨研究台/证明台）。",
        "inputSchema": {
            "type": "object",
            "required": ["project_id", "work_id", "bench_id", "manifest_version", "kind", "title", "spec"],
            "properties": {
                "project_id": {"type": "string"},
                "work_id": {"type": "string"},
                "bench_id": {"type": "string"},
                "manifest_version": {"type": "string"},
                "kind": {"type": "string"},
                "title": {"type": "string"},
                "spec": {"type": "object"},
                "source": {"type": "object"},
                "sources": {"type": "array", "items": {"type": "object"}},
            },
        },
    },
    {
        "name": "pm1227_pm_claim",
        "description": "认领 ProofMesh 项目工单租约。",
        "inputSchema": {
            "type": "object",
            "required": ["project_id", "work_id", "work_version", "expected_epoch"],
            "properties": {
                "project_id": {"type": "string"},
                "work_id": {"type": "string"},
                "work_version": {"type": "integer"},
                "expected_epoch": {"type": "integer"},
            },
        },
    },
    {
        "name": "pm1227_pm_submit_handoff",
        "description": "校验 6 字段交接单（强制 draft），先提交 ProofMesh 成功后落盘 `kb/v3/_drafts/`，等待非作者复核晋级。",
        "inputSchema": {
            "type": "object",
            "required": [
                "project_id",
                "work_id",
                "work_version",
                "lease_epoch",
                "request_id",
                "entry_id",
                "handoff",
            ],
            "properties": {
                "project_id": {"type": "string"},
                "work_id": {"type": "string"},
                "work_version": {"type": "integer"},
                "lease_epoch": {"type": "integer"},
                "request_id": {"type": "string"},
                "entry_id": {"type": "string"},
                "handoff": {"type": "object"},
                "category": {"type": "string"},
            },
        },
    },
    {
        "name": "pm1227_pm_review",
        "description": "非作者独立复核 ProofMesh 交付；传入 entry_id 时自动按复核/Lean 回执将草稿晋级入正式 `kb/v3/`。",
        "inputSchema": {
            "type": "object",
            "required": [
                "project_id",
                "delivery_id",
                "version",
                "decision",
                "note",
                "reviewer_id",
                "author_id",
            ],
            "properties": {
                "project_id": {"type": "string"},
                "delivery_id": {"type": "string"},
                "version": {"type": "integer"},
                "decision": {"type": "string", "enum": ["accepted", "needs_revision"]},
                "note": {"type": "string"},
                "reviewer_id": {"type": "string"},
                "author_id": {"type": "string"},
                "statement_false": {"type": "boolean"},
                "entry_id": {"type": "string"},
                "lean_receipt": {"type": "object"},
                "sync_knowledge": {"type": "boolean"},
                "refresh_atlas": {"type": "boolean"},
            },
        },
    },
    {
        "name": "pm1227_lean_verify",
        "description": "按需执行 Lean 4.36.0 单文件内核验证；传入 removed_source 时执行三路重放依赖归因。",
        "inputSchema": {
            "type": "object",
            "required": ["source", "declaration"],
            "properties": {
                "source": {"type": "string"},
                "declaration": {"type": "string"},
                "removed_source": {"type": "string"},
                "replacement_source": {"type": "string"},
                "timeout_secs": {"type": "number"},
            },
        },
    },
]


class TelemetryLogger:
    """全量无截断 JSONL 遥测记录器（覆盖所有成功、业务拒绝与内部异常）。"""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()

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
    ) -> None:
        event: dict[str, Any] = {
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
        raw = (json.dumps(event, ensure_ascii=False) + "\n").encode("utf-8")
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("ab") as f:
                f.write(raw)
                f.flush()


def _mcp_tool_result(payload: dict[str, Any], *, is_error: bool = False) -> dict[str, Any]:
    return {
        "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}],
        "isError": is_error,
    }


class Research1227App:
    """1227 研究台 MCP 工具运行时上下文。"""

    def __init__(
        self,
        *,
        pm_client: pm_bridge.PMBridgeClient | None = None,
        atlas_client: ResidentAtlasClient | None = None,
        kb_v3_root: str | Path | None = None,
        telemetry_path: str | Path | None = None,
        lean_command: list[str] | None = None,
    ) -> None:
        self.pm_client = pm_client
        self.atlas_client = atlas_client
        self.kb_v3_root = Path(kb_v3_root) if kb_v3_root else None
        self.telemetry = TelemetryLogger(Path(telemetry_path or "telemetry_calls.jsonl"))
        self.lean_command = lean_command

    def _require_pm(self) -> pm_bridge.PMBridgeClient:
        if self.pm_client is None:
            raise RuntimeError("未配置 ProofMesh 客户端（请设置 PM_BASE_URL 或启用 dry-run）")
        return self.pm_client

    def _require_atlas(self) -> ResidentAtlasClient:
        if self.atlas_client is None:
            raise RuntimeError("未配置常驻 pm-atlas 客户端")
        return self.atlas_client

    def call_tool(self, name: str, arguments: dict[str, Any] | None) -> dict[str, Any]:
        args = dict(arguments or {})
        t0 = time.perf_counter()
        retrieval_status: str | None = None
        try:
            if name == "pm1227_atlas_query":
                res = self._require_atlas().query(
                    str(args["query"]),
                    kind=args.get("kind"),
                    conditionality=args.get("conditionality"),
                    slot=args.get("slot"),
                    tag=args.get("tag"),
                    assumption=args.get("assumption"),
                    primitive_only=bool(args.get("primitive_only", False)),
                    unconditional_only=bool(args.get("unconditional_only", False)),
                    include_barriers=bool(args.get("include_barriers", True)),
                    include_drafts=bool(args.get("include_drafts", False)),
                    min_trust=args.get("min_trust"),
                    limit=int(args.get("limit", 10)),
                )
                retrieval_status = str(res.get("retrieval_status") or "query_failed")
                ok = bool(res.get("ok", False))
                self.telemetry.record(
                    tool=name,
                    ok=ok,
                    duration_ms=(time.perf_counter() - t0) * 1000.0,
                    error_category="none" if ok else "atlas_error",
                    retrieval_status=retrieval_status,
                )
                return _mcp_tool_result(res, is_error=not ok)

            if name == "pm1227_atlas_refresh":
                res = self._require_atlas().refresh()
                ok = bool(res.get("ok", False))
                self.telemetry.record(
                    tool=name,
                    ok=ok,
                    duration_ms=(time.perf_counter() - t0) * 1000.0,
                    error_category="none" if ok else "atlas_error",
                )
                return _mcp_tool_result(res, is_error=not ok)

            if name == "pm1227_pm_list_work":
                res = self._require_pm().list_work(
                    str(args["project_id"]),
                    claimable=bool(args.get("claimable", False)),
                    limit=int(args.get("limit", 20)),
                    after=args.get("after"),
                )
                self.telemetry.record(
                    tool=name,
                    ok=True,
                    duration_ms=(time.perf_counter() - t0) * 1000.0,
                )
                return _mcp_tool_result(res)

            if name == "pm1227_pm_get_work":
                res = self._require_pm().get_work(
                    str(args["project_id"]),
                    str(args["work_id"]),
                )
                self.telemetry.record(
                    tool=name,
                    ok=True,
                    duration_ms=(time.perf_counter() - t0) * 1000.0,
                )
                return _mcp_tool_result(res)

            if name == "pm1227_pm_get_delivery":
                res = self._require_pm().get_delivery(
                    str(args["project_id"]),
                    str(args["delivery_id"]),
                )
                self.telemetry.record(
                    tool=name,
                    ok=True,
                    duration_ms=(time.perf_counter() - t0) * 1000.0,
                )
                return _mcp_tool_result(res)

            if name == "pm1227_pm_create_work":
                res = self._require_pm().create_work(
                    project_id=str(args["project_id"]),
                    work_id=str(args["work_id"]),
                    bench_id=str(args["bench_id"]),
                    manifest_version=str(args["manifest_version"]),
                    kind=str(args["kind"]),
                    title=str(args["title"]),
                    spec=dict(args["spec"]),
                    source=args.get("source"),
                    sources=args.get("sources"),
                )
                self.telemetry.record(
                    tool=name,
                    ok=True,
                    duration_ms=(time.perf_counter() - t0) * 1000.0,
                )
                return _mcp_tool_result(res)

            if name == "pm1227_pm_claim":
                res = self._require_pm().claim_work(
                    str(args["project_id"]),
                    str(args["work_id"]),
                    work_version=int(args["work_version"]),
                    expected_epoch=int(args["expected_epoch"]),
                )
                self.telemetry.record(
                    tool=name,
                    ok=True,
                    duration_ms=(time.perf_counter() - t0) * 1000.0,
                )
                return _mcp_tool_result(res)

            if name == "pm1227_pm_submit_handoff":
                pm = self._require_pm()
                entry_id = str(args["entry_id"])
                # 强制剥离 Agent 自报可信等级，一律作为 draft 提交。
                handoff = handoff_from_dict(args["handoff"], allow_trusted_state=False)
                category = args.get("category")
                # 安全提交顺序：先提交 ProofMesh 成功拿到回执，再落盘 `_drafts/`。
                # 若服务端失败，本地 `_drafts/` 与正式 `kb/v3/` 均零文件写入。
                record = handoff.prepare_pm_delivery(
                    pm,
                    entry_id=entry_id,
                    category=category,
                    project_id=str(args["project_id"]),
                    work_id=str(args["work_id"]),
                    work_version=int(args["work_version"]),
                    lease_epoch=int(args["lease_epoch"]),
                    request_id=str(args["request_id"]),
                )
                receipt = pm.submit_delivery(record)

                draft_path: str | None = None
                if self.kb_v3_root is not None:
                    saved = handoff.save_draft(
                        self.kb_v3_root,
                        entry_id,
                        category=category,
                        delivery_receipt=receipt,
                    )
                    draft_path = str(saved)

                out = {
                    "ok": True,
                    "entry_id": entry_id,
                    "trust_state": "draft",
                    "draft_path": draft_path,
                    "receipt": receipt,
                }
                self.telemetry.record(
                    tool=name,
                    ok=True,
                    duration_ms=(time.perf_counter() - t0) * 1000.0,
                    extra={"entry_id": entry_id, "delivery_kind": handoff.delivery_kind, "trust_state": "draft"},
                )
                return _mcp_tool_result(out)

            if name == "pm1227_pm_review":
                pm = self._require_pm()
                decision = str(args["decision"])
                note = str(args["note"])
                reviewer_id = str(args["reviewer_id"])
                author_id = str(args["author_id"])
                statement_false = bool(args.get("statement_false", False)) or (
                    decision == "needs_revision" and pm_bridge.is_statement_false_note(note)
                )
                entry_id = args.get("entry_id")
                draft = None
                if entry_id and self.kb_v3_root is not None and not pm.dry_run:
                    # v4 复核不可改判，先核对待晋级草稿，不能只信调用方传来的 entry_id。
                    delivery = pm.get_delivery(str(args["project_id"]), str(args["delivery_id"]))
                    draft = check_pm_draft(
                        self.kb_v3_root, str(entry_id), delivery, author_id, int(args["version"]),
                    )
                res = pm.review_delivery(
                    project_id=str(args["project_id"]),
                    delivery_id=str(args["delivery_id"]),
                    version=int(args["version"]),
                    decision=decision,
                    note=note,
                    reviewer_id=reviewer_id,
                    author_id=author_id,
                    statement_false=statement_false,
                )
                promoted_path: str | None = None
                knowledge_receipt: dict[str, Any] | None = None
                atlas_stats: dict[str, Any] | None = None
                if draft is not None and self.kb_v3_root is not None:
                    if (
                        res.get("delivery_id") != delivery["delivery_id"]
                        or res.get("version") != delivery["version"]
                        or res.get("reviewer_id") != reviewer_id
                        or res.get("review_status") != decision
                    ):
                        raise ValueError("PM 复核回执不匹配，拒绝晋级")
                    promoted = promote_draft_to_kb_v3(
                        self.kb_v3_root,
                        str(entry_id),
                        decision=decision,
                        reviewer_id=reviewer_id,
                        author_id=author_id,
                        review_note=note,
                        statement_false=statement_false,
                        lean_receipt=args.get("lean_receipt"),
                        review_receipt=res,
                        expected_draft=draft,
                    )
                    promoted_path = str(promoted)
                    # 仅已进入正式 kb/v3/（reviewed / verified / refuted）的条目才允许同步 /knowledge。
                    if bool(args.get("sync_knowledge", False)) and promoted.parent.name != "_drafts":
                        promoted_doc = json.loads(promoted.read_text(encoding="utf-8"))
                        ke = handoff_from_dict(promoted_doc, allow_trusted_state=True).to_pm_knowledge_entry(
                            str(entry_id),
                            category=promoted_doc.get("category"),
                        )
                        knowledge_receipt = pm.record_knowledge(
                            project_id=str(args["project_id"]),
                            **ke,
                        )
                    if bool(args.get("refresh_atlas", False)) and self.atlas_client is not None:
                        atlas_stats = self.atlas_client.refresh()

                out = dict(res)
                if promoted_path is not None:
                    out["promoted_path"] = promoted_path
                if knowledge_receipt is not None:
                    out["knowledge_receipt"] = knowledge_receipt
                if atlas_stats is not None:
                    out["atlas_stats"] = atlas_stats
                self.telemetry.record(
                    tool=name,
                    ok=True,
                    duration_ms=(time.perf_counter() - t0) * 1000.0,
                )
                return _mcp_tool_result(out)

            if name == "pm1227_lean_verify":
                timeout_secs = float(args.get("timeout_secs", DEFAULT_LEAN_TIMEOUT_SECS))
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
                self.telemetry.record(
                    tool=name,
                    ok=ok,
                    duration_ms=(time.perf_counter() - t0) * 1000.0,
                    error_category="none" if ok else "lean_verify_nonpass",
                )
                return _mcp_tool_result(res, is_error=not ok)

            self.telemetry.record(
                tool=name,
                ok=False,
                duration_ms=(time.perf_counter() - t0) * 1000.0,
                error_category="unknown_tool",
                error_message=f"未知工具：{name}",
            )
            return _mcp_tool_result({"ok": False, "error": f"unknown_tool:{name}"}, is_error=True)

        except pm_bridge.BridgeError as exc:
            self.telemetry.record(
                tool=name,
                ok=False,
                duration_ms=(time.perf_counter() - t0) * 1000.0,
                error_category=exc.error_code or "bridge_error",
                retrieval_status=retrieval_status,
                error_message=str(exc),
            )
            return _mcp_tool_result(
                {"ok": False, "error": exc.error_code or "bridge_error", "message": str(exc)},
                is_error=True,
            )
        except Exception as exc:
            err_cat = type(exc).__name__
            self.telemetry.record(
                tool=name,
                ok=False,
                duration_ms=(time.perf_counter() - t0) * 1000.0,
                error_category=err_cat,
                retrieval_status=retrieval_status,
                error_message=str(exc),
            )
            return _mcp_tool_result(
                {"ok": False, "error": err_cat, "message": str(exc)},
                is_error=True,
            )

    def handle_jsonrpc(self, msg: dict[str, Any]) -> dict[str, Any] | None:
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
            return {"jsonrpc": "2.0", "id": msg_id, "result": {"tools": TOOL_SPECS}}
        if method == "tools/call":
            params = msg.get("params") or {}
            res = self.call_tool(str(params.get("name") or ""), params.get("arguments"))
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
    kb_v3_root = Path(os.environ.get("PM1227_KB_V3_ROOT", str(repo_root / "kb" / "v3")))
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
    return Research1227App(
        pm_client=pm_client,
        atlas_client=atlas_client,
        kb_v3_root=kb_v3_root,
        telemetry_path=telemetry_path,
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
