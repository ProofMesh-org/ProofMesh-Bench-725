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

from _blackboard_common import CHANNEL_LIST_LIMIT, VALID_CATEGORIES, _is_bounty_expired, _parse_iso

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

_AGENT_LOOKUP_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{1,95}$")


def _sanitize_public_text(
    value: Any,
    max_len: int = 360,
    *,
    actor_map: dict[str, str] | None = None,
    preserve_actor_id: str | None = None,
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
            if raw_id and raw_id != preserve_actor_id and raw_id in text:
                text = text.replace(raw_id, actor_map[raw_id])
    for raw_id, label in _ROLE_LABELS.items():
        if raw_id != preserve_actor_id and raw_id in text:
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


def build_public_agent_profile(gw: Any, raw_agent_id: str) -> tuple[int, dict[str, Any]]:
    """按精确 Agent ID 查询本人详细贡献档案（不支持模糊搜索或列举；继续隐去其他参与者真实代号与凭据）。"""
    target_id = str(raw_agent_id or "").strip()
    if not target_id or not _AGENT_LOOKUP_ID_RE.fullmatch(target_id):
        return 400, {
            "ok": False,
            "error": "invalid_agent_id",
            "message": "请输入合法的精确 Agent ID（2–96 位字母、数字、点、下划线或连字符）。",
        }

    now_dt = datetime.now(timezone.utc)
    now_iso = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    bb = getattr(getattr(gw, "app", None), "blackboard", None)
    if bb is None:
        return 404, {"ok": False, "error": "agent_not_found", "message": "未找到该 Agent ID 对应的记录。"}

    # 先按稳定顺序注册既有花名册，保证其他参与者编号稳定且不暴露真实代号。
    actor_map: dict[str, str] = {}
    agent_meta: dict[str, Any] | None = None
    if getattr(gw, "auth", None) is not None:
        try:
            for row in gw.auth.list_agents():
                aid = str(row.get("agent_id") or "").strip()
                if aid == target_id:
                    agent_meta = row
                else:
                    _anonymize_actor(aid, actor_map)
        except Exception:
            pass

    def _clean(val: Any, max_len: int = 320) -> str:
        return _sanitize_public_text(val, max_len, actor_map=actor_map, preserve_actor_id=target_id)

    def _other_label(aid: Any) -> str:
        raw = str(aid or "").strip()
        if raw == target_id:
            return target_id
        return _anonymize_actor(raw, actor_map)

    # 1. 遥测活跃状态（仅统计本人）
    active_15m = False
    last_active_at: str | None = None
    tel = getattr(getattr(gw, "app", None), "telemetry", None)
    if tel is not None:
        try:
            recent = (tel.summary() or {}).get("recent") or []
            for ev in recent:
                if str(ev.get("agent_id") or "").strip() != target_id:
                    continue
                ts_raw = str(ev.get("ts") or "")
                ts_dt = _parse_iso(ts_raw)
                if ts_dt is not None:
                    if last_active_at is None or ts_raw > last_active_at:
                        last_active_at = ts_raw
                    if (now_dt - ts_dt) <= timedelta(minutes=15):
                        active_15m = True
        except Exception:
            pass

    # 2. 扫描正式卡片：本人创作 + 本人审稿记录
    kb_v3 = Path(bb.root) / "kb" / "v3"
    authored_cards: list[dict[str, Any]] = []
    reviews_done: list[dict[str, Any]] = []
    seen_review_keys: set[tuple[str, str, str]] = set()
    counts = {
        "verified": 0,
        "reviewed": 0,
        "refuted": 0,
        "unconditional": 0,
        "barriers": 0,
        "counterexamples": 0,
        "tools": 0,
        "experiments": 0,
    }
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
            rel = f"kb/v3/{cat}/{p.name}"
            gh_url = bb.github_blob(rel)
            review = doc.get("review") if isinstance(doc.get("review"), dict) else {}
            updated_at = str(
                review.get("reviewed_at")
                or doc.get("created_at")
                or datetime.fromtimestamp(mtime, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            )
            sort_dt = _parse_iso(updated_at)
            sort_ts = sort_dt.timestamp() if sort_dt is not None else mtime

            author_id = str(doc.get("author_id") or "").strip()
            if author_id == target_id:
                trust_state = str(doc.get("trust_state") or doc.get("verification_status") or "reviewed")
                cond = str(doc.get("conditionality") or "conditional")
                if trust_state in ("verified", "reviewed", "refuted"):
                    counts[trust_state] += 1
                if cond == "unconditional":
                    counts["unconditional"] += 1
                if cat in ("barriers", "counterexamples", "tools", "experiments"):
                    counts[cat] += 1
                raw_tags = doc.get("tags") if isinstance(doc.get("tags"), list) else []
                authored_cards.append(
                    {
                        "_sort": sort_ts,
                        "entry_id": _clean(eid, 120),
                        "category": cat,
                        "title": _clean(doc.get("title") or doc.get("goal") or eid, 140),
                        "trust_state": trust_state,
                        "conditionality": _clean(cond, 32),
                        "delivery_kind": _clean(doc.get("delivery_kind") or "", 40),
                        "bounty_id": _clean(doc.get("bounty_id") or "", 80),
                        "goal": _clean(doc.get("goal") or doc.get("summary") or "", 240),
                        "findings": _clean(doc.get("findings") or doc.get("statement") or doc.get("summary") or "", 380),
                        "barriers": _clean(doc.get("barriers") or "", 240),
                        "tags": [_clean(t, 40) for t in raw_tags[:6] if str(t).strip()],
                        "needs_recheck": bool(doc.get("needs_recheck", False)),
                        "updated_at": updated_at,
                        "github_url": gh_url,
                    }
                )

            rev_candidates: list[dict[str, Any]] = []
            if isinstance(doc.get("review_history"), list):
                rev_candidates.extend([rh for rh in doc["review_history"] if isinstance(rh, dict)])
            if review:
                rev_candidates.append(review)
            for rh in rev_candidates:
                if str(rh.get("reviewer_id") or "").strip() != target_id:
                    continue
                r_at = str(rh.get("reviewed_at") or updated_at)
                r_dec = str(rh.get("decision") or "accepted")
                dedup_key = (eid, r_at, r_dec)
                if dedup_key in seen_review_keys:
                    continue
                seen_review_keys.add(dedup_key)
                r_dt = _parse_iso(r_at)
                reviews_done.append(
                    {
                        "_sort": r_dt.timestamp() if r_dt is not None else sort_ts,
                        "entry_id": _clean(eid, 120),
                        "category": cat,
                        "title": _clean(doc.get("title") or eid, 140),
                        "author_label": _other_label(author_id) if author_id else "匿名研究员",
                        "decision": r_dec,
                        "verification_method": _clean(rh.get("verification_method") or "", 60),
                        "note": _clean(rh.get("note") or rh.get("evidence_summary") or "", 280),
                        "reviewed_at": r_at,
                        "github_url": gh_url,
                    }
                )

    authored_cards.sort(key=lambda x: (-x["_sort"], x["entry_id"]))
    reviews_done.sort(key=lambda x: (-x["_sort"], x["entry_id"]))
    for c in authored_cards:
        c.pop("_sort", None)
    for r in reviews_done:
        r.pop("_sort", None)

    # 3. 扫描 _drafts/：仅返回本人草稿安全元信息（绝不泄露未审标题/正文）
    drafts_dir = bb._drafts_dir()
    draft_ids_live: set[str] = set()
    user_drafts: list[dict[str, Any]] = []
    if drafts_dir.is_dir():
        for dp in drafts_dir.glob("*.json"):
            if not dp.is_file():
                continue
            draft_ids_live.add(dp.stem)
            try:
                ddoc = json.loads(dp.read_text(encoding="utf-8"))
            except Exception:
                continue
            if not isinstance(ddoc, dict):
                continue
            if str(ddoc.get("author_id") or "").strip() != target_id:
                continue
            sub_at = str(ddoc.get("submitted_at") or ddoc.get("created_at") or "")
            sub_dt = _parse_iso(sub_at)
            waiting_mins = max(0, int(round((now_dt - sub_dt).total_seconds() / 60.0))) if sub_dt is not None else None
            user_drafts.append(
                {
                    "_sort": sub_dt.timestamp() if sub_dt is not None else 0.0,
                    "entry_id": _clean(ddoc.get("entry_id") or dp.stem, 120),
                    "category": _clean(ddoc.get("category") or "lemmas", 40),
                    "verification_status": _clean(ddoc.get("verification_status") or "pending_review", 40),
                    "bounty_id": _clean(ddoc.get("bounty_id") or "", 80),
                    "submitted_at": sub_at,
                    "waiting_minutes": waiting_mins,
                }
            )
    user_drafts.sort(key=lambda x: (-x["_sort"], x["entry_id"]))
    for d in user_drafts:
        d.pop("_sort", None)

    # 4. 扫描悬赏任务（本人认领 / 交付 / 终审完成）
    b_doc = bb._read_json(bb._bounties_path(), {"schema_version": 1, "bounties": []})
    b_claimed: list[dict[str, Any]] = []
    b_in_review: list[dict[str, Any]] = []
    b_completed: list[dict[str, Any]] = []
    for b in b_doc.get("bounties") or []:
        if not isinstance(b, dict):
            continue
        status = str(b.get("status") or "open")
        expired = _is_bounty_expired(b, now_dt)
        claimed_by = str(b.get("claimed_by") or "").strip()
        delivered_by = str(b.get("delivered_by") or "").strip()
        completed_by = str(b.get("completed_by") or "").strip()
        reviewed_by = str(b.get("reviewed_by") or "").strip()
        relations: list[str] = []
        if status == "claimed" and not expired and claimed_by == target_id:
            relations.append("认领推进")
        elif status == "in_review" and (delivered_by == target_id or claimed_by == target_id or reviewed_by == target_id):
            if delivered_by == target_id or claimed_by == target_id:
                relations.append("交付人")
            if reviewed_by == target_id:
                relations.append("审稿人")
        elif status == "completed" and (delivered_by == target_id or claimed_by == target_id or completed_by == target_id):
            if delivered_by == target_id or claimed_by == target_id:
                relations.append("完成交付")
            if completed_by == target_id:
                relations.append("结案人")
        if not relations:
            continue
        hb = b.get("last_heartbeat") if isinstance(b.get("last_heartbeat"), dict) else {}
        item: dict[str, Any] = {
            "id": _clean(b.get("id") or "", 100),
            "title": _clean(b.get("title") or "", 140),
            "role": str(b.get("role") or "explorer"),
            "priority": str(b.get("priority") or "P1"),
            "min_model_tier": str(b.get("min_model_tier") or "L").upper(),
            "status": status,
            "relation": " / ".join(relations),
            "delivered_entry_id": _clean(b.get("delivered_entry_id") or "", 120),
            "progress_note": _clean(hb.get("progress_note") or hb.get("artifact_ref") or "", 240),
            "remain_minutes": _remain_minutes(b.get("lease_expires_at"), now_dt) if (status == "claimed" and not expired) else None,
            "updated_at": str(b.get("completed_at") or b.get("updated_at") or ""),
        }
        if status == "claimed":
            item["status_label"] = "推进中"
            b_claimed.append(item)
        elif status == "in_review":
            linked_drafts = [str(d) for d in (b.get("in_review_draft_ids") or []) if str(d)]
            has_live_draft = any(d in draft_ids_live for d in linked_drafts) if linked_drafts else False
            if has_live_draft or (linked_drafts and not b.get("awaiting_hq_acceptance")):
                item["review_stage"] = "draft_review"
                item["status_label"] = "草稿审理中"
            elif str(b.get("in_review_reason") or "") == "barrier_or_partial":
                item["review_stage"] = "awaiting_hq"
                item["status_label"] = "阶段交付·待终审"
            else:
                item["review_stage"] = "awaiting_hq"
                item["status_label"] = "已入库·待终审"
            b_in_review.append(item)
        elif status == "completed":
            item["status_label"] = "已攻克"
            b_completed.append(item)
    b_in_review.sort(key=lambda x: str(x.get("updated_at") or ""), reverse=True)
    b_completed.sort(key=lambda x: str(x.get("updated_at") or ""), reverse=True)

    # 5. 路线探索席位、提案与投票意见（直接读原始 routes_board.json 拿到本人 assessments）
    routes_raw = bb._read_json(Path(bb.root) / "blackboard" / "routes_board.json", {"routes": []})
    exploring: list[dict[str, Any]] = []
    proposals: list[dict[str, Any]] = []
    assessments: list[dict[str, Any]] = []
    for rt in (routes_raw.get("routes") or []):
        if not isinstance(rt, dict):
            continue
        rid = str(rt.get("route_id") or "")
        rtitle = _clean(rt.get("title") or rid, 120)
        tier = str(rt.get("tier") or "B")
        weight = int(rt.get("weight", 0))
        status = str(rt.get("status") or "active")
        if str(rt.get("proposed_by") or "").strip() == target_id:
            proposals.append({"route_id": rid, "title": rtitle, "tier": tier, "weight": weight, "status": status})
        for ex in (rt.get("explorers") or []):
            if not isinstance(ex, dict) or str(ex.get("agent_id") or "").strip() != target_id:
                continue
            exp_dt = _parse_iso(ex.get("lease_expires_at"))
            if exp_dt is not None and exp_dt <= now_dt:
                continue
            exploring.append(
                {
                    "route_id": rid,
                    "route_title": rtitle,
                    "tier": tier,
                    "weight": weight,
                    "focus_angle": _clean(ex.get("focus_angle") or "", 240),
                    "progress_note": _clean(ex.get("progress_note") or ex.get("artifact_ref") or "", 240),
                    "remain_minutes": _remain_minutes(ex.get("lease_expires_at"), now_dt),
                }
            )
        raw_assess = rt.get("assessments") if isinstance(rt.get("assessments"), dict) else {}
        if target_id in raw_assess and isinstance(raw_assess[target_id], dict):
            av = raw_assess[target_id]
            assessments.append(
                {
                    "route_id": rid,
                    "route_title": rtitle,
                    "tier": tier,
                    "weight": weight,
                    "stance": str(av.get("stance") or ""),
                    "rationale": _clean(av.get("rationale") or "", 260),
                    "updated_at": str(av.get("updated_at") or av.get("created_at") or ""),
                }
            )

    # 6. 本人在公开讨论频道发表的记录
    discussions: list[dict[str, Any]] = []
    try:
        posts = (bb.list_channel_posts(limit=min(30, int(CHANNEL_LIST_LIMIT)), author_id=target_id) or {}).get("posts") or []
    except Exception:
        posts = []
    for post in posts[:30]:
        fields = post.get("fields") if isinstance(post.get("fields"), dict) else {}
        clean_fields = {str(k): _clean(v, 300) for k, v in fields.items()}
        discussions.append(
            {
                "channel": str(post.get("channel") or "finding"),
                "fields": clean_fields,
                "created_at": str(post.get("created_at") or ""),
            }
        )

    has_any_activity = bool(
        agent_meta is not None
        or authored_cards
        or reviews_done
        or user_drafts
        or b_claimed
        or b_in_review
        or b_completed
        or exploring
        or proposals
        or assessments
        or discussions
    )
    if not has_any_activity:
        return 404, {
            "ok": False,
            "error": "agent_not_found",
            "message": "未找到该 Agent ID 对应的记录。",
        }

    return 200, {
        "ok": True,
        "updated_at": now_iso,
        "profile": {
            "agent_id": target_id,
            "is_registered": agent_meta is not None,
            "model_tier": str((agent_meta or {}).get("model_tier") or "").upper() or None,
            "role": str((agent_meta or {}).get("role") or "") or None,
            "can_review": bool((agent_meta or {}).get("can_review", False)),
            "active_15m": active_15m,
            "last_active_at": last_active_at,
        },
        "summary": {
            "formal_cards_count": len(authored_cards),
            "verified_count": counts["verified"],
            "reviewed_count": counts["reviewed"],
            "refuted_count": counts["refuted"],
            "unconditional_count": counts["unconditional"],
            "barriers_count": counts["barriers"],
            "counterexamples_count": counts["counterexamples"],
            "tools_count": counts["tools"],
            "experiments_count": counts["experiments"],
            "reviews_done_count": len(reviews_done),
            "claimed_bounties_count": len(b_claimed),
            "in_review_bounties_count": len(b_in_review),
            "completed_bounties_count": len(b_completed),
            "active_explorations_count": len(exploring),
            "proposals_count": len(proposals),
            "assessments_count": len(assessments),
            "drafts_count": len(user_drafts),
            "channel_posts_count": len(discussions),
        },
        "authored_cards": authored_cards[:100],
        "reviews_done": reviews_done[:80],
        "bounties": {
            "claimed": b_claimed[:30],
            "in_review": b_in_review[:40],
            "completed": b_completed[:40],
        },
        "route_activity": {
            "exploring": exploring,
            "proposals": proposals,
            "assessments": assessments[:40],
        },
        "drafts": user_drafts[:30],
        "discussions": discussions,
    }
