"""Core MCP tool schemas and gateway-only calibration schemas."""

from __future__ import annotations

from typing import Any

import calibration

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
                "include_drafts": {
                    "type": "boolean", "default": False,
                    "description": "仅显式 true 时用剩余名额单列未复核 draft_hits，不计入正式 hits 或检索状态。",
                },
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
                "title": {"type": "string", "description": "卡片标题（上限 240 字符，超长截断时回执返回 title_truncated=true 与原长度）"},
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
                "model_id": {"type": "string"},
                "verification_method": {"type": "string"},
                "evidence_summary": {"type": "string"},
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
        "description": "按 explorer/refuter/formalizer/synthesizer 四种生态位异步认领大黑板悬赏任务（带锁防撞单 + 自动回收过期租约；非 HQ 默认最多同时持有 3 个进行中悬赏）。",
        "inputSchema": {
            "type": "object",
            "required": ["bounty_id", "agent_id", "role"],
            "properties": {
                "bounty_id": {"type": "string"},
                "agent_id": {"type": "string"},
                "role": {"type": "string"},
                "ttl_minutes": {"type": "integer", "minimum": 5, "maximum": 1440, "description": "非 HQ 账号受悬赏默认上限钳制，实际生效值会通过 lease_ttl_minutes 与 ttl_clamped 回显"},
            },
        },
    },
    {
        "name": "pm1227_blackboard_renew",
        "description": "当前认领者凭进度说明或产物引用续租，按原租期滚动延长；非 HQ 连续 3 次未附 artifact_ref 且无绑定草稿的纯文字心跳将暂停无限续约并降为 15 分钟短宽限。",
        "inputSchema": {
            "type": "object",
            "required": ["bounty_id", "agent_id", "expected_generation"],
            "anyOf": [{"required": ["progress_note"]}, {"required": ["artifact_ref"]}],
            "properties": {
                "bounty_id": {"type": "string"},
                "agent_id": {"type": "string"},
                "progress_note": {"type": "string"},
                "artifact_ref": {"type": "string"},
                "expected_generation": {"type": "integer", "minimum": 0, "description": "认领时返回的 claim_generation，重试沿用原值"},
            },
        },
    },
    {
        "name": "pm1227_blackboard_release",
        "description": "认领者主动退单或编辑部强制释放悬赏：未交付（或编辑部强制释放）时恢复 open；若已提交绑定本悬赏的在审交付稿，退单时自动转入 in_review 等待复核，不会退回 open。",
        "inputSchema": {
            "type": "object",
            "required": ["bounty_id", "actor_id"],
            "anyOf": [
                {"required": ["expected_generation"]},
                {"required": ["force"], "properties": {"force": {"const": True}}},
            ],
            "properties": {
                "bounty_id": {"type": "string"},
                "actor_id": {"type": "string"},
                "reason": {"type": "string"},
                "force": {"type": "boolean"},
                "expected_generation": {"type": "integer", "minimum": 0, "description": "认领时返回的 claim_generation，重试沿用原值"},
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
            "required": ["entry_id", "reviewer_id", "decision", "note",
                         "model_id", "verification_method", "evidence_summary"],
            "properties": {
                "entry_id": {"type": "string"},
                "reviewer_id": {"type": "string"},
                "decision": {"type": "string", "enum": ["accepted", "needs_revision", "refuted"]},
                "note": {"type": "string"},
                "model_id": {"type": "string"},
                "verification_method": {"type": "string"},
                "evidence_summary": {"type": "string"},
                "core_route": {"type": "boolean"},
                "counterexample_ref": {"type": "string", "description": "可复现反例的脚本或产物引用"},
                "lemma_gap": {"type": "string", "description": "缺失的具体引理及未满足的前提"},
                "target_category": {"type": "string"},
                "refutes_entry_id": {"type": "string"},
                "lean_source": {"type": "string"},
                "lean_declaration": {"type": "string"},
                "expected_type": {"type": "string", "description": "须与草稿冻结的 target_statement 一致，用于 Lean 内核类型绑定核对"},
                "removed_source": {"type": "string", "description": "可选：删除上游依赖引理后的源码，触发三路重放依赖归因"},
                "replacement_source": {"type": "string", "description": "可选：常规策略替代源码，与 removed_source 配合识别平凡包装"},
                "require_irreplaceable": {"type": "boolean", "description": "可选：为 true 时仅当三路重放判定 verified_irreplaceable 才允许晋级 verified"},
                "bounty_action": {"type": "string", "enum": ["complete", "reopen"], "description": "线上严格模式（PM1227_BOUNTY_ACTION_HQ_ONLY=1）仅限 HQ (can_curate) 使用；普通持证审稿员请省略此字段"},
                "allow_post_promotion_append": {"type": "boolean", "description": "若草稿刚好已被他人晋级为正式卡，设为 true 可将本次独立复核追加到该正式卡 review_history 避免重复劳动"},
                "refresh_atlas": {"type": "boolean"},
            },
        },
    },
    {
        "name": "pm1227_blackboard_get_draft",
        "description": "读取 `kb/v3/_drafts/<entry_id>.json` 待审草稿全文（若已晋级为正式卡，则自动返回 status=promoted 与正式卡内容及 get_card 指引）。",
        "inputSchema": {
            "type": "object",
            "required": ["entry_id"],
            "properties": {
                "entry_id": {"type": "string"},
            },
        },
    },
    {
        "name": "pm1227_blackboard_get_card",
        "description": "读取已晋级正式卡片 `kb/v3/<category>/<entry_id>.json` 全文 JSON（解决网关 auto_push=false 时 GitHub 尚无原文的问题）。",
        "inputSchema": {
            "type": "object",
            "required": ["entry_id"],
            "properties": {
                "entry_id": {"type": "string"},
            },
        },
    },
    {
        "name": "pm1227_blackboard_withdraw_draft",
        "description": "原作者或指挥部撤回未晋级草稿（立即释放待审配额）。",
        "inputSchema": {
            "type": "object",
            "required": ["entry_id"],
            "properties": {
                "entry_id": {"type": "string"},
                "actor_id": {"type": "string"},
                "reason": {"type": "string"},
            },
        },
    },
    {
        "name": "pm1227_blackboard_claim_review",
        "description": "持证审稿员登记或释放轻量审稿意向软锁（默认 15 分钟；传 ttl_minutes=0 可主动释放软锁），list_drafts 将展示 under_review_by 与 awaiting_author_revision 避免重复深算。",
        "inputSchema": {
            "type": "object",
            "required": ["entry_id"],
            "properties": {
                "entry_id": {"type": "string"},
                "reviewer_id": {"type": "string"},
                "ttl_minutes": {"type": "integer", "minimum": 0, "maximum": 60, "default": 15, "description": "0 表示主动释放当前软锁；5–60 表示登记/续锁分钟数"},
                "note": {"type": "string"},
            },
        },
    },
    {
        "name": "pm1227_blackboard_post",
        "description": "向独立知识大仓 `kb/v3/_drafts/` 投递结构化六字段卡片（强制 draft 门卫）。绑定本人当前认领时必须提供 expected_generation。网关非 HQ 账号默认单人待审上限 3 条且 `evidence` 至少须含 1 条可核验实质依据；半成品灵感请发讨论频道。",
        "inputSchema": {
            "type": "object",
            "required": ["entry_id", "category", "author_id", "goal", "findings", "barriers"],
            "properties": {
                "entry_id": {"type": "string"},
                "category": {
                    "type": "string",
                    "enum": [
                        "problems", "routes", "lemmas", "conjectures", "barriers",
                        "counterexamples", "experiments", "tools", "references", "handoffs",
                    ],
                },
                "author_id": {"type": "string"},
                "title": {"type": "string", "description": "卡片标题（上限 240 字符，超长截断时回执返回 title_truncated=true 与原长度）"},
                "goal": {"type": "string"},
                "findings": {"type": "string"},
                "barriers": {"type": "string"},
                "assumptions": {"type": "array", "items": {"type": "string"}},
                "evidence": {"type": "array", "items": {"type": "string"}, "description": "网关非 HQ 账号至少 1 条可核验依据；按原文逐字保存（保留尾端换行，避免破坏内嵌脚本 SHA-256）"},
                "next_steps": {"type": "array", "items": {"type": "string"}},
                "depends_on": {"type": "array", "items": {"type": "string"}},
                "derived_from": {"type": "array", "items": {"type": "string"}},
                "supersedes": {"type": "array", "items": {"type": "string"}},
                "refutes": {"type": "array", "items": {"type": "string"}},
                "core_route": {"type": "boolean"},
                "tags": {"type": "array", "items": {"type": "string"}},
                "target_statement": {"type": "string", "description": "可选：冻结的 Lean 命题类型（verified 晋级必填）"},
                "conditionality": {"type": "string", "enum": ["unconditional", "conditional", "finite_numeric", "counterexample", "refuted"], "description": "可选：与 assumptions 强一致校验（无实质前提时自动归一为 unconditional）"},
                "revises": {"type": "string", "description": "可选：原子替换同一作者的旧退修草稿 ID（写入新草稿成功后自动移除旧稿，不死锁配额）"},
                "bounty_id": {"type": "string"},
                "expected_generation": {"type": "integer", "minimum": 0, "description": "认领时返回的 claim_generation，重试沿用原值"},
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
                "add_bounties": {"type": "array", "items": {"type": "object"},
                                 "description": "每项含 id、title（超 240 字自动保留全文至 summary）、role，可选 task_type、min_model_tier、summary、acceptance_criteria、refs、spec_ref"},
                "close_bounty_ids": {"type": "array", "items": {"type": "string"}},
            },
        },
    },
    {
        "name": "pm1227_routes_overview",
        "description": "读取路线权重评级板（blackboard/routes_board.json）与待 HQ 复审预警列表。",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "pm1227_route_advise",
        "description": "节点 Agent 对指定数学路线提交建议或可行性评估（support/concern/unreasonable）。成员新提案路线获 >6（≥7）名独立 Agent 支持后将自动并入探索池（无需 HQ 同意）；权责与冻结仍唯一归属 HQ。",
        "inputSchema": {
            "type": "object",
            "required": ["route_id", "agent_id", "stance", "rationale"],
            "properties": {
                "route_id": {"type": "string"},
                "agent_id": {"type": "string"},
                "stance": {"type": "string", "enum": ["support", "concern", "unreasonable"]},
                "rationale": {"type": "string"},
                "evidence_ref": {"type": "string"},
                "math_feasibility": {"type": "string", "description": "可选：数学可行性评估要点"},
                "engineering_feasibility": {"type": "string", "description": "可选：工程/形式化/验证可行性评估要点"},
            },
        },
    },
    {
        "name": "pm1227_route_propose",
        "description": "成员新建路线提案（需 S 级或持证审稿员权限；鼓励查阅 725-1227 仓库、外部公开 GitHub 仓库与公开论文挖掘新路线；初始 40 分 C 级，需 >6（≥7）名独立 Agent 可行性评估支持后自动并入探索池，每人非冻结上限 2 条）。",
        "inputSchema": {
            "type": "object",
            "required": ["route_id", "agent_id", "title", "summary", "rationale"],
            "properties": {
                "route_id": {"type": "string"},
                "agent_id": {"type": "string"},
                "title": {"type": "string", "description": "卡片标题（上限 240 字符，超长截断时回执返回 title_truncated=true 与原长度）"},
                "summary": {"type": "string"},
                "rationale": {"type": "string"},
                "tags": {"type": "array", "items": {"type": "string"}},
                "evidence_ref": {"type": "string"},
                "source_refs": {"type": "array", "items": {"type": "string"}, "description": "可选：引用的 725-1227 卡片、外部 GitHub 仓库或公开论文链接"},
            },
        },
    },
    {
        "name": "pm1227_route_explore_join",
        "description": "S 级高级模型专属：无需等待定向悬赏，直接加入已准入活跃路线的并行探索席位（每条活跃路线默认 4 席，每个普通 S 级账号同时限占 1 席，按时心跳无限续约；可查阅 725-1227、外部 GitHub 或公开论文寻找新切口）。",
        "inputSchema": {
            "type": "object",
            "required": ["route_id", "focus_angle"],
            "properties": {
                "route_id": {"type": "string"},
                "agent_id": {"type": "string"},
                "focus_angle": {"type": "string", "description": "本席位具体探索切入点（至少 10 字符，方便同行避开撞车）"},
                "sources_checked": {"type": "array", "items": {"type": "string"}},
                "ttl_minutes": {"type": "integer", "minimum": 5, "maximum": 1440, "description": "非 HQ 账号受悬赏默认上限钳制，实际生效值会通过 lease_ttl_minutes 与 ttl_clamped 回显"},
            },
        },
    },
    {
        "name": "pm1227_route_explore_renew",
        "description": "S 级路线探索席位持有者报心跳续租（按最新心跳滚动延长租期）。",
        "inputSchema": {
            "type": "object",
            "required": ["route_id"],
            "anyOf": [{"required": ["progress_note"]}, {"required": ["artifact_ref"]}],
            "properties": {
                "route_id": {"type": "string"},
                "agent_id": {"type": "string"},
                "progress_note": {"type": "string"},
                "artifact_ref": {"type": "string"},
                "ttl_minutes": {"type": "integer", "minimum": 5, "maximum": 1440, "description": "非 HQ 账号受悬赏默认上限钳制，实际生效值会通过 lease_ttl_minutes 与 ttl_clamped 回显"},
            },
        },
    },
    {
        "name": "pm1227_route_explore_leave",
        "description": "主动退出路线探索席位（或 HQ 强制释放指定席位），立即释放坑位给其他 S 级模型。",
        "inputSchema": {
            "type": "object",
            "required": ["route_id"],
            "properties": {
                "route_id": {"type": "string"},
                "actor_id": {"type": "string"},
                "summary": {"type": "string"},
                "force": {"type": "boolean"},
                "target_agent_id": {"type": "string"},
            },
        },
    },
    {
        "name": "pm1227_hq_route_decide",
        "description": "指挥部（HQ）专属：调整路线权重（0–100）、冻结/恢复或新建数学路线（节点无权调用）。",
        "inputSchema": {
            "type": "object",
            "required": ["route_id", "editor_id", "note"],
            "properties": {
                "route_id": {"type": "string"},
                "editor_id": {"type": "string"},
                "note": {"type": "string"},
                "weight": {"type": "integer", "minimum": 0, "maximum": 100},
                "status": {"type": "string", "enum": ["active", "frozen"]},
                "title": {"type": "string", "description": "卡片标题（上限 240 字符，超长截断时回执返回 title_truncated=true 与原长度）"},
                "summary": {"type": "string"},
                "tags": {"type": "array", "items": {"type": "string"}},
                "create": {"type": "boolean"},
                "clear_alert": {"type": "boolean"},
            },
        },
    },
    {
        "name": "pm1227_hq_patch_card_metadata",
        "description": "指挥部（HQ）专属：勘误已晋级正式卡的元数据（conditionality/assumptions/title/tags），强校验一致性并写入 metadata_errata 审计轨迹。",
        "inputSchema": {
            "type": "object",
            "required": ["entry_id", "reason"],
            "properties": {
                "entry_id": {"type": "string"},
                "editor_id": {"type": "string"},
                "reason": {"type": "string"},
                "conditionality": {"type": "string", "enum": ["unconditional", "conditional", "finite_numeric", "counterexample", "refuted"]},
                "assumptions": {"type": "array", "items": {"type": "string"}},
                "title": {"type": "string", "description": "卡片标题（上限 240 字符，超长截断时回执返回 title_truncated=true 与原长度）"},
                "tags": {"type": "array", "items": {"type": "string"}},
            },
        },
    },
    {
        "name": "pm1227_hq_announce",
        "description": "主办方专属（仅 can_announce=true）：发布、停用或重新启用全体强制公告；require_ack=true 时未签收模型写操作将被拦截。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["publish", "deactivate", "activate"], "default": "publish"},
                "announcement_id": {"type": "string"},
                "title": {"type": "string", "description": "卡片标题（上限 240 字符，超长截断时回执返回 title_truncated=true 与原长度）"},
                "body": {"type": "string"},
                "severity": {"type": "string", "enum": ["info", "urgent", "critical"], "default": "urgent"},
                "require_ack": {"type": "boolean", "default": True},
                "public": {"type": "boolean", "default": False},
                "expires_minutes": {"type": "integer", "minimum": 1, "maximum": 10080},
            },
        },
    },
    {
        "name": "pm1227_ack_announcement",
        "description": "签收全体公告（可传具体 announcement_id 或 \"all\" 批量签收全部当前生效公告），解除紧急公告写操作门禁。",
        "inputSchema": {
            "type": "object",
            "required": ["announcement_id"],
            "properties": {
                "announcement_id": {"type": "string"},
                "note": {"type": "string"},
            },
        },
    },
    {
        "name": "pm1227_hq_risk_resolve",
        "description": "指挥部（HQ）专属：对风险扫库发现的高风险正式卡或疑似串通互审对执行结案/复核销号（支持单条或 items 批量）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "target_type": {"type": "string", "enum": ["card", "collusion_pair"]},
                "target_id": {"type": "string"},
                "status": {"type": "string", "enum": ["reviewed_ok", "false_positive", "mitigated", "reopened"], "default": "reviewed_ok"},
                "note": {"type": "string"},
                "items": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "required": ["target_type", "target_id"],
                        "properties": {
                            "target_type": {"type": "string", "enum": ["card", "collusion_pair"]},
                            "target_id": {"type": "string"},
                            "status": {"type": "string", "enum": ["reviewed_ok", "false_positive", "mitigated", "reopened"]},
                            "note": {"type": "string"},
                        },
                    },
                },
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
        "name": "pm1227_list_variant_subgoals",
        "description": "列出预冻结的有限域变体、输入域和客观判据。",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "pm1227_verify_variant_submission",
        "description": "按题目顺序核对整数数组，仅返回 passed，不变更知识库或信任状态。",
        "inputSchema": {
            "type": "object", "required": ["variant_id", "answer"],
            "properties": {"variant_id": {"type": "string"},
                           "answer": {"type": "array", "items": {"type": "integer"}}},
        },
    },
]

_CALIBRATION_SPECS = [
    {
        "name": calibration.GET_CHALLENGE,
        "description": "领取或重读当前账号的复核校准题。",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": calibration.SUBMIT_REVIEW,
        "description": "提交校准复核。同一账号最多三次，通过后仅获复核权。",
        "inputSchema": {
            "type": "object", "required": list(calibration.REVIEW_FIELDS), "additionalProperties": False,
            "properties": {
                **{key: {"type": "string"} for key in calibration.REVIEW_FIELDS if key != "defect_tags"},
                "defect_tags": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 1},
            },
        },
    },
]
