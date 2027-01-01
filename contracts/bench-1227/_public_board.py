"""面向公众的脱敏只读大黑板快照构建器（纯标准库）。

安全与隐私红线：
- 仅输出白名单字段，绝不包含任何 Bearer token、口令、IPv4、邮箱、本地绝对路径、
  系统探针（负载/内存/磁盘）、agent_client、原始 agent_id 或 `_drafts/` 未审正文；
- 普通参与者一律按稳定匿名席位编号（`协作研究员 #01`…）展示，指挥部仅展示职能名；
- 所有自由文本（摘要、进展备注、频道讨论、卡片内容）均经过 `_sanitize_public_text` 脱敏。
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from _blackboard_common import VALID_CATEGORIES, _is_bounty_expired, _parse_iso

_SECRET_PATTERNS = (
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{8,}"),
    re.compile(r"(?i)\b(?:token|tok|passkey|api[_-]?key|secret|password|passwd)\s*[:=]\s*[^\s,;\"'<>]{4,}"),
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr|github_pat)_[A-Za-z0-9_]{12,}\b"),
    re.compile(r"\b(?:sk|pk)-[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b"),
    re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"),
    re.compile(r"(?<![A-Za-z0-9])/(?:home|root|Users|tmp|var|etc|opt|srv|mnt)/[^\s\"'<>),;]+"),
    re.compile(r"\b[A-Za-z]:\\[^\s\"'<>),;]+"),
)

_ROLE_LABELS = {
    "hq-owner": "总指挥",
    "hq-astra-orchestrator": "主调度 Planner",
    "hq-redteam-planner": "红队质检 Planner",
}


def _sanitize_public_text(
    value: Any,
    max_len: int = 360,
    *,
    actor_map: dict[str, str] | None = None,
) -> str:
    """清洗自由文本中的凭据、IP、邮箱、本地绝对路径与真实参与者代号，并安全截断。"""
    if value is None:
        return ""
    text = str(value).replace("\r\n", "\n").strip()
    if not text:
        return ""
    for pat in _SECRET_PATTERNS:
        text = pat.sub("[已脱敏]", text)
    if actor_map:
        for raw_id in sorted(actor_map, key=len, reverse=True):
            if raw_id and raw_id in text:
                text = text.replace(raw_id, actor_map[raw_id])
    for raw_id, label in _ROLE_LABELS.items():
        if raw_id in text:
            text = text.replace(raw_id, label)
    text = re.sub(r"[ \t]+", " ", text)
    if len(text) > max_len:
        text = text[: max_len - 1].rstrip() + "…"
    return text


def _anonymize_actor(agent_id: Any, mapping: dict[str, str]) -> str:
    """将真实 agent_id 映射为稳定的匿名职能席位标签。"""
    raw = str(agent_id or "").strip()
    if not raw:
        return "匿名研究员"
    if raw in _ROLE_LABELS:
        return _ROLE_LABELS[raw]
    if raw.casefold().startswith("hq-"):
        return "指挥部"
    if raw not in mapping:
        idx = sum(1 for v in mapping.values() if v.startswith("协作研究员 #")) + 1
        mapping[raw] = f"协作研究员 #{idx:02d}"
    return mapping[raw]


def _remain_minutes(iso_str: Any, now_dt: datetime) -> int | None:
    dt = _parse_iso(iso_str)
    if dt is None:
        return None
    return max(0, int(round((dt - now_dt).total_seconds() / 60.0)))


def _scan_public_formal_cards(
    bb: Any,
    actor_map: dict[str, str],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """扫描正式 `kb/v3/` 目录（跳过 `_drafts/`），生成脱敏卡片清单。"""
    kb_v3 = Path(bb.root) / "kb" / "v3"
    all_cards: list[dict[str, Any]] = []
    for cat in VALID_CATEGORIES:
        cat_dir = kb_v3 / cat
        if not cat_dir.is_dir():
            continue
        for p in cat_dir.glob("*.json"):
            if not p.is_file():
                continue
            try:
                doc = json.loads(p.read_text(encoding="utf-8"))
                mtime = p.stat().st_mtime
            except Exception:
                continue
            if not isinstance(doc, dict):
                continue
            eid = str(doc.get("entry_id") or doc.get("id") or p.stem)
            trust_state = str(doc.get("trust_state") or doc.get("verification_status") or "reviewed")
            review = doc.get("review") if isinstance(doc.get("review"), dict) else {}
            updated_at = str(
                review.get("reviewed_at")
                or doc.get("created_at")
                or datetime.fromtimestamp(mtime, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            )
            sort_dt = _parse_iso(updated_at)
            sort_key = sort_dt.timestamp() if sort_dt is not None else mtime
            rel = f"kb/v3/{cat}/{p.name}"
            raw_assumptions = doc.get("assumptions") if isinstance(doc.get("assumptions"), list) else []
            raw_tags = doc.get("tags") if isinstance(doc.get("tags"), list) else []
            all_cards.append(
                {
                    "_sort": sort_key,
                    "entry_id": _sanitize_public_text(eid, 120, actor_map=actor_map),
                    "category": cat,
                    "title": _sanitize_public_text(doc.get("title") or doc.get("goal") or eid, 120, actor_map=actor_map),
                    "trust_state": trust_state,
                    "conditionality": _sanitize_public_text(doc.get("conditionality") or "conditional", 32, actor_map=actor_map),
                    "goal": _sanitize_public_text(doc.get("goal") or doc.get("summary") or "", 240, actor_map=actor_map),
                    "findings": _sanitize_public_text(doc.get("findings") or doc.get("statement") or doc.get("summary") or "", 380, actor_map=actor_map),
                    "barriers": _sanitize_public_text(doc.get("barriers") or "", 240, actor_map=actor_map),
                    "assumptions": [_sanitize_public_text(a, 140, actor_map=actor_map) for a in raw_assumptions[:3] if str(a).strip()],
                    "tags": [_sanitize_public_text(t, 40, actor_map=actor_map) for t in raw_tags[:6] if str(t).strip()],
                    "needs_recheck": bool(doc.get("needs_recheck", False)),
                    "updated_at": updated_at,
                    "github_url": bb.github_blob(rel),
                }
            )

    all_cards.sort(key=lambda x: (-x["_sort"], x["entry_id"]))
    for c in all_cards:
        c.pop("_sort", None)

    pillars = [c for c in all_cards if c["trust_state"] == "verified"]
    tombstones = [
        c for c in all_cards if c["trust_state"] == "refuted" or c["category"] in ("barriers", "counterexamples")
    ][:20]
    return all_cards[:40], pillars, tombstones


def _count_active_actors(gw: Any, now_dt: datetime) -> tuple[int, int]:
    """仅返回整型人数（15 分钟活跃席位数 & 已注册总席位数），不泄露任何身份。"""
    total_registered = 0
    if getattr(gw, "auth", None) is not None:
        try:
            total_registered = len(gw.auth.list_agents())
        except Exception:
            total_registered = 0
    active_ids: set[str] = set()
    tel = getattr(getattr(gw, "app", None), "telemetry", None)
    if tel is not None:
        try:
            recent = (tel.summary() or {}).get("recent") or []
            for ev in recent:
                aid = str(ev.get("agent_id") or "").strip()
                ts = _parse_iso(ev.get("ts"))
                if aid and ts is not None and (now_dt - ts) <= timedelta(minutes=15):
                    active_ids.add(aid)
        except Exception:
            pass
    return len(active_ids), max(total_registered, len(active_ids))


def build_public_board_snapshot(gw: Any) -> dict[str, Any]:
    """生成可直接对公众开放的脱敏研究黑板 JSON 快照。"""
    now_dt = datetime.now(timezone.utc)
    now_iso = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    actor_map: dict[str, str] = {}

    bb = getattr(getattr(gw, "app", None), "blackboard", None)
    if bb is None:
        return {
            "ok": True,
            "updated_at": now_iso,
            "kb_repo_url": "",
            "summary": {},
            "routes": [],
            "bounties": {"claimed": [], "in_review": [], "open": [], "completed": []},
            "recent_cards": [],
            "pillars": [],
            "tombstones": [],
            "discussions": [],
        }

    # 先按稳定顺序注册既有花名册，避免每次刷新匿名编号抖动。
    if getattr(gw, "auth", None) is not None:
        try:
            for row in gw.auth.list_agents():
                _anonymize_actor(row.get("agent_id"), actor_map)
        except Exception:
            pass

    ov = bb.overview(max_items=50)
    routes_ov = bb.routes_overview()
    ts_counts = ov.get("trust_state_counts") or {}
    raw_routes = list(routes_ov.get("routes") or [])
    routes: list[dict[str, Any]] = []
    route_explorers: list[dict[str, Any]] = []
    for rt in raw_routes:
        ac = rt.get("advisory_counts") or {}
        for ex in (rt.get("active_explorers") or []):
            route_explorers.append(
                {
                    "route_id": str(rt.get("route_id") or ""),
                    "route_title": _sanitize_public_text(rt.get("title") or "", 120, actor_map=actor_map),
                    "assignee_label": _anonymize_actor(ex.get("agent_id"), actor_map),
                    "focus_angle": _sanitize_public_text(ex.get("focus_angle") or "", 240, actor_map=actor_map),
                    "progress_note": _sanitize_public_text(ex.get("progress_note") or ex.get("artifact_ref") or "", 220, actor_map=actor_map),
                    "remain_minutes": _remain_minutes(ex.get("lease_expires_at"), now_dt),
                }
            )
        routes.append(
            {
                "route_id": str(rt.get("route_id") or ""),
                "title": _sanitize_public_text(rt.get("title") or "", 120, actor_map=actor_map),
                "summary": _sanitize_public_text(rt.get("summary") or "", 260, actor_map=actor_map),
                "tags": [_sanitize_public_text(t, 40, actor_map=actor_map) for t in (rt.get("tags") or [])[:5]],
                "weight": int(rt.get("weight", 0)),
                "tier": str(rt.get("tier") or "B"),
                "status": str(rt.get("status") or "active"),
                "needs_hq_review": bool(rt.get("needs_hq_review", False)),
                "is_member_proposal": bool(rt.get("proposed_by")),
                "proposer_label": _anonymize_actor(rt.get("proposed_by"), actor_map) if rt.get("proposed_by") else None,
                "exploration_admitted": bool(rt.get("exploration_admitted", False)),
                "independent_support_count": int(rt.get("independent_support_count", 0)),
                "exploration_admission_threshold": int(rt.get("exploration_admission_threshold", 7)),
                "active_explorers_count": int(rt.get("active_explorers_count", 0)),
                "max_explorers": int(rt.get("max_explorers", 4)),
                "advisory_counts": {
                    "support": int(ac.get("support", 0)),
                    "concern": int(ac.get("concern", 0)),
                    "unreasonable": int(ac.get("unreasonable", 0)),
                },
            }
        )

    b_doc = bb._read_json(bb._bounties_path(), {"schema_version": 1, "bounties": []})
    draft_ids: set[str] = set()
    drafts_dir = bb._drafts_dir()
    if drafts_dir.is_dir():
        draft_ids = {p.stem for p in drafts_dir.glob("*.json")}
    claimed: list[dict[str, Any]] = []
    in_review: list[dict[str, Any]] = []
    open_list: list[dict[str, Any]] = []
    completed: list[dict[str, Any]] = []
    for b in b_doc.get("bounties") or []:
        if not isinstance(b, dict):
            continue
        status = str(b.get("status") or "open")
        expired = _is_bounty_expired(b, now_dt)
        hb = b.get("last_heartbeat") if isinstance(b.get("last_heartbeat"), dict) else {}
        item = {
            "id": str(b.get("id") or ""),
            "title": _sanitize_public_text(b.get("title") or "", 140, actor_map=actor_map),
            "role": str(b.get("role") or "explorer"),
            "priority": str(b.get("priority") or "P1"),
            "min_model_tier": str(b.get("min_model_tier") or "L").upper(),
            "status": "open" if expired else status,
            "summary": _sanitize_public_text(b.get("summary") or "", 260, actor_map=actor_map),
            "assignee_label": _anonymize_actor(b.get("claimed_by") or b.get("completed_by"), actor_map)
            if (b.get("claimed_by") or b.get("completed_by")) and not expired
            else None,
            "progress_note": _sanitize_public_text(hb.get("progress_note") or hb.get("artifact_ref") or "", 240, actor_map=actor_map),
            "remain_minutes": _remain_minutes(b.get("lease_expires_at"), now_dt) if (status == "claimed" and not expired) else None,
        }
        if status == "completed":
            item["status_label"] = "已攻克"
            item["_sort_ts"] = str(b.get("completed_at") or b.get("updated_at") or "")
            completed.append(item)
        elif status == "claimed" and not expired:
            item["status_label"] = "推进中"
            claimed.append(item)
        elif status == "in_review":
            linked_drafts = [str(d) for d in (b.get("in_review_draft_ids") or []) if str(d)]
            has_live_draft = any(d in draft_ids for d in linked_drafts) if linked_drafts else False
            if has_live_draft or (linked_drafts and not b.get("awaiting_hq_acceptance")):
                item["review_stage"] = "draft_review"
                item["status_label"] = "草稿审理中"
                if not item["progress_note"]:
                    item["progress_note"] = "交付稿已提交，等待同行独立复核"
            elif str(b.get("in_review_reason") or "") == "barrier_or_partial":
                item["review_stage"] = "awaiting_hq"
                item["status_label"] = "阶段交付·待终审"
                if not item["progress_note"]:
                    item["progress_note"] = "阶段性成果或障碍卡已入库，等待总部终审决定后续"
            else:
                item["review_stage"] = "awaiting_hq"
                item["status_label"] = "已入库·待终审"
                if not item["progress_note"]:
                    item["progress_note"] = "正式知识卡已入库，等待总部终审结案"
            item["_sort_key"] = (0 if item["review_stage"] == "draft_review" else 1, str(b.get("updated_at") or ""))
            in_review.append(item)
        elif status in ("open",) or expired:
            item["status_label"] = "开放待领"
            open_list.append(item)

    in_review_draft = sorted([x for x in in_review if x["review_stage"] == "draft_review"], key=lambda x: x["_sort_key"][1], reverse=True)
    in_review_hq = sorted([x for x in in_review if x["review_stage"] != "draft_review"], key=lambda x: x["_sort_key"][1], reverse=True)
    in_review = in_review_draft + in_review_hq
    for x in in_review:
        x.pop("_sort_key", None)

    completed.sort(key=lambda x: x["_sort_ts"], reverse=True)
    for x in completed:
        x.pop("_sort_ts", None)

    recent_cards, pillars, tombstones = _scan_public_formal_cards(bb, actor_map)

    discussions: list[dict[str, Any]] = []
    try:
        posts = (bb.list_channel_posts(limit=25) or {}).get("posts") or []
    except Exception:
        posts = []
    for p in posts:
        fields = p.get("fields") if isinstance(p.get("fields"), dict) else {}
        clean_fields = {str(k): _sanitize_public_text(v, 300, actor_map=actor_map) for k, v in fields.items()}
        discussions.append(
            {
                "channel": str(p.get("channel") or "finding"),
                "actor_label": _anonymize_actor(p.get("author_id"), actor_map),
                "fields": clean_fields,
                "created_at": str(p.get("created_at") or ""),
            }
        )

    active_actors, total_actors = _count_active_actors(gw, now_dt)
    tel_health = gw.app.telemetry.summary(health_only=True) if getattr(gw.app, "telemetry", None) is not None else {}
    public_anns: list[dict[str, Any]] = []
    if hasattr(bb, "public_announcements"):
        try:
            for ann in bb.public_announcements():
                public_anns.append(
                    {
                        "id": str(ann.get("id") or ""),
                        "title": _sanitize_public_text(ann.get("title") or "", 140, actor_map=actor_map),
                        "body": _sanitize_public_text(ann.get("body") or "", 600, actor_map=actor_map),
                        "severity": str(ann.get("severity") or "urgent"),
                        "created_at": str(ann.get("created_at") or ""),
                    }
                )
        except Exception:
            public_anns = []

    return {
        "ok": True,
        "updated_at": now_iso,
        "kb_repo_url": bb.github_url,
        "announcements": public_anns,
        "summary": {
            "total_formal_cards": int(ov.get("total_formal_cards", 0)),
            "verified_count": int(ts_counts.get("verified", 0)),
            "reviewed_count": int(ts_counts.get("reviewed", 0)),
            "refuted_count": int(ts_counts.get("refuted", 0)),
            "draft_queue_count": int(ov.get("draft_queue_count", 0)),
            "active_routes_count": sum(1 for r in routes if r["status"] != "frozen"),
            "frozen_routes_count": sum(1 for r in routes if r["status"] == "frozen"),
            "claimed_bounties_count": len(claimed),
            "in_review_bounties_count": len(in_review),
            "open_bounties_count": len(open_list),
            "completed_bounties_count": len(completed),
            "active_researchers_15m": active_actors,
            "total_researchers": total_actors,
            "total_calls": int(tel_health.get("total_calls", 0)),
        },
        "routes": routes,
        "route_explorers": route_explorers,
        "bounties": {
            "claimed": claimed,
            "in_review": in_review[:40],
            "open": open_list,
            "completed": completed[:40],
        },
        "recent_cards": recent_cards,
        "pillars": pillars,
        "tombstones": tombstones,
        "discussions": discussions,
    }
