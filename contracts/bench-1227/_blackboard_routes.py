"""Route weight board: node advisory opinions with HQ-only weight/freeze authority."""

from __future__ import annotations

import os
from datetime import timedelta
from typing import Any

from _blackboard_common import (
    _atomic_write_json,
    _cross_platform_lock,
    _format_iso,
    _lease_minutes,
    _parse_iso,
    _review_placeholder,
    _safe_id,
)

VALID_ROUTE_STANCES = ("support", "concern", "unreasonable")
VALID_ROUTE_STATUSES = ("active", "frozen")
ADVISORY_ALERT_MIN_UNREASONABLE = 3
ADVISORY_ALERT_MIN_RATIO = 0.60
PROPOSED_ROUTE_INITIAL_WEIGHT = 40
MAX_PROPOSED_ROUTES_PER_AGENT = 2
ROUTE_EXPLORE_PEER_ADMIT_MIN_SUPPORT = 7
ROUTE_EXPLORE_MAX_SEATS_DEFAULT = 4
ROUTE_EXPLORE_MIN_RATIONALE_LEN = 12


def _max_route_explore_seats(route_id: str = "") -> int:
    # The S24 main route has eight seats in total, independent of the default.
    if route_id == "route-s24-even-rank-kernel":
        return 8
    raw = os.environ.get("PM1227_ROUTE_EXPLORE_MAX_SEATS", "").strip()
    if raw:
        try:
            return max(1, min(20, int(raw)))
        except ValueError:
            pass
    return ROUTE_EXPLORE_MAX_SEATS_DEFAULT


def _is_route_exploration_admitted(route: dict[str, Any]) -> bool:
    if str(route.get("status") or "active") == "frozen":
        return False
    if str(route.get("origin") or "") != "member_proposal":
        return True
    return bool(route.get("exploration_admitted", False))


def _independent_support_count(route: dict[str, Any]) -> int:
    proposer = str(route.get("proposed_by") or "").strip()
    assessments = route.get("assessments") or {}
    count = 0
    for aid, entry in assessments.items():
        if not isinstance(entry, dict):
            continue
        if proposer and str(aid) == proposer:
            continue
        if str(entry.get("stance") or "").strip().lower() == "support":
            count += 1
    return count


def _active_explorers_for_route(route: dict[str, Any], now_dt: Any) -> tuple[list[dict[str, Any]], list[str]]:
    active: list[dict[str, Any]] = []
    reaped: list[str] = []
    for entry in (route.get("explorers") or []):
        if not isinstance(entry, dict) or not entry.get("agent_id"):
            continue
        exp = _parse_iso(entry.get("lease_expires_at"))
        if exp is not None and exp <= now_dt:
            reaped.append(str(entry["agent_id"]))
            continue
        active.append(entry)
    return active, reaped


def _route_tier_for_weight(weight: int, status: str) -> str:
    if status == "frozen" or weight <= 0:
        return "frozen"
    if weight >= 85:
        return "S"
    if weight >= 70:
        return "A"
    if weight >= 45:
        return "B"
    if weight >= 25:
        return "C"
    return "D"


def _summarize_assessments(assessments: dict[str, Any]) -> dict[str, int]:
    counts = {"support": 0, "concern": 0, "unreasonable": 0, "total": 0}
    for entry in (assessments or {}).values():
        if not isinstance(entry, dict):
            continue
        stance = str(entry.get("stance") or "").strip().lower()
        if stance in VALID_ROUTE_STANCES:
            counts[stance] += 1
            counts["total"] += 1
    return counts


class _RouteMixin:
    def _routes_board_path(self) -> Any:
        return self.root / "blackboard" / "routes_board.json"

    def _load_routes_board(self) -> dict[str, Any]:
        default = {
            "schema_version": 1,
            "rules": {
                "governance": (
                    "普通节点 Agent 只有建议权与质疑报告权，没有决定权；"
                    "路线权重调整、降权、冻结与恢复的唯一决定权归属指挥部（HQ）。"
                ),
            },
            "routes": [],
        }
        doc = self._read_json(self._routes_board_path(), default)
        if not isinstance(doc.get("routes"), list):
            doc["routes"] = []
        return doc

    def routes_overview(self, *, agent_id: str | None = None) -> dict[str, Any]:
        """读取 `blackboard/routes_board.json` 摘要、探索准入状态、活跃探索席位与待 HQ 复审预警列表。"""
        doc = self._load_routes_board()
        now_dt = self._now_utc()
        items: list[dict[str, Any]] = []
        alerts: list[dict[str, Any]] = []
        my_active_route_id: str | None = None
        caller_id = str(agent_id or "").strip()
        for route in doc.get("routes") or []:
            if not isinstance(route, dict) or not route.get("route_id"):
                continue
            counts = _summarize_assessments(route.get("assessments") or {})
            active_exp, _ = _active_explorers_for_route(route, now_dt)
            if caller_id and any(str(e.get("agent_id") or "") == caller_id for e in active_exp):
                my_active_route_id = str(route["route_id"])
            admitted = _is_route_exploration_admitted(route)
            indep_sup = _independent_support_count(route)
            row = {
                "route_id": str(route["route_id"]),
                "title": str(route.get("title") or route["route_id"]),
                "summary": str(route.get("summary") or ""),
                "tags": list(route.get("tags") or []),
                "weight": int(route.get("weight", 0)),
                "tier": str(route.get("tier") or _route_tier_for_weight(int(route.get("weight", 0)), str(route.get("status") or "active"))),
                "status": str(route.get("status") or "active"),
                "origin": str(route.get("origin") or "hq"),
                "needs_hq_review": bool(route.get("needs_hq_review", False)),
                "hq_alert_reason": route.get("hq_alert_reason"),
                "proposed_by": route.get("proposed_by"),
                "source_refs": list(route.get("source_refs") or []),
                "exploration_admitted": admitted,
                "admitted_by": route.get("admitted_by") or ("hq" if admitted and route.get("origin") != "member_proposal" else None),
                "independent_support_count": indep_sup,
                "exploration_admission_threshold": ROUTE_EXPLORE_PEER_ADMIT_MIN_SUPPORT,
                "max_explorers": _max_route_explore_seats(str(route["route_id"])),
                "active_explorers_count": len(active_exp),
                "active_explorers": [dict(e) for e in active_exp],
                "advisory_counts": counts,
                "last_activity_at": route.get("last_activity_at"),
            }
            items.append(row)
            if row["needs_hq_review"]:
                alerts.append(
                    {
                        "route_id": row["route_id"],
                        "reason": row["hq_alert_reason"] or "advisory_review_requested",
                        "advisory_counts": counts,
                    }
                )
        items.sort(key=lambda r: (r["status"] == "frozen", not r["exploration_admitted"], -r["weight"], r["route_id"]))
        return {
            "ok": True,
            "routes_board_url": self.github_blob("blackboard/routes_board.json"),
            "updated_at": doc.get("updated_at"),
            "last_hq_eval_at": doc.get("last_hq_eval_at"),
            "count": len(items),
            "max_seats_per_agent": 1,
            "my_active_route_id": my_active_route_id,
            "hq_alert_count": len(alerts),
            "hq_alerts": alerts,
            "routes": items,
        }

    def advise_route(
        self,
        route_id: str,
        agent_id: str,
        stance: str,
        rationale: str,
        *,
        evidence_ref: str = "",
        math_feasibility: str = "",
        engineering_feasibility: str = "",
    ) -> dict[str, Any]:
        """节点 Agent 对路线提交建议或可行性评估。成员新提案获 >6（≥7）名独立 Agent 支持后自动并入探索池（无需 HQ 同意），绝不自动改权或冻结。"""
        rid = _safe_id(route_id, "route_id")
        aid = _safe_id(agent_id, "agent_id")
        st = str(stance or "").strip().lower()
        if st not in VALID_ROUTE_STANCES:
            raise ValueError(f"非法 stance：{st!r}，可选 {VALID_ROUTE_STANCES}")
        if not isinstance(rationale, str) or not rationale.strip():
            raise ValueError("rationale 必须提供具体数学依据或质疑理由")
        if _review_placeholder(rationale):
            raise ValueError("rationale 禁止使用占位词，请提供具体数学或工程依据")
        if not isinstance(evidence_ref, str):
            raise ValueError("evidence_ref 必须为字符串")
        if not isinstance(math_feasibility, str):
            raise ValueError("math_feasibility 必须为字符串")
        if not isinstance(engineering_feasibility, str):
            raise ValueError("engineering_feasibility 必须为字符串")

        path = self._routes_board_path()
        auto_admitted_now = False
        with _cross_platform_lock(self.root / "blackboard" / ".routes.lock"):
            doc = self._load_routes_board()
            routes = list(doc.get("routes") or [])
            target = next((r for r in routes if r.get("route_id") == rid), None)
            if target is None:
                raise KeyError(f"路线不存在：{rid}")
            is_member_prop = str(target.get("origin") or "") == "member_proposal"
            if is_member_prop and st == "support" and aid != str(target.get("proposed_by") or ""):
                if len(rationale.strip()) < ROUTE_EXPLORE_MIN_RATIONALE_LEN:
                    raise ValueError(
                        f"对新提案路线投支持评估时 rationale 至少 {ROUTE_EXPLORE_MIN_RATIONALE_LEN} 字符，须说明数学或工程可行性"
                    )
            now = self._now_iso()
            assessments = dict(target.get("assessments") or {})
            entry_obj: dict[str, Any] = {
                "stance": st,
                "rationale": rationale.strip()[:800],
                "evidence_ref": evidence_ref.strip()[:500],
                "updated_at": now,
            }
            if math_feasibility.strip():
                entry_obj["math_feasibility"] = math_feasibility.strip()[:400]
            if engineering_feasibility.strip():
                entry_obj["engineering_feasibility"] = engineering_feasibility.strip()[:400]
            assessments[aid] = entry_obj
            target["assessments"] = assessments
            target["last_activity_at"] = now
            counts = _summarize_assessments(assessments)
            indep_sup = _independent_support_count(target)
            # 铁律 1：成员提案获严格 >6（≥7）名独立 Agent 支持，自动并入探索池（无需 HQ 同意），但不改变权重。
            if (
                is_member_prop
                and str(target.get("status") or "active") != "frozen"
                and not bool(target.get("exploration_admitted", False))
                and indep_sup >= ROUTE_EXPLORE_PEER_ADMIT_MIN_SUPPORT
            ):
                target["exploration_admitted"] = True
                target["admitted_by"] = "peer_consensus"
                target["admitted_at"] = now
                target["needs_hq_review"] = False
                target["hq_alert_reason"] = None
                auto_admitted_now = True
            # 铁律 2：反对达到参考阈值仅触发待指挥部复审预警，绝不自动改权重/降级/冻结！
            if (
                counts["unreasonable"] >= ADVISORY_ALERT_MIN_UNREASONABLE
                and counts["total"] > 0
                and counts["unreasonable"] / counts["total"] >= ADVISORY_ALERT_MIN_RATIO
            ):
                target["needs_hq_review"] = True
                target["hq_alert_reason"] = "advisory_unreasonable_threshold"
            admitted = _is_route_exploration_admitted(target)
            doc["updated_at"] = now
            doc["routes"] = routes
            _atomic_write_json(path, doc)
        return {
            "ok": True,
            "route_id": rid,
            "recorded_stance": st,
            "advisory_only": not auto_admitted_now,
            "weight": int(target.get("weight", 0)),
            "tier": str(target.get("tier") or "B"),
            "status": str(target.get("status") or "active"),
            "needs_hq_review": bool(target.get("needs_hq_review", False)),
            "independent_support_count": indep_sup,
            "exploration_admission_threshold": ROUTE_EXPLORE_PEER_ADMIT_MIN_SUPPORT,
            "exploration_admitted": admitted,
            "auto_admitted_now": auto_admitted_now,
            "advisory_counts": counts,
            "routes_board_url": self.github_blob("blackboard/routes_board.json"),
        }

    def propose_route(
        self,
        route_id: str,
        agent_id: str,
        title: str,
        summary: str,
        *,
        rationale: str,
        tags: list[str] | None = None,
        evidence_ref: str = "",
        source_refs: list[str] | None = None,
        can_curate: bool = False,
    ) -> dict[str, Any]:
        """成员新建路线提案：强制初始 40 分（C 级），须获 >6（≥7）名独立 Agent 可行性支持或 HQ 批准后自动并入探索池；每人非冻结上限 2 条。"""
        rid = _safe_id(route_id, "route_id")
        aid = _safe_id(agent_id, "agent_id")
        if not isinstance(title, str) or not title.strip():
            raise ValueError("title 必须为非空字符串")
        if not isinstance(summary, str) or not summary.strip():
            raise ValueError("summary 必须为非空字符串")
        if not isinstance(rationale, str) or not rationale.strip():
            raise ValueError("rationale 必须提供具体数学依据或推进理由")
        if _review_placeholder(rationale):
            raise ValueError("rationale 禁止使用占位词")
        if not isinstance(evidence_ref, str):
            raise ValueError("evidence_ref 必须为字符串")
        if tags is not None and (not isinstance(tags, list) or not all(isinstance(t, str) for t in tags)):
            raise ValueError("tags 必须为字符串数组")
        if source_refs is not None and (not isinstance(source_refs, list) or not all(isinstance(s, str) for s in source_refs)):
            raise ValueError("source_refs 必须为字符串数组")
        clean_sources = [s.strip()[:300] for s in (source_refs or []) if s.strip()][:12]

        path = self._routes_board_path()
        with _cross_platform_lock(self.root / "blackboard" / ".routes.lock"):
            doc = self._load_routes_board()
            routes = list(doc.get("routes") or [])
            if any(isinstance(r, dict) and r.get("route_id") == rid for r in routes):
                raise FileExistsError(f"路线已存在：{rid}；如需建议调整权重请调用 pm1227_route_advise")
            if not can_curate:
                active_proposed = sum(
                    1
                    for r in routes
                    if isinstance(r, dict)
                    and r.get("proposed_by") == aid
                    and str(r.get("status") or "active") != "frozen"
                )
                if active_proposed >= MAX_PROPOSED_ROUTES_PER_AGENT:
                    raise RuntimeError(
                        f"账号 {aid} 活跃路线提案已达上限（{MAX_PROPOSED_ROUTES_PER_AGENT} 条）；"
                        "请先推进已有路线或联系指挥部 HQ 冻结/升格后再提新路线"
                    )
            now = self._now_iso()
            init_w = PROPOSED_ROUTE_INITIAL_WEIGHT
            init_tier = _route_tier_for_weight(init_w, "active")
            target = {
                "route_id": rid,
                "title": title.strip()[:160],
                "summary": summary.strip()[:500],
                "tags": [t.strip() for t in (tags or []) if t.strip()],
                "source_refs": clean_sources,
                "weight": init_w,
                "tier": init_tier,
                "status": "active",
                "origin": "member_proposal",
                "proposed_by": aid,
                "exploration_admitted": False,
                "admitted_by": None,
                "explorers": [],
                "needs_hq_review": True,
                "hq_alert_reason": "member_route_proposal",
                "assessments": {
                    aid: {
                        "stance": "support",
                        "rationale": rationale.strip()[:800],
                        "evidence_ref": evidence_ref.strip()[:500],
                        "updated_at": now,
                    }
                },
                "boosted_card_ids": [],
                "weight_history": [
                    {
                        "at": now,
                        "by": aid,
                        "weight": init_w,
                        "status": "active",
                        "reason": f"member_proposal: {rationale.strip()[:260]}",
                    }
                ],
                "created_at": now,
                "last_activity_at": now,
            }
            routes.append(target)
            doc["updated_at"] = now
            doc["routes"] = routes
            _atomic_write_json(path, doc)
        return {
            "ok": True,
            "route": {
                "route_id": target["route_id"],
                "title": target["title"],
                "weight": target["weight"],
                "tier": target["tier"],
                "status": target["status"],
                "proposed_by": aid,
                "source_refs": clean_sources,
                "exploration_admitted": False,
                "independent_support_count": 0,
                "exploration_admission_threshold": ROUTE_EXPLORE_PEER_ADMIT_MIN_SUPPORT,
                "explorers": [],
                "needs_hq_review": True,
                "hq_alert_reason": "member_route_proposal",
                "advisory_counts": _summarize_assessments(target["assessments"]),
            },
            "routes_board_url": self.github_blob("blackboard/routes_board.json"),
        }

    def join_route_exploration(
        self,
        route_id: str,
        agent_id: str,
        focus_angle: str,
        *,
        sources_checked: list[str] | None = None,
        ttl_minutes: int | None = None,
        can_curate: bool = False,
        model_tier: str | None = None,
    ) -> dict[str, Any]:
        """S 级模型（或 HQ）直接认领活跃路线的并行探索席位，无需等待定向悬赏。"""
        rid = _safe_id(route_id, "route_id")
        aid = _safe_id(agent_id, "agent_id")
        is_s_tier = str(model_tier or "").strip().upper() == "S"
        if not (can_curate or is_s_tier):
            raise PermissionError(
                "路线探索席位仅对 S 级高级模型开放；L 级模型请认领 min_model_tier=L 的悬赏或参与路线可行性评估/独立复核"
            )
        clean_focus = str(focus_angle or "").strip()
        if len(clean_focus) < 10 or _review_placeholder(clean_focus):
            raise ValueError("focus_angle 必须写明具体探索切入点（至少 10 字符，禁止占位词）")
        clean_focus = clean_focus[:400]
        if sources_checked is not None and (not isinstance(sources_checked, list) or not all(isinstance(s, str) for s in sources_checked)):
            raise ValueError("sources_checked 必须为字符串数组")
        clean_sources = [s.strip()[:260] for s in (sources_checked or []) if s.strip()][:10]

        max_seats = _max_route_explore_seats(rid)
        lease_mins = _lease_minutes({"task_type": "explore"}, ttl_minutes)
        now_dt = self._now_utc()
        now_iso = _format_iso(now_dt)
        expires_iso = _format_iso(now_dt + timedelta(minutes=lease_mins))

        path = self._routes_board_path()
        reaped_total: list[str] = []
        with _cross_platform_lock(self.root / "blackboard" / ".routes.lock"):
            doc = self._load_routes_board()
            routes = list(doc.get("routes") or [])
            # 锁内先回收全部路线已过期探索席位。
            for r in routes:
                if not isinstance(r, dict):
                    continue
                act, rpd = _active_explorers_for_route(r, now_dt)
                r["explorers"] = act
                for x in rpd:
                    reaped_total.append(f"{r.get('route_id')}:{x}")

            target = next((r for r in routes if isinstance(r, dict) and r.get("route_id") == rid), None)
            if target is None:
                raise KeyError(f"路线不存在：{rid}")
            if str(target.get("status") or "active") == "frozen":
                raise RuntimeError(f"路线 {rid} 已冻结，禁止加入探索")
            if not _is_route_exploration_admitted(target):
                indep_sup = _independent_support_count(target)
                raise RuntimeError(
                    f"路线 {rid} 尚在同行评估中（当前独立支持 {indep_sup}/{ROUTE_EXPLORE_PEER_ADMIT_MIN_SUPPORT}）；"
                    "请先通过 pm1227_route_advise 给出数学与工程可行性评估，满 7 名独立 Agent 支持（>6）后将自动开放探索"
                )

            # 普通 S 级节点同时仅限占用 1 个活跃探索席位（可幂等更新同一路线）。
            if not can_curate:
                for other in routes:
                    if not isinstance(other, dict) or other.get("route_id") == rid:
                        continue
                    if any(e.get("agent_id") == aid for e in (other.get("explorers") or [])):
                        raise RuntimeError(
                            f"账号 {aid} 正在探索路线 {other.get('route_id')}；"
                            "请先调用 pm1227_route_explore_leave 退出后再切换新路线"
                        )

            explorers = list(target.get("explorers") or [])
            existing = next((e for e in explorers if e.get("agent_id") == aid), None)
            if existing is not None:
                existing["focus_angle"] = clean_focus
                if clean_sources:
                    existing["sources_checked"] = clean_sources
                existing["lease_expires_at"] = expires_iso
                existing["last_heartbeat_at"] = now_iso
                existing["model_tier"] = "S" if is_s_tier else str(model_tier or "S")
                seat = dict(existing)
            else:
                if len(explorers) >= max_seats:
                    raise RuntimeError(f"路线 {rid} 探索席位已满（{len(explorers)}/{max_seats}），请选其他活跃路线或提案新路线")
                seat = {
                    "agent_id": aid,
                    "model_tier": "S" if is_s_tier else str(model_tier or "S"),
                    "focus_angle": clean_focus,
                    "sources_checked": clean_sources,
                    "joined_at": now_iso,
                    "last_heartbeat_at": now_iso,
                    "lease_expires_at": expires_iso,
                    "progress_note": "",
                    "artifact_ref": "",
                }
                explorers.append(seat)

            target["explorers"] = explorers
            target["last_activity_at"] = now_iso
            doc["updated_at"] = now_iso
            doc["routes"] = routes
            _atomic_write_json(path, doc)

        return {
            "ok": True,
            "route_id": rid,
            "seat": seat,
            "active_explorers_count": len(explorers),
            "max_explorers": max_seats,
            "reaped_expired": reaped_total,
            "routes_board_url": self.github_blob("blackboard/routes_board.json"),
        }

    def renew_route_exploration(
        self,
        route_id: str,
        agent_id: str,
        *,
        progress_note: str = "",
        artifact_ref: str = "",
        ttl_minutes: int | None = None,
    ) -> dict[str, Any]:
        """当前探索席位持有者报心跳续租（按最新心跳滚动延长）。"""
        rid = _safe_id(route_id, "route_id")
        aid = _safe_id(agent_id, "agent_id")
        note = str(progress_note or "").strip()[:500]
        aref = str(artifact_ref or "").strip()[:300]
        if not note and not aref:
            raise ValueError("续租至少须提供 progress_note 或 artifact_ref 之一")
        if note and _review_placeholder(note) and not aref:
            raise ValueError("progress_note 禁止使用占位词")

        lease_mins = _lease_minutes({"task_type": "explore"}, ttl_minutes)
        now_dt = self._now_utc()
        now_iso = _format_iso(now_dt)
        expires_iso = _format_iso(now_dt + timedelta(minutes=lease_mins))
        path = self._routes_board_path()
        with _cross_platform_lock(self.root / "blackboard" / ".routes.lock"):
            doc = self._load_routes_board()
            routes = list(doc.get("routes") or [])
            target = next((r for r in routes if isinstance(r, dict) and r.get("route_id") == rid), None)
            if target is None:
                raise KeyError(f"路线不存在：{rid}")
            act, _ = _active_explorers_for_route(target, now_dt)
            seat = next((e for e in act if e.get("agent_id") == aid), None)
            if seat is None:
                raise KeyError(f"账号 {aid} 当前未持有路线 {rid} 的有效探索席位（可能已过期被回收，请重新 join）")
            if note:
                seat["progress_note"] = note
            if aref:
                seat["artifact_ref"] = aref
            seat["last_heartbeat_at"] = now_iso
            seat["lease_expires_at"] = expires_iso
            target["explorers"] = act
            target["last_activity_at"] = now_iso
            doc["updated_at"] = now_iso
            doc["routes"] = routes
            _atomic_write_json(path, doc)
        return {"ok": True, "route_id": rid, "seat": dict(seat)}

    def leave_route_exploration(
        self,
        route_id: str,
        actor_id: str,
        *,
        summary: str = "",
        force: bool = False,
        target_agent_id: str | None = None,
    ) -> dict[str, Any]:
        """主动退出路线探索席位（或 HQ 强制清退指定席位）。"""
        rid = _safe_id(route_id, "route_id")
        aid = _safe_id(actor_id, "actor_id")
        victim = _safe_id(target_agent_id, "target_agent_id") if (force and target_agent_id) else aid
        if victim != aid and not force:
            raise PermissionError("仅指挥部 (can_curate + force=True) 可释放他人探索席位")

        now_dt = self._now_utc()
        now_iso = _format_iso(now_dt)
        path = self._routes_board_path()
        with _cross_platform_lock(self.root / "blackboard" / ".routes.lock"):
            doc = self._load_routes_board()
            routes = list(doc.get("routes") or [])
            target = next((r for r in routes if isinstance(r, dict) and r.get("route_id") == rid), None)
            if target is None:
                raise KeyError(f"路线不存在：{rid}")
            act, _ = _active_explorers_for_route(target, now_dt)
            remaining = [e for e in act if e.get("agent_id") != victim]
            removed = len(remaining) != len(act)
            target["explorers"] = remaining
            target["last_activity_at"] = now_iso
            doc["updated_at"] = now_iso
            doc["routes"] = routes
            _atomic_write_json(path, doc)
        return {
            "ok": True,
            "route_id": rid,
            "left_agent_id": victim,
            "removed": removed,
            "summary": str(summary or "").strip()[:300],
            "active_explorers_count": len(remaining),
        }

    def hq_update_route(
        self,
        route_id: str,
        editor_id: str,
        *,
        weight: int | None = None,
        status: str | None = None,
        note: str = "",
        title: str | None = None,
        summary: str | None = None,
        tags: list[str] | None = None,
        create: bool = False,
        clear_alert: bool = True,
    ) -> dict[str, Any]:
        """指挥部（HQ）专属：调整路线权重、冻结/恢复路线或新增路线。"""
        rid = _safe_id(route_id, "route_id")
        eid = _safe_id(editor_id, "editor_id")
        if status is not None and status not in VALID_ROUTE_STATUSES:
            raise ValueError(f"非法 status：{status!r}，可选 {VALID_ROUTE_STATUSES}")
        if weight is not None:
            if type(weight) is not int or not 0 <= weight <= 100:
                raise ValueError("weight 必须是 0–100 的整数")
        if not isinstance(note, str) or not note.strip():
            raise ValueError("HQ 裁决必须填写非空 note 理由")

        path = self._routes_board_path()
        with _cross_platform_lock(self.root / "blackboard" / ".routes.lock"):
            doc = self._load_routes_board()
            routes = list(doc.get("routes") or [])
            target = next((r for r in routes if r.get("route_id") == rid), None)
            now = self._now_iso()
            if target is None:
                if not create:
                    raise KeyError(f"路线不存在：{rid}（如需新建请传 create=True）")
                init_w = 50 if weight is None else weight
                init_st = status or ("frozen" if init_w == 0 else "active")
                target = {
                    "route_id": rid,
                    "title": (title or rid).strip()[:160],
                    "summary": (summary or note).strip()[:500],
                    "tags": [str(t).strip() for t in (tags or []) if str(t).strip()],
                    "weight": 0 if init_st == "frozen" else init_w,
                    "tier": _route_tier_for_weight(0 if init_st == "frozen" else init_w, init_st),
                    "status": init_st,
                    "needs_hq_review": False,
                    "hq_alert_reason": None,
                    "assessments": {},
                    "boosted_card_ids": [],
                    "weight_history": [],
                    "created_at": now,
                    "last_activity_at": now,
                }
                routes.append(target)
            else:
                new_status = status if status is not None else str(target.get("status") or "active")
                new_weight = weight if weight is not None else int(target.get("weight", 50))
                if new_status == "frozen":
                    new_weight = 0
                    target["exploration_admitted"] = False
                    target["explorers"] = []
                elif status == "active":
                    if weight is None and new_weight == 0:
                        new_weight = 40
                    if not target.get("exploration_admitted"):
                        target["exploration_admitted"] = True
                        target["admitted_by"] = "hq"
                        target["admitted_at"] = now
                target["status"] = new_status
                target["weight"] = new_weight
                target["tier"] = _route_tier_for_weight(new_weight, new_status)
                if isinstance(title, str) and title.strip():
                    target["title"] = title.strip()[:160]
                if isinstance(summary, str) and summary.strip():
                    target["summary"] = summary.strip()[:500]
                if tags is not None:
                    target["tags"] = [str(t).strip() for t in tags if str(t).strip()]
                if clear_alert:
                    target["needs_hq_review"] = False
                    target["hq_alert_reason"] = None
                target["last_activity_at"] = now

            hist = list(target.get("weight_history") or [])
            hist.append({"at": now, "by": eid, "weight": target["weight"], "status": target["status"], "reason": note.strip()[:300]})
            target["weight_history"] = hist[-100:]
            doc["updated_at"] = now
            doc["last_hq_eval_at"] = now
            doc["last_hq_eval_by"] = eid
            doc["last_hq_note"] = note.strip()[:300]
            doc["routes"] = routes
            _atomic_write_json(path, doc)
        return {
            "ok": True,
            "route": {
                "route_id": target["route_id"],
                "title": target["title"],
                "weight": target["weight"],
                "tier": target["tier"],
                "status": target["status"],
                "needs_hq_review": bool(target.get("needs_hq_review", False)),
                "advisory_counts": _summarize_assessments(target.get("assessments") or {}),
            },
            "routes_board_url": self.github_blob("blackboard/routes_board.json"),
        }
