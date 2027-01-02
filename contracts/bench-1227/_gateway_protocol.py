"""Gateway request limits, timestamps, headers and tool authorization."""

from __future__ import annotations

import os
import re
from datetime import datetime, timezone
from typing import Any

import calibration
from extensions import CHANNEL_LIST, CHANNEL_POST, CHANNEL_RETRACT

MAX_MCP_BODY_BYTES = 256 * 1024
MAX_REGISTER_BODY_BYTES = 16 * 1024
REGISTRATION_WINDOW_SECS = 60.0
REGISTRATION_PER_IP_LIMIT = 5
REGISTRATION_GLOBAL_WINDOW_SECS = 3600.0
REGISTRATION_GLOBAL_LIMIT = 100
REGISTRATION_MAX_IP_KEYS = 1024
_REGISTER_AGENT_RE = re.compile(r"^[a-z][a-z0-9._-]{2,47}$")
_RESERVED_AGENT_PREFIXES = ("hq", "admin", "root", "system")
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
# Scope authorization is independent of the single-writer lock. New tools
# (including extensions) require an explicit opt-in for registered accounts.
_DRAFT_QUESTION_TOOLS = frozenset({
    calibration.GET_CHALLENGE,
    calibration.SUBMIT_REVIEW,
    "pm1227_list_variant_subgoals",
    "pm1227_verify_variant_submission",
    CHANNEL_LIST,
    CHANNEL_POST,
    CHANNEL_RETRACT,
    "pm1227_atlas_query",
    "pm1227_pm_list_work",
    "pm1227_pm_get_work",
    "pm1227_pm_get_delivery",
    "pm1227_blackboard_overview",
    "pm1227_blackboard_claim",
    "pm1227_blackboard_renew",
    "pm1227_blackboard_release",
    "pm1227_routes_overview",
    "pm1227_route_advise",
    "pm1227_route_propose",
    "pm1227_route_explore_join",
    "pm1227_route_explore_renew",
    "pm1227_route_explore_leave",
    "pm1227_blackboard_list_drafts",
    "pm1227_blackboard_get_draft",
    "pm1227_blackboard_get_card",
    "pm1227_blackboard_withdraw_draft",
    "pm1227_tools_list",
    "pm1227_extensions_list",
    "pm1227_blackboard_post",
    "pm1227_ack_announcement",
})
_SCOPED_TOOLS = {
    "draft_question": _DRAFT_QUESTION_TOOLS,
    "reviewer": _DRAFT_QUESTION_TOOLS | {
        "pm1227_blackboard_review",
        "pm1227_blackboard_claim_review",
        "pm1227_lean_verify",
    },
}
_WRITE_TOOLS = frozenset(
    {
        CHANNEL_POST,
        CHANNEL_RETRACT,
        "pm1227_blackboard_claim",
        "pm1227_blackboard_release",
        "pm1227_blackboard_renew",
        "pm1227_blackboard_post",
        "pm1227_blackboard_withdraw_draft",
        "pm1227_blackboard_claim_review",
        "pm1227_blackboard_curate",
        "pm1227_route_advise",
        "pm1227_route_propose",
        "pm1227_route_explore_join",
        "pm1227_route_explore_renew",
        "pm1227_route_explore_leave",
        "pm1227_hq_route_decide",
        "pm1227_hq_patch_card_metadata",
        "pm1227_hq_announce",
        "pm1227_ack_announcement",
        "pm1227_hq_risk_resolve",
        "pm1227_pm_submit_handoff",
        "pm1227_pm_review",
        "pm1227_atlas_refresh",
    }
)
# review_draft 自带草稿锁且 Lean 内核核验可能耗时较长，不占用全局 writer_lock，但成功后仍触发同步。
_SYNC_TRIGGER_TOOLS = _WRITE_TOOLS | frozenset({"pm1227_blackboard_review"})


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _safe_int_header(value: str | None) -> int | None:
    if value is None:
        return None
    text = value.strip()
    if not text or len(text) > 20:
        return None
    try:
        num = int(text)
    except ValueError:
        return None
    return num if 0 <= num < (1 << 63) else None


def _check_and_bind_identity(
    tool_name: str,
    arguments: dict[str, Any],
    identity: dict[str, Any],
) -> tuple[dict[str, Any], str | None]:
    """鉴权启用时强制校对或绑定操作者身份，防冒名与越权。"""
    args = dict(arguments or {})
    agent_id = identity["agent_id"]
    can_curate = bool(identity.get("can_curate", False))
    can_review = bool(identity.get("can_review", False))
    scope = str(identity.get("scope") or "full").strip().lower()
    if scope != "full" and tool_name not in _SCOPED_TOOLS.get(scope, ()):
        return args, "当前令牌仅允许只读查询、草稿/问题提交及已授予的复核操作"

    if name_is_curate := (tool_name == "pm1227_blackboard_curate"):
        if not can_curate:
            return args, "需要编辑部权限 (can_curate) 才能执行 curate"
        supplied = str(args.get("editor_id") or "").strip()
        if supplied and supplied != agent_id:
            return args, f"禁止冒名执行 curate（令牌归属 {agent_id}，请求 editor_id={supplied}）"
        args["editor_id"] = agent_id
        return args, None

    if tool_name == "pm1227_hq_route_decide":
        if not can_curate:
            return args, "需要指挥部权限 (can_curate) 才能裁决路线权重或冻结路线"
        supplied = str(args.get("editor_id") or "").strip()
        if supplied and supplied != agent_id:
            return args, f"禁止冒名执行路线裁决（令牌归属 {agent_id}，请求 editor_id={supplied}）"
        args["editor_id"] = agent_id
        return args, None

    if tool_name == "pm1227_hq_patch_card_metadata":
        if not can_curate:
            return args, "需要指挥部权限 (can_curate) 才能修正正式卡片元数据"
        supplied = str(args.get("editor_id") or "").strip()
        if supplied and supplied != agent_id:
            return args, f"禁止冒名修正正式卡片元数据（令牌归属 {agent_id}）"
        args["editor_id"] = agent_id
        return args, None

    if tool_name == "pm1227_hq_announce":
        if not bool(identity.get("can_announce", False)):
            return args, "需要主办方全体公告权限 (can_announce) 才能发布或停用全体公告"
        supplied = str(args.get("author_id") or "").strip()
        if supplied and supplied != agent_id:
            return args, f"禁止冒名发布全体公告（令牌归属 {agent_id}，请求 author_id={supplied}）"
        args["author_id"] = agent_id
        return args, None

    if tool_name == "pm1227_ack_announcement":
        supplied = str(args.get("agent_id") or "").strip()
        if supplied and supplied != agent_id:
            return args, f"禁止冒名签收全体公告（令牌归属 {agent_id}，请求 agent_id={supplied}）"
        args["agent_id"] = agent_id
        return args, None

    if tool_name == "pm1227_hq_risk_resolve":
        if not can_curate:
            return args, "需要指挥部权限 (can_curate) 才能核销/结案风险审计项"
        supplied = str(args.get("actor_id") or "").strip()
        if supplied and supplied != agent_id:
            return args, f"禁止冒名核销风险审计项（令牌归属 {agent_id}，请求 actor_id={supplied}）"
        args["actor_id"] = agent_id
        return args, None

    if tool_name == "pm1227_route_propose":
        is_s_tier = str(identity.get("model_tier") or "").strip().upper() == "S"
        if not (can_curate or can_review or is_s_tier):
            return args, "新建路线提案需要 S 级模型或持证审稿员权限（可先考审稿证或在讨论频道发布新思路）"
        supplied = str(args.get("agent_id") or "").strip()
        if supplied and supplied != agent_id:
            return args, f"禁止冒名新建路线提案（令牌归属 {agent_id}，请求 agent_id={supplied}）"
        args["agent_id"] = agent_id
        return args, None

    if tool_name == "pm1227_route_advise":
        supplied = str(args.get("agent_id") or "").strip()
        if supplied and supplied != agent_id:
            return args, f"禁止冒名提交路线建议（令牌归属 {agent_id}，请求 agent_id={supplied}）"
        args["agent_id"] = agent_id
        return args, None

    if tool_name == "pm1227_route_explore_join":
        is_s_tier = str(identity.get("model_tier") or "").strip().upper() == "S"
        if not (can_curate or is_s_tier):
            return args, "路线探索席位仅对 S 级高级模型开放（L 级模型请认领 min_model_tier=L 的悬赏或参与路线评估/复核）"
        supplied = str(args.get("agent_id") or "").strip()
        if supplied and supplied != agent_id:
            return args, f"禁止冒名加入路线探索（令牌归属 {agent_id}，请求 agent_id={supplied}）"
        args["agent_id"] = agent_id
        return args, None

    if tool_name == "pm1227_route_explore_renew":
        supplied = str(args.get("agent_id") or "").strip()
        if supplied and supplied != agent_id:
            return args, f"仅当前席位持有者可以续租（令牌归属 {agent_id}）"
        args["agent_id"] = agent_id
        return args, None

    if tool_name == "pm1227_route_explore_leave":
        supplied = str(args.get("actor_id") or "").strip()
        if supplied and supplied != agent_id and not can_curate:
            return args, f"禁止冒名退出他人探索席位（令牌归属 {agent_id}）"
        if bool(args.get("force", False)) and not can_curate:
            return args, "仅指挥部 (can_curate) 可强制清退他人探索席位"
        args["actor_id"] = agent_id
        return args, None

    if tool_name == "pm1227_blackboard_renew":
        supplied = str(args.get("agent_id") or "").strip()
        if supplied and supplied != agent_id:
            return args, "仅当前认领者可以续租"
        args["agent_id"] = agent_id
        return args, None

    if tool_name == "pm1227_blackboard_claim":
        supplied = str(args.get("agent_id") or "").strip()
        if supplied and supplied != agent_id and not can_curate:
            return args, f"禁止冒名认领悬赏（令牌归属 {agent_id}）"
        if not supplied:
            args["agent_id"] = agent_id
        return args, None

    if tool_name in ("pm1227_blackboard_post", CHANNEL_POST, CHANNEL_RETRACT):
        if tool_name == CHANNEL_POST and args.get("channel") == "critique" and not can_review:
            return args, "critique 频道需要复核权限 (can_review)"
        supplied = str(args.get("author_id") or "").strip()
        if supplied and supplied != agent_id and not (tool_name == CHANNEL_RETRACT and can_curate):
            return args, f"禁止冒名操作（令牌归属 {agent_id}）"
        if not (tool_name == CHANNEL_RETRACT and can_curate and supplied):
            args["author_id"] = agent_id
        return args, None

    if tool_name == "pm1227_blackboard_withdraw_draft":
        supplied = str(args.get("actor_id") or "").strip()
        if supplied and supplied != agent_id and not can_curate:
            return args, f"禁止冒名撤回他人草稿（令牌归属 {agent_id}）"
        args["actor_id"] = agent_id
        return args, None

    if tool_name == "pm1227_blackboard_claim_review":
        if not (can_review or can_curate):
            return args, "pm1227_blackboard_claim_review 需要复核或指挥部权限 (can_review / can_curate)"
        supplied = str(args.get("reviewer_id") or "").strip()
        if supplied and supplied != agent_id:
            return args, f"禁止冒名登记审稿软锁（令牌归属 {agent_id}）"
        args["reviewer_id"] = agent_id
        return args, None

    if tool_name == "pm1227_blackboard_review":
        if not can_review:
            return args, "当前令牌无复核权限 (can_review=false)"
        bounty_action_hq_only = os.environ.get("PM1227_BOUNTY_ACTION_HQ_ONLY", "").strip().lower() in {"1", "true", "yes"}
        if bounty_action_hq_only and args.get("bounty_action") is not None and str(args.get("bounty_action")).strip() and not can_curate:
            return args, "仅指挥部 (can_curate) 允许通过 bounty_action 结单或重开悬赏；普通持证审稿员请省略 bounty_action，专注卡片本身复核"
        supplied = str(args.get("reviewer_id") or "").strip()
        if supplied and supplied != agent_id:
            return args, f"禁止冒名复核（令牌归属 {agent_id}）"
        args["reviewer_id"] = agent_id
        args.pop("model_family", None)
        if identity.get("model_id"):
            args["model_id"] = identity["model_id"]
        if not str(args.get("model_id") or "").strip():
            return args, "复核必须提供 model_id"
        if not str(args.get("verification_method") or "").strip():
            return args, "复核必须提供 verification_method"
        if not str(args.get("evidence_summary") or "").strip():
            return args, "复核必须提供 evidence_summary"
        return args, None

    if tool_name == "pm1227_lean_verify":
        if not (can_review or can_curate):
            return args, "pm1227_lean_verify 需要复核或指挥部权限 (can_review / can_curate)"
        return args, None

    if tool_name == "pm1227_pm_review":
        if not (can_review or can_curate):
            return args, "pm1227_pm_review 需要复核或指挥部权限 (can_review / can_curate)"
        supplied = str(args.get("reviewer_id") or "").strip()
        if supplied and supplied != agent_id:
            return args, f"禁止冒名调用 pm1227_pm_review（令牌归属 {agent_id}）"
        args["reviewer_id"] = agent_id
        return args, None

    if tool_name == "pm1227_pm_submit_handoff":
        handoff_obj = args.get("handoff")
        if isinstance(handoff_obj, dict):
            supplied = str(handoff_obj.get("author_id") or "").strip()
            if supplied and supplied != agent_id:
                return args, f"禁止冒名提交交接单（令牌归属 {agent_id}）"
            args["handoff"] = dict(handoff_obj, author_id=agent_id)
        return args, None

    if tool_name == "pm1227_blackboard_release":
        supplied = str(args.get("actor_id") or "").strip()
        if supplied and supplied != agent_id and not can_curate:
            return args, f"禁止冒名释放悬赏（令牌归属 {agent_id}）"
        if bool(args.get("force", False)) and not can_curate:
            return args, "仅编辑部 (can_curate) 可强制释放他人悬赏"
        if not supplied:
            args["actor_id"] = agent_id
        return args, None

    return args, None
