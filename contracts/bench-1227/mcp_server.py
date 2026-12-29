#!/usr/bin/env python3
"""1227 数学研究台（V3.0）轻量化 MCP Server（stdio JSON-RPC 2.0）。

只暴露 24 个中立核心工具（10 个工作台/检索/验真接口 + 13 个综合大黑板/审稿/指挥部路线评级/工具库接口 + 1 个拓展模块发现接口），并支持按需动态挂载 `ext_*` 拓展工具，零重型决策引擎依赖：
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
from blackboard import BlackboardStore, resolve_kb_repo_dir  # noqa: E402
from extensions import ExtensionContext, ExtensionRegistry, resolve_extension_dirs  # noqa: E402
from handoff import handoff_from_dict, review_pm_handoff  # noqa: E402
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
        "description": "非作者独立复核。只有 Host 已核验且本地按冻结工单重编通过的 Lean 叶子才能晋级 verified。",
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
                "lean_receipt": {"type": "object", "description": "仅兼容旧调用。不会采用调用方自报的核验结果。"},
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
    {
        "name": "pm1227_blackboard_overview",
        "description": "读取大黑板置顶核心视图（状态统计、开放悬赏、已核验基石、活跃路线、死路墓碑与精确 GitHub 索引链接），不返回长正文。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "max_items": {"type": "integer", "minimum": 1, "maximum": 30},
            },
        },
    },
    {
        "name": "pm1227_blackboard_claim",
        "description": "按 explorer/refuter/formalizer/synthesizer 四种生态位异步认领大黑板悬赏任务（带锁防撞单 + 自动回收过期租约）。",
        "inputSchema": {
            "type": "object",
            "required": ["bounty_id", "agent_id", "role"],
            "properties": {
                "bounty_id": {"type": "string"},
                "agent_id": {"type": "string"},
                "role": {"type": "string"},
                "ttl_minutes": {"type": "integer", "minimum": 5, "maximum": 1440},
            },
        },
    },
    {
        "name": "pm1227_blackboard_release",
        "description": "认领者主动退单或编辑部强制释放悬赏，使其恢复为 open 状态。",
        "inputSchema": {
            "type": "object",
            "required": ["bounty_id", "actor_id"],
            "properties": {
                "bounty_id": {"type": "string"},
                "actor_id": {"type": "string"},
                "reason": {"type": "string"},
                "force": {"type": "boolean"},
            },
        },
    },
    {
        "name": "pm1227_blackboard_list_drafts",
        "description": "列出独立大仓 `kb/v3/_drafts/` 待审草稿队列摘要（不返回大段正文）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "minimum": 1, "maximum": 100},
            },
        },
    },
    {
        "name": "pm1227_blackboard_review",
        "description": "脱离完整 ProofMesh Host 的纯黑板非作者独立复核（严禁自审；支持 Lean 4.36.0 核验晋级 verified、证伪立墓碑并传播 needs_recheck）。",
        "inputSchema": {
            "type": "object",
            "required": ["entry_id", "reviewer_id", "decision", "note"],
            "properties": {
                "entry_id": {"type": "string"},
                "reviewer_id": {"type": "string"},
                "decision": {"type": "string", "enum": ["accepted", "needs_revision", "refuted"]},
                "note": {"type": "string"},
                "target_category": {"type": "string"},
                "refutes_entry_id": {"type": "string"},
                "lean_source": {"type": "string"},
                "lean_declaration": {"type": "string"},
                "bounty_action": {"type": "string", "enum": ["complete", "reopen"]},
                "refresh_atlas": {"type": "boolean"},
            },
        },
    },
    {
        "name": "pm1227_blackboard_post",
        "description": "向独立知识大仓 `kb/v3/_drafts/` 投递结构化六字段卡片（强制 draft 门卫，返回 GitHub 链接）。",
        "inputSchema": {
            "type": "object",
            "required": ["entry_id", "category", "author_id", "goal", "findings", "barriers"],
            "properties": {
                "entry_id": {"type": "string"},
                "category": {"type": "string"},
                "author_id": {"type": "string"},
                "title": {"type": "string"},
                "goal": {"type": "string"},
                "findings": {"type": "string"},
                "barriers": {"type": "string"},
                "assumptions": {"type": "array", "items": {"type": "string"}},
                "evidence": {"type": "array", "items": {"type": "string"}},
                "next_steps": {"type": "array", "items": {"type": "string"}},
                "depends_on": {"type": "array", "items": {"type": "string"}},
                "refutes": {"type": "array", "items": {"type": "string"}},
                "bounty_id": {"type": "string"},
            },
        },
    },
    {
        "name": "pm1227_blackboard_curate",
        "description": "轻量编辑部周期性“擦黑板”：回收过期租约、增删悬赏、汇总最新正式卡片并刷新置顶 `BLACKBOARD.md`。",
        "inputSchema": {
            "type": "object",
            "required": ["editor_id"],
            "properties": {
                "editor_id": {"type": "string"},
                "note": {"type": "string"},
                "add_bounties": {"type": "array", "items": {"type": "object"}},
                "close_bounty_ids": {"type": "array", "items": {"type": "string"}},
            },
        },
    },
    {
        "name": "pm1227_tools_list",
        "description": "列出独立大仓第三方风格工具注册表（`tools/registry.json`）及 GitHub 源码索引链接。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "category": {"type": "string"},
            },
        },
    },
    {
        "name": "pm1227_extensions_list",
        "description": "查看当前已加载的拓展模块、动态注册的 `ext_*` 工具、加载错误及启用说明。",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "pm1227_board_post",
        "description": "向多频道综合大黑板发帖（交换证明思路 idea、数学洞察 insight、路线评估 assessment、卡点求助 question、阶段交接 handoff）。",
        "inputSchema": {
            "type": "object",
            "required": ["channel", "author_id", "title", "content"],
            "properties": {
                "channel": {"type": "string", "enum": ["idea", "insight", "assessment", "question", "handoff"]},
                "author_id": {"type": "string"},
                "title": {"type": "string"},
                "content": {"type": "string"},
                "route_id": {"type": "string"},
                "refs": {"type": "array", "items": {"type": "string"}},
            },
        },
    },
    {
        "name": "pm1227_board_list",
        "description": "按频道或路线倒序查询多频道大黑板交流记录。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "channel": {"type": "string", "enum": ["idea", "insight", "assessment", "question", "handoff"]},
                "route_id": {"type": "string"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100},
            },
        },
    },
    {
        "name": "pm1227_route_assess",
        "description": "对某条数学路线提交独立评估（support / concern / unreasonable）；按 agent_id 去重防刷票，不合理达到阈值自动降权或预警。",
        "inputSchema": {
            "type": "object",
            "required": ["route_id", "agent_id", "stance", "rationale"],
            "properties": {
                "route_id": {"type": "string"},
                "agent_id": {"type": "string"},
                "stance": {"type": "string", "enum": ["support", "concern", "unreasonable"]},
                "rationale": {"type": "string"},
                "evidence": {"type": "array", "items": {"type": "string"}},
            },
        },
    },
    {
        "name": "pm1227_hq_route_manage",
        "description": "指挥部权限：创建/更新数学路线（upsert）或人工校准权重、冻结、恢复路线（set_weight）。",
        "inputSchema": {
            "type": "object",
            "required": ["action", "route_id", "hq_id"],
            "properties": {
                "action": {"type": "string", "enum": ["upsert", "set_weight"]},
                "route_id": {"type": "string"},
                "hq_id": {"type": "string"},
                "title": {"type": "string"},
                "summary": {"type": "string"},
                "initial_weight": {"type": "integer", "minimum": 0, "maximum": 100},
                "tags": {"type": "array", "items": {"type": "string"}},
                "weight": {"type": "integer", "minimum": 0, "maximum": 100},
                "status": {"type": "string", "enum": ["active", "downgraded", "pending_freeze", "frozen"]},
                "reason": {"type": "string"},
            },
        },
    },
    {
        "name": "pm1227_hq_evaluate",
        "description": "指挥部权限：周期性全局评估所有数学路线（reviewed +8 / verified +15 幂等加权，停滞且存疑路线衰减 -10）。",
        "inputSchema": {
            "type": "object",
            "required": ["hq_id"],
            "properties": {
                "hq_id": {"type": "string"},
                "stale_days": {"type": "integer", "minimum": 1, "maximum": 60},
                "note": {"type": "string"},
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
        meta: dict[str, Any] | None = None,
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
        if meta:
            for k in ("agent_id", "model_id", "input_tokens", "output_tokens", "baton_id", "role"):
                if k in meta and meta[k] is not None:
                    event[k] = meta[k]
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
        blackboard: BlackboardStore | None = None,
        telemetry_path: str | Path | None = None,
        lean_command: list[str] | None = None,
        lean_max_concurrency: int = 2,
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
        self.lean_max_concurrency = max(1, int(lean_max_concurrency))
        self._lean_semaphore = threading.Semaphore(self.lean_max_concurrency)
        self.extension_ctx = ExtensionContext(
            repo_root=self.repo_root,
            kb_v3_root=self.kb_v3_root or (self.repo_root / "kb" / "v3"),
            blackboard=self.blackboard,
            atlas_client=self.atlas_client,
        )
        self.extension_registry = extension_registry or ExtensionRegistry()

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
                # 服务端失败时不生成草稿或正式文档。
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
                receipt, saved = handoff.submit_pm_delivery(pm, record, self.kb_v3_root)
                draft_path = str(saved) if saved is not None else None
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
                for flag in ("statement_false", "sync_knowledge", "refresh_atlas"):
                    if type(args.get(flag, False)) is not bool:
                        raise ValueError(f"{flag} must be boolean")
                if reviewer_id == author_id:
                    raise pm_bridge.BridgeError("self-review forbidden", error_code="self_review_forbidden")
                review = {
                    "project_id": str(args["project_id"]),
                    "delivery_id": str(args["delivery_id"]),
                    "version": int(args["version"]),
                    "decision": decision,
                    "note": note,
                    "reviewer_id": reviewer_id,
                    "author_id": author_id,
                    "statement_false": args.get("statement_false", False)
                    or (decision == "needs_revision" and pm_bridge.is_statement_false_note(note)),
                }
                entry_id = args.get("entry_id")
                if args.get("sync_knowledge") and (not entry_id or self.kb_v3_root is None):
                    raise ValueError("sync_knowledge requires entry_id and a configured KB")
                if entry_id and self.kb_v3_root is not None and not pm.dry_run:
                    # Never pass reviewer's lean_receipt through as verification evidence.
                    out = review_pm_handoff(
                        pm,
                        self.kb_v3_root,
                        str(entry_id),
                        **review,
                        sync_knowledge=args.get("sync_knowledge", False),
                        lean_command=self.lean_command,
                    )
                    if args.get("refresh_atlas") and self.atlas_client is not None:
                        out["atlas_stats"] = self.atlas_client.refresh()
                else:
                    out = pm.review_delivery(**review)
                self.telemetry.record(
                    tool=name,
                    ok=True,
                    duration_ms=(time.perf_counter() - t0) * 1000.0,
                )
                return _mcp_tool_result(out)

            if name == "pm1227_lean_verify":
                timeout_secs = float(args.get("timeout_secs", DEFAULT_LEAN_TIMEOUT_SECS))
                with self._lean_semaphore:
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
                    meta=meta,
                )
                return _mcp_tool_result(res, is_error=not ok)

            if name == "pm1227_blackboard_overview":
                res = self._require_blackboard().overview(max_items=int(args.get("max_items", 8)))
                self.telemetry.record(tool=name, ok=True, duration_ms=(time.perf_counter() - t0) * 1000.0, meta=meta)
                return _mcp_tool_result(res)

            if name == "pm1227_blackboard_claim":
                res = self._require_blackboard().claim_bounty(
                    str(args["bounty_id"]),
                    str(args["agent_id"]),
                    str(args["role"]),
                    ttl_minutes=int(args.get("ttl_minutes", 90)),
                )
                self.telemetry.record(tool=name, ok=True, duration_ms=(time.perf_counter() - t0) * 1000.0, meta=meta)
                return _mcp_tool_result(res)

            if name == "pm1227_blackboard_release":
                res = self._require_blackboard().release_bounty(
                    str(args["bounty_id"]),
                    str(args["actor_id"]),
                    reason=str(args.get("reason") or ""),
                    force=bool(args.get("force", False)),
                )
                self.telemetry.record(tool=name, ok=True, duration_ms=(time.perf_counter() - t0) * 1000.0, meta=meta)
                return _mcp_tool_result(res)

            if name == "pm1227_blackboard_list_drafts":
                res = self._require_blackboard().list_drafts(limit=int(args.get("limit", 30)))
                self.telemetry.record(tool=name, ok=True, duration_ms=(time.perf_counter() - t0) * 1000.0, meta=meta)
                return _mcp_tool_result(res)

            if name == "pm1227_blackboard_review":
                bb = self._require_blackboard()
                has_lean = args.get("lean_source") is not None or args.get("lean_declaration") is not None
                if has_lean:
                    with self._lean_semaphore:
                        res = bb.review_draft(
                            str(args["entry_id"]),
                            str(args["reviewer_id"]),
                            str(args["decision"]),
                            str(args["note"]),
                            target_category=args.get("target_category"),
                            refutes_entry_id=args.get("refutes_entry_id"),
                            lean_source=args.get("lean_source"),
                            lean_declaration=args.get("lean_declaration"),
                            lean_command=self.lean_command,
                            bounty_action=args.get("bounty_action"),
                        )
                else:
                    res = bb.review_draft(
                        str(args["entry_id"]),
                        str(args["reviewer_id"]),
                        str(args["decision"]),
                        str(args["note"]),
                        target_category=args.get("target_category"),
                        refutes_entry_id=args.get("refutes_entry_id"),
                        bounty_action=args.get("bounty_action"),
                    )
                if args.get("refresh_atlas", True) and res.get("trust_state") != "draft" and self.atlas_client is not None:
                    res["atlas_stats"] = self.atlas_client.refresh()
                self.telemetry.record(tool=name, ok=True, duration_ms=(time.perf_counter() - t0) * 1000.0, meta=meta)
                return _mcp_tool_result(res)

            if name == "pm1227_blackboard_post":
                res = self._require_blackboard().post_card(
                    entry_id=str(args["entry_id"]),
                    category=str(args["category"]),
                    author_id=str(args["author_id"]),
                    title=args.get("title"),
                    goal=str(args["goal"]),
                    findings=str(args["findings"]),
                    barriers=str(args["barriers"]),
                    assumptions=args.get("assumptions"),
                    evidence=args.get("evidence"),
                    next_steps=args.get("next_steps"),
                    depends_on=args.get("depends_on"),
                    refutes=args.get("refutes"),
                    bounty_id=args.get("bounty_id"),
                )
                self.telemetry.record(tool=name, ok=True, duration_ms=(time.perf_counter() - t0) * 1000.0, meta=meta)
                return _mcp_tool_result(res)

            if name == "pm1227_blackboard_curate":
                res = self._require_blackboard().curate_digest(
                    editor_id=str(args["editor_id"]),
                    note=str(args.get("note") or ""),
                    add_bounties=args.get("add_bounties"),
                    close_bounty_ids=args.get("close_bounty_ids"),
                )
                self.telemetry.record(tool=name, ok=True, duration_ms=(time.perf_counter() - t0) * 1000.0, meta=meta)
                return _mcp_tool_result(res)

            if name == "pm1227_tools_list":
                res = self._require_blackboard().list_tools(category=args.get("category"))
                self.telemetry.record(tool=name, ok=True, duration_ms=(time.perf_counter() - t0) * 1000.0, meta=meta)
                return _mcp_tool_result(res)

            if name == "pm1227_extensions_list":
                res = self.extension_registry.describe()
                self.telemetry.record(tool=name, ok=True, duration_ms=(time.perf_counter() - t0) * 1000.0, meta=meta)
                return _mcp_tool_result(res)

            if name == "pm1227_board_post":
                res = self._require_blackboard().post_board_message(
                    channel=str(args["channel"]),
                    author_id=str(args["author_id"]),
                    title=str(args["title"]),
                    content=str(args["content"]),
                    route_id=args.get("route_id"),
                    refs=args.get("refs"),
                )
                self.telemetry.record(tool=name, ok=True, duration_ms=(time.perf_counter() - t0) * 1000.0, meta=meta)
                return _mcp_tool_result(res)

            if name == "pm1227_board_list":
                res = self._require_blackboard().list_board_messages(
                    channel=args.get("channel"),
                    route_id=args.get("route_id"),
                    limit=int(args.get("limit", 20)),
                )
                self.telemetry.record(tool=name, ok=True, duration_ms=(time.perf_counter() - t0) * 1000.0, meta=meta)
                return _mcp_tool_result(res)

            if name == "pm1227_route_assess":
                res = self._require_blackboard().assess_route(
                    route_id=str(args["route_id"]),
                    agent_id=str(args["agent_id"]),
                    stance=str(args["stance"]),
                    rationale=str(args["rationale"]),
                    evidence=args.get("evidence"),
                )
                self.telemetry.record(tool=name, ok=True, duration_ms=(time.perf_counter() - t0) * 1000.0, meta=meta)
                return _mcp_tool_result(res)

            if name == "pm1227_hq_route_manage":
                bb = self._require_blackboard()
                act = str(args["action"]).strip().lower()
                if act == "upsert":
                    res = bb.upsert_route(
                        route_id=str(args["route_id"]),
                        title=str(args.get("title") or args["route_id"]),
                        summary=str(args.get("summary") or ""),
                        actor_id=str(args["hq_id"]),
                        initial_weight=int(args.get("initial_weight", 50)),
                        tags=args.get("tags"),
                    )
                elif act == "set_weight":
                    res = bb.hq_set_route_weight(
                        route_id=str(args["route_id"]),
                        hq_id=str(args["hq_id"]),
                        weight=int(args["weight"]) if args.get("weight") is not None else None,
                        status=args.get("status"),
                        reason=str(args.get("reason") or ""),
                    )
                else:
                    raise ValueError(f"未知 action：{act!r}，可选 ('upsert', 'set_weight')")
                self.telemetry.record(tool=name, ok=True, duration_ms=(time.perf_counter() - t0) * 1000.0, meta=meta)
                return _mcp_tool_result(res)

            if name == "pm1227_hq_evaluate":
                res = self._require_blackboard().hq_evaluate_routes(
                    hq_id=str(args["hq_id"]),
                    stale_days=int(args.get("stale_days", 3)),
                    note=str(args.get("note") or ""),
                )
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

            self.telemetry.record(
                tool=name,
                ok=False,
                duration_ms=(time.perf_counter() - t0) * 1000.0,
                error_category="unknown_tool",
                error_message=f"未知工具：{name}",
                meta=meta,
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
                meta=meta,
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
                meta=meta,
            )
            return _mcp_tool_result(
                {"ok": False, "error": err_cat, "message": str(exc)},
                is_error=True,
            )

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
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {"tools": TOOL_SPECS + self.extension_registry.tool_specs()},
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
    lean_max_concurrency = max(1, int(os.environ.get("PM1227_LEAN_MAX_CONCURRENCY", "2") or "2"))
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
