#!/usr/bin/env python3
"""参考样例拓展模块：统计大黑板草稿积压量、悬赏认领率与可信度分布。"""

from __future__ import annotations

from typing import Any

EXTENSION_MANIFEST = {
    "id": "sample-blackboard-stats",
    "name": "大黑板状态统计（参考样例）",
    "version": "0.1.0",
    "description": "输出大黑板草稿积压量、悬赏认领率与正式卡片可信度分布，供社区插件参考。",
    "author": "proofmesh-core",
    "category": "blackboard",
}


def _handle_stats(args: dict[str, Any], ctx: Any) -> dict[str, Any]:
    overview = ctx.blackboard_overview(max_items=int(args.get("max_items", 20)))
    if not overview.get("ok"):
        return overview

    open_count = len(overview.get("open_bounties") or [])
    claimed_count = int(overview.get("claimed_bounties_count") or 0)
    total_bounties = open_count + claimed_count
    claim_rate = round(claimed_count / total_bounties, 4) if total_bounties else 0.0

    return {
        "ok": True,
        "total_formal_cards": int(overview.get("total_formal_cards") or 0),
        "draft_queue_count": int(overview.get("draft_queue_count") or 0),
        "trust_state_counts": dict(overview.get("trust_state_counts") or {}),
        "open_bounties_count": open_count,
        "claimed_bounties_count": claimed_count,
        "bounty_claim_rate": claim_rate,
        "blackboard_url": overview.get("blackboard_url"),
    }


def register(ctx: Any) -> list[dict[str, Any]]:
    _ = ctx
    return [
        {
            "name": "ext_blackboard_stats",
            "description": "统计大黑板草稿积压量、悬赏认领率与可信度分布（只读）。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "max_items": {"type": "integer", "minimum": 1, "maximum": 30},
                },
            },
            "handler": _handle_stats,
        }
    ]
