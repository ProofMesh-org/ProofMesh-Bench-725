"""强制全体公告存储与签收状态机（纯标准库，仅限主办方发布）。

安全与隐私约定：
- 持久化于 `blackboard/announcements.json`，绝不加入 `GitSyncWorker.SYNC_PATHS`，
  避免将参与者 `agent_id` 签收名单同步到公开 GitHub 仓库；
- 面向普通节点仅返回未过期、生效中且该账号尚未签收的精简公告视图（绝不泄露他人名单）；
- 面向公开看板仅返回 `public=True` 的精简字段（不含 `delivered_to` / `acked_by` / `created_by`）。
"""

from __future__ import annotations

import secrets
from datetime import timedelta
from typing import Any

from _blackboard_common import _atomic_write_json, _cross_platform_lock, _format_iso, _parse_iso, _safe_id

VALID_ANNOUNCEMENT_SEVERITIES = ("info", "urgent", "critical")
MAX_ANNOUNCEMENT_TITLE_LEN = 140
MAX_ANNOUNCEMENT_BODY_LEN = 2000


def _is_announcement_expired(item: dict[str, Any], now_dt: Any) -> bool:
    exp = _parse_iso(item.get("expires_at"))
    return exp is not None and exp <= now_dt


def _compact_agent_view(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": str(item.get("id") or ""),
        "title": str(item.get("title") or ""),
        "body": str(item.get("body") or ""),
        "severity": str(item.get("severity") or "urgent"),
        "require_ack": bool(item.get("require_ack", True)),
        "created_at": item.get("created_at"),
        "expires_at": item.get("expires_at"),
    }


class _AnnouncementMixin:
    def _announcements_path(self) -> Any:
        return self.root / "blackboard" / "announcements.json"

    def _announcements_lock_path(self) -> Any:
        return self.root / "blackboard" / ".announcements.lock"

    def _load_announcements_doc(self) -> dict[str, Any]:
        doc = self._read_json(self._announcements_path(), {"schema_version": 1, "announcements": []})
        if not isinstance(doc, dict):
            return {"schema_version": 1, "announcements": []}
        if not isinstance(doc.get("announcements"), list):
            doc["announcements"] = []
        return doc

    def publish_announcement(
        self,
        *,
        author_id: str,
        title: str,
        body: str,
        severity: str = "urgent",
        require_ack: bool = True,
        public: bool = False,
        expires_minutes: int | None = None,
        announcement_id: str | None = None,
    ) -> dict[str, Any]:
        """发布一条全体公告（发布者自动记为已读已签收，避免自锁）。"""
        aid = _safe_id(author_id, "author_id")
        clean_title = str(title or "").strip()
        clean_body = str(body or "").strip()
        if not clean_title:
            raise ValueError("title 不能为空")
        if len(clean_title) > MAX_ANNOUNCEMENT_TITLE_LEN:
            raise ValueError(f"title 长度不得超过 {MAX_ANNOUNCEMENT_TITLE_LEN} 字符")
        if not clean_body:
            raise ValueError("body 不能为空")
        if len(clean_body) > MAX_ANNOUNCEMENT_BODY_LEN:
            raise ValueError(f"body 长度不得超过 {MAX_ANNOUNCEMENT_BODY_LEN} 字符")
        sev = str(severity or "urgent").strip().lower()
        if sev not in VALID_ANNOUNCEMENT_SEVERITIES:
            raise ValueError(f"severity 必须是 {VALID_ANNOUNCEMENT_SEVERITIES} 之一")
        if type(require_ack) is not bool:
            raise ValueError("require_ack 必须为布尔值")
        if type(public) is not bool:
            raise ValueError("public 必须为布尔值")

        now_dt = self._now_utc()
        now_iso = _format_iso(now_dt)
        expires_at: str | None = None
        if expires_minutes is not None:
            if type(expires_minutes) is bool or not isinstance(expires_minutes, int) or not 1 <= expires_minutes <= 10080:
                raise ValueError("expires_minutes 必须是 1–10080 的整数")
            expires_at = _format_iso(now_dt + timedelta(minutes=expires_minutes))

        if announcement_id is not None and str(announcement_id).strip():
            ann_id = _safe_id(str(announcement_id).strip(), "announcement_id")
        else:
            ann_id = f"ann-{now_dt.strftime('%Y%m%d%H%M%S')}-{secrets.token_hex(3)}"

        with _cross_platform_lock(self._announcements_lock_path()):
            doc = self._load_announcements_doc()
            items = list(doc.get("announcements") or [])
            if any(isinstance(x, dict) and x.get("id") == ann_id for x in items):
                raise FileExistsError(f"公告 ID 已存在：{ann_id}")
            record: dict[str, Any] = {
                "id": ann_id,
                "title": clean_title,
                "body": clean_body,
                "severity": sev,
                "require_ack": require_ack,
                "public": public,
                "active": True,
                "created_by": aid,
                "created_at": now_iso,
                "updated_at": now_iso,
                "expires_at": expires_at,
                "delivered_to": {aid: now_iso},
                "acked_by": {aid: {"acked_at": now_iso, "note": "publisher"}},
            }
            items.insert(0, record)
            doc["schema_version"] = 1
            doc["updated_at"] = now_iso
            doc["announcements"] = items
            _atomic_write_json(self._announcements_path(), doc)
        return {"ok": True, "announcement": record}

    def deactivate_announcement(
        self,
        *,
        announcement_id: str,
        actor_id: str,
        active: bool = False,
    ) -> dict[str, Any]:
        """停用或重新启用指定公告。"""
        ann_id = _safe_id(announcement_id, "announcement_id")
        _safe_id(actor_id, "actor_id")
        if type(active) is not bool:
            raise ValueError("active 必须为布尔值")
        now_iso = self._now_iso()
        with _cross_platform_lock(self._announcements_lock_path()):
            doc = self._load_announcements_doc()
            items = list(doc.get("announcements") or [])
            target = next((x for x in items if isinstance(x, dict) and x.get("id") == ann_id), None)
            if target is None:
                raise KeyError(f"公告不存在：{ann_id}")
            target["active"] = active
            target["updated_at"] = now_iso
            target["updated_by"] = actor_id
            doc["updated_at"] = now_iso
            doc["announcements"] = items
            _atomic_write_json(self._announcements_path(), doc)
        return {"ok": True, "announcement": target}

    def ack_announcement(
        self,
        *,
        announcement_id: str,
        agent_id: str,
        note: str = "",
    ) -> dict[str, Any]:
        """签收单条公告或批量签收全部当前生效公告（`announcement_id="all"`）。"""
        aid = _safe_id(agent_id, "agent_id")
        raw_target = str(announcement_id or "").strip()
        if not raw_target:
            raise ValueError("announcement_id 不能为空（可传具体公告 ID 或 \"all\"）")
        is_all = raw_target.lower() == "all"
        target_id = "all" if is_all else _safe_id(raw_target, "announcement_id")
        clean_note = str(note or "").strip()[:300]

        now_dt = self._now_utc()
        now_iso = _format_iso(now_dt)
        acked_ids: list[str] = []
        remaining_pending: list[str] = []

        with _cross_platform_lock(self._announcements_lock_path()):
            doc = self._load_announcements_doc()
            items = list(doc.get("announcements") or [])
            found = False
            changed = False
            for item in items:
                if not isinstance(item, dict):
                    continue
                iid = str(item.get("id") or "")
                is_live = bool(item.get("active", False)) and not _is_announcement_expired(item, now_dt)
                delivered = item.setdefault("delivered_to", {})
                acked = item.setdefault("acked_by", {})
                should_ack = (is_all and is_live) or (not is_all and iid == target_id)
                if should_ack:
                    found = True
                    if aid not in delivered:
                        delivered[aid] = now_iso
                        changed = True
                    if aid not in acked:
                        acked[aid] = {"acked_at": now_iso, "note": clean_note}
                        changed = True
                    acked_ids.append(iid)
                if is_live and bool(item.get("require_ack", True)) and aid not in acked:
                    remaining_pending.append(iid)

            if not is_all and not found:
                raise KeyError(f"公告不存在：{target_id}")
            if changed:
                doc["updated_at"] = now_iso
                doc["announcements"] = items
                _atomic_write_json(self._announcements_path(), doc)

        return {
            "ok": True,
            "agent_id": aid,
            "acked_ids": acked_ids,
            "remaining_pending_ack_ids": remaining_pending,
        }

    def list_announcements(self, *, include_inactive: bool = False) -> dict[str, Any]:
        """返回公告管理视图（含已读/已签收计数与名单，仅限 HQ 管理接口使用）。"""
        now_dt = self._now_utc()
        doc = self._load_announcements_doc()
        rows: list[dict[str, Any]] = []
        for item in doc.get("announcements") or []:
            if not isinstance(item, dict):
                continue
            expired = _is_announcement_expired(item, now_dt)
            is_live = bool(item.get("active", False)) and not expired
            if not include_inactive and not is_live:
                continue
            delivered = item.get("delivered_to") if isinstance(item.get("delivered_to"), dict) else {}
            acked = item.get("acked_by") if isinstance(item.get("acked_by"), dict) else {}
            rows.append(
                {
                    "id": str(item.get("id") or ""),
                    "title": str(item.get("title") or ""),
                    "body": str(item.get("body") or ""),
                    "severity": str(item.get("severity") or "urgent"),
                    "require_ack": bool(item.get("require_ack", True)),
                    "public": bool(item.get("public", False)),
                    "active": bool(item.get("active", False)),
                    "expired": expired,
                    "is_live": is_live,
                    "created_by": item.get("created_by"),
                    "created_at": item.get("created_at"),
                    "updated_at": item.get("updated_at"),
                    "expires_at": item.get("expires_at"),
                    "delivered_count": len(delivered),
                    "acked_count": len(acked),
                    "delivered_to": dict(delivered),
                    "acked_by": dict(acked),
                }
            )
        return {
            "ok": True,
            "count": len(rows),
            "announcements": rows,
        }

    def pending_announcements_for_agent(
        self,
        agent_id: str,
        *,
        mark_delivered: bool = True,
    ) -> dict[str, list[dict[str, Any]]]:
        """返回指定节点尚未签收的生效公告及强制签收子集；仅首次送达时加锁写盘。"""
        aid = str(agent_id or "").strip()
        if not aid:
            return {"active": [], "pending_ack": []}
        now_dt = self._now_utc()
        doc = self._load_announcements_doc()
        raw_items = doc.get("announcements") or []
        if not raw_items:
            return {"active": [], "pending_ack": []}

        active: list[dict[str, Any]] = []
        pending_ack: list[dict[str, Any]] = []
        need_mark = False
        for item in raw_items:
            if not isinstance(item, dict):
                continue
            if not bool(item.get("active", False)) or _is_announcement_expired(item, now_dt):
                continue
            acked = item.get("acked_by") if isinstance(item.get("acked_by"), dict) else {}
            if aid in acked:
                continue
            delivered = item.get("delivered_to") if isinstance(item.get("delivered_to"), dict) else {}
            if mark_delivered and aid not in delivered:
                need_mark = True
            view = _compact_agent_view(item)
            active.append(view)
            if view["require_ack"]:
                pending_ack.append(view)

        if need_mark:
            now_iso = _format_iso(now_dt)
            with _cross_platform_lock(self._announcements_lock_path()):
                latest = self._load_announcements_doc()
                changed = False
                for item in latest.get("announcements") or []:
                    if not isinstance(item, dict):
                        continue
                    if not bool(item.get("active", False)) or _is_announcement_expired(item, now_dt):
                        continue
                    acked = item.get("acked_by") if isinstance(item.get("acked_by"), dict) else {}
                    if aid in acked:
                        continue
                    delivered = item.setdefault("delivered_to", {})
                    if aid not in delivered:
                        delivered[aid] = now_iso
                        changed = True
                if changed:
                    latest["updated_at"] = now_iso
                    _atomic_write_json(self._announcements_path(), latest)

        return {"active": active, "pending_ack": pending_ack}

    def public_announcements(self) -> list[dict[str, Any]]:
        """返回面向公开看板的精简公告列表（仅 `public=True` 且生效未过期）。"""
        now_dt = self._now_utc()
        doc = self._load_announcements_doc()
        out: list[dict[str, Any]] = []
        for item in doc.get("announcements") or []:
            if not isinstance(item, dict):
                continue
            if not bool(item.get("active", False)) or not bool(item.get("public", False)):
                continue
            if _is_announcement_expired(item, now_dt):
                continue
            out.append(
                {
                    "id": str(item.get("id") or ""),
                    "title": str(item.get("title") or ""),
                    "body": str(item.get("body") or ""),
                    "severity": str(item.get("severity") or "urgent"),
                    "created_at": item.get("created_at"),
                }
            )
        return out
