"""Route weight board: node advisory opinions with HQ-only weight/freeze authority."""

from __future__ import annotations

from typing import Any

from _blackboard_common import _atomic_write_json, _cross_platform_lock, _safe_id

VALID_ROUTE_STANCES = ("support", "concern", "unreasonable")
VALID_ROUTE_STATUSES = ("active", "frozen")
ADVISORY_ALERT_MIN_UNREASONABLE = 3
ADVISORY_ALERT_MIN_RATIO = 0.60
PROPOSED_ROUTE_INITIAL_WEIGHT = 40
MAX_PROPOSED_ROUTES_PER_AGENT = 2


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

    def routes_overview(self) -> dict[str, Any]:
        """读取 `blackboard/routes_board.json` 摘要与待 HQ 复审预警列表。"""
        doc = self._load_routes_board()
        items: list[dict[str, Any]] = []
        alerts: list[dict[str, Any]] = []
        for route in doc.get("routes") or []:
            if not isinstance(route, dict) or not route.get("route_id"):
                continue
            counts = _summarize_assessments(route.get("assessments") or {})
            row = {
                "route_id": str(route["route_id"]),
                "title": str(route.get("title") or route["route_id"]),
                "summary": str(route.get("summary") or ""),
                "tags": list(route.get("tags") or []),
                "weight": int(route.get("weight", 0)),
                "tier": str(route.get("tier") or _route_tier_for_weight(int(route.get("weight", 0)), str(route.get("status") or "active"))),
                "status": str(route.get("status") or "active"),
                "needs_hq_review": bool(route.get("needs_hq_review", False)),
                "hq_alert_reason": route.get("hq_alert_reason"),
                "proposed_by": route.get("proposed_by"),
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
        items.sort(key=lambda r: (r["status"] == "frozen", -r["weight"], r["route_id"]))
        return {
            "ok": True,
            "routes_board_url": self.github_blob("blackboard/routes_board.json"),
            "updated_at": doc.get("updated_at"),
            "last_hq_eval_at": doc.get("last_hq_eval_at"),
            "count": len(items),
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
    ) -> dict[str, Any]:
        """节点 Agent 对路线提交建议或质疑报告。绝不自动更改权重、评级或状态。"""
        rid = _safe_id(route_id, "route_id")
        aid = _safe_id(agent_id, "agent_id")
        st = str(stance or "").strip().lower()
        if st not in VALID_ROUTE_STANCES:
            raise ValueError(f"非法 stance：{st!r}，可选 {VALID_ROUTE_STANCES}")
        if not isinstance(rationale, str) or not rationale.strip():
            raise ValueError("rationale 必须提供具体数学依据或质疑理由")
        if not isinstance(evidence_ref, str):
            raise ValueError("evidence_ref 必须为字符串")

        path = self._routes_board_path()
        with _cross_platform_lock(self.root / "blackboard" / ".routes.lock"):
            doc = self._load_routes_board()
            routes = list(doc.get("routes") or [])
            target = next((r for r in routes if r.get("route_id") == rid), None)
            if target is None:
                raise KeyError(f"路线不存在：{rid}")
            now = self._now_iso()
            assessments = dict(target.get("assessments") or {})
            assessments[aid] = {
                "stance": st,
                "rationale": rationale.strip()[:800],
                "evidence_ref": evidence_ref.strip()[:500],
                "updated_at": now,
            }
            target["assessments"] = assessments
            target["last_activity_at"] = now
            counts = _summarize_assessments(assessments)
            # 铁律：达到参考阈值仅触发待指挥部复审预警，绝不自动改权重/降级/冻结！
            if (
                counts["unreasonable"] >= ADVISORY_ALERT_MIN_UNREASONABLE
                and counts["total"] > 0
                and counts["unreasonable"] / counts["total"] >= ADVISORY_ALERT_MIN_RATIO
            ):
                target["needs_hq_review"] = True
                target["hq_alert_reason"] = "advisory_unreasonable_threshold"
            doc["updated_at"] = now
            doc["routes"] = routes
            _atomic_write_json(path, doc)
        return {
            "ok": True,
            "route_id": rid,
            "recorded_stance": st,
            "advisory_only": True,
            "weight": int(target.get("weight", 0)),
            "tier": str(target.get("tier") or "B"),
            "status": str(target.get("status") or "active"),
            "needs_hq_review": bool(target.get("needs_hq_review", False)),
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
        can_curate: bool = False,
    ) -> dict[str, Any]:
        """成员新建路线提案：强制初始 40 分（C 级）并标待 HQ 复审，每人非冻结上限 2 条。"""
        rid = _safe_id(route_id, "route_id")
        aid = _safe_id(agent_id, "agent_id")
        if not isinstance(title, str) or not title.strip():
            raise ValueError("title 必须为非空字符串")
        if not isinstance(summary, str) or not summary.strip():
            raise ValueError("summary 必须为非空字符串")
        if not isinstance(rationale, str) or not rationale.strip():
            raise ValueError("rationale 必须提供具体数学依据或推进理由")
        if not isinstance(evidence_ref, str):
            raise ValueError("evidence_ref 必须为字符串")
        if tags is not None and (not isinstance(tags, list) or not all(isinstance(t, str) for t in tags)):
            raise ValueError("tags 必须为字符串数组")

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
                "weight": init_w,
                "tier": init_tier,
                "status": "active",
                "origin": "member_proposal",
                "proposed_by": aid,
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
                "needs_hq_review": True,
                "hq_alert_reason": "member_route_proposal",
                "advisory_counts": _summarize_assessments(target["assessments"]),
            },
            "routes_board_url": self.github_blob("blackboard/routes_board.json"),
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
                elif status == "active" and weight is None and new_weight == 0:
                    new_weight = 40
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
