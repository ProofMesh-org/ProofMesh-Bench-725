#!/usr/bin/env python3
"""1227 科研大黑板 + 工具库注册表契约（纯标准库，零第三方依赖）。

定位：
- 与独立科研知识大仓（如 `ProofMesh-org/ProofMesh-KB-LAMPAS`）解耦挂载；
- 大黑板置顶视图 **只返回核心摘要、状态分布、开放悬赏、死路墓碑与精确 GitHub 索引链接**，
  避免 10–50 个 Agent 并发协作时的上下文爆炸；
- 所有新投递卡片强制写入 `kb/v3/_drafts/`（`draft` 门卫状态），未经非作者复核或 Lean 4.36.0
  内核核验绝不混入正式基石；
- 支持纯黑板独立闭环：`list_drafts` / `review_draft`（晋级 `reviewed`/`verified` 或证伪 `refuted`
  并传播下游 `needs_recheck` 标记）；
- 支持 4 种自然生态位异步认领悬赏（带 TTL 租约过期自动回收与主动/强制退单）；
- 支持轻量编辑部周期性“擦黑板”（增删悬赏、回收过期租约、重生成置顶 `BLACKBOARD.md`）。
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import secrets
import stat
import sys as _sys
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

# File-based loaders need the same sibling search path as workbench_cli.
_here = str(Path(__file__).resolve().parent)
if _here not in _sys.path:
    _sys.path.insert(0, _here)

from _blackboard_announcements import _AnnouncementMixin
from _blackboard_bounties import _BountyMixin
from _blackboard_drafts import _DraftMixin
from _blackboard_routes import _RouteMixin
from _hq_lemma_gap import alert_status
from _blackboard_common import (
    CHANNEL_FIELDS, CHANNEL_FIELD_LIMIT, CHANNEL_LIST_LIMIT, DEFAULT_BOUNTY_TTL_MINUTES,
    DEFAULT_KB_GITHUB_URL, DEFAULT_KB_REF, KNOWN_FAMILIES, SHORT_BOUNTY_TTL_MINUTES,
    SHORT_TASKS, STANDARD_LEAN_AXIOMS, VALID_CATEGORIES, VALID_PRIORITIES, VALID_REVIEW_DECISIONS,
    VALID_ROLES, VALID_MODEL_TIERS, _CHANNEL_RECORD_BYTES, _ID_RE, _PROCESS_LOCKS, _PROCESS_LOCKS_GUARD,
    _REVIEW_PLACEHOLDERS, _atomic_write_json, _atomic_write_text, _channel_fields,
    _cross_platform_lock, _format_iso, _is_bounty_expired, _is_core, _lease_minutes, _max_lease_minutes,
    _model_family, _parse_iso, _reap_expired_bounties, _requires_double_review, _resolve_model_tier, _review_gate,
    _review_placeholder, _safe_id, _task_type, _verified_family, provisioned_family,
    starts_with_review_placeholder, validate_review_evidence,
)


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _now_iso() -> str:
    return _format_iso(_now_utc())


def resolve_kb_repo_dir(repo_root: Path | None = None) -> Path | None:
    """按优先级解析独立知识大仓本地目录。"""
    env_dir = os.environ.get("PM1227_KB_REPO_DIR", "").strip()
    if env_dir:
        return Path(env_dir)
    if repo_root is not None:
        ext = repo_root / "external_kb"
        if ext.is_dir():
            return ext
        # Existing checkouts retain their local directory name after a GitHub rename.
        for name in ("ProofMesh-KB-LAMPAS", "ProofMesh-KB-725-1227"):
            sibling = repo_root.parent / name
            if sibling.is_dir():
                return sibling
    return None


def _run_lean_verify(
    source: str,
    declaration: str,
    lean_command: list[str] | None = None,
    *,
    expected_type: str | None = None,
) -> dict[str, Any]:
    if __package__:
        from .verifier import verify_lean_source
    else:
        from verifier import verify_lean_source
    if expected_type is not None:
        return verify_lean_source(
            source, declaration=declaration, expected_type=expected_type, command=lean_command
        )
    return verify_lean_source(source, declaration=declaration, command=lean_command)


def _run_three_way_replay(
    original_src: str,
    removed_src: str,
    replacement_src: str | None = None,
    *,
    declaration: str,
    lean_command: list[str] | None = None,
) -> dict[str, Any]:
    if __package__:
        from .verifier import three_way_replay
    else:
        from verifier import three_way_replay
    return three_way_replay(
        original_src, removed_src, replacement_src, declaration=declaration, command=lean_command
    )


class BlackboardStore(_AnnouncementMixin, _BountyMixin, _DraftMixin, _RouteMixin):
    """独立知识大仓之上的轻量化大黑板与工具库访问器。"""

    def __init__(
        self,
        kb_repo_dir: str | Path,
        *,
        github_repo_url: str | None = None,
        github_ref: str = DEFAULT_KB_REF,
    ) -> None:
        self.root = Path(kb_repo_dir).resolve()
        self.github_url = (
            (github_repo_url or os.environ.get("PM1227_KB_GITHUB_URL") or DEFAULT_KB_GITHUB_URL)
            .strip()
            .rstrip("/")
        )
        self.github_ref = (github_ref or DEFAULT_KB_REF).strip() or DEFAULT_KB_REF

    # Resolve these hooks on each call so all operations use the same clock and verifier.
    @staticmethod
    def _now_utc() -> datetime:
        return _now_utc()

    @staticmethod
    def _now_iso() -> str:
        return _now_iso()

    @staticmethod
    def _run_lean_verify(
        source: str,
        declaration: str,
        lean_command: list[str] | None = None,
        *,
        expected_type: str | None = None,
    ) -> dict[str, Any]:
        if expected_type is not None:
            return _run_lean_verify(source, declaration, lean_command=lean_command, expected_type=expected_type)
        return _run_lean_verify(source, declaration, lean_command=lean_command)

    @staticmethod
    def _run_three_way_replay(
        original_src: str,
        removed_src: str,
        replacement_src: str | None = None,
        *,
        declaration: str,
        lean_command: list[str] | None = None,
    ) -> dict[str, Any]:
        return _run_three_way_replay(
            original_src, removed_src, replacement_src, declaration=declaration, lean_command=lean_command
        )

    def github_blob(self, rel_path: str) -> str:
        rel = rel_path.replace("\\", "/").lstrip("/")
        return f"{self.github_url}/blob/{self.github_ref}/{rel}"

    def github_tree(self, rel_path: str) -> str:
        rel = rel_path.replace("\\", "/").lstrip("/")
        return f"{self.github_url}/tree/{self.github_ref}/{rel}"

    def _kb_v3_dir(self) -> Path:
        return self.root / "kb" / "v3"

    def _drafts_dir(self) -> Path:
        return self._kb_v3_dir() / "_drafts"

    def _bounties_path(self) -> Path:
        return self.root / "blackboard" / "bounties.json"

    def _state_path(self) -> Path:
        return self.root / "blackboard" / "state.json"

    def _registry_path(self) -> Path:
        return self.root / "tools" / "registry.json"

    def _read_json(self, path: Path, default: dict[str, Any]) -> dict[str, Any]:
        if not path.is_file():
            return dict(default)
        return json.loads(path.read_text(encoding="utf-8"))

    def _scan_formal_cards(self) -> tuple[dict[str, list[dict[str, Any]]], dict[str, int]]:
        kb_v3 = self._kb_v3_dir()
        by_cat: dict[str, list[dict[str, Any]]] = {c: [] for c in VALID_CATEGORIES}
        counts: dict[str, int] = {}
        for cat in VALID_CATEGORIES:
            cat_dir = kb_v3 / cat
            if not cat_dir.is_dir():
                continue
            for p in sorted(cat_dir.glob("*.json")):
                try:
                    doc = json.loads(p.read_text(encoding="utf-8"))
                except Exception:
                    continue
                ts = str(doc.get("trust_state") or doc.get("verification_status") or "draft")
                counts[ts] = counts.get(ts, 0) + 1
                rel = f"kb/v3/{cat}/{p.name}"
                by_cat[cat].append(
                    {
                        "entry_id": str(doc.get("entry_id") or p.stem),
                        "category": cat,
                        "title": str(doc.get("title") or doc.get("goal") or doc.get("statement") or p.stem)[:96],
                        "trust_state": ts,
                        "needs_recheck": bool(doc.get("needs_recheck", False)),
                        **alert_status(self, doc),
                        "path": rel,
                        "github_url": self.github_blob(rel),
                    }
                )
        return by_cat, counts

    def _draft_count(self) -> int:
        draft_dir = self._drafts_dir()
        if not draft_dir.is_dir():
            return 0
        return sum(1 for p in draft_dir.glob("*.json") if p.is_file())

    def overview(self, *, max_items: int = 8) -> dict[str, Any]:
        """仅返回置顶核心摘要与 GitHub 索引链接（防上下文爆炸）。"""
        limit = max(1, min(int(max_items), 30))
        by_cat, counts = self._scan_formal_cards()
        b_doc = self._read_json(self._bounties_path(), {"schema_version": 1, "bounties": []})
        bounties = list(b_doc.get("bounties") or [])
        now_dt = _now_utc()
        expired_list = [b for b in bounties if _is_bounty_expired(b, now_dt)]
        open_bounties = [b for b in bounties if b.get("status") == "open"]
        claimed_bounties = [b for b in bounties if b.get("status") == "claimed" and not _is_bounty_expired(b, now_dt)]
        in_review_bounties = [b for b in bounties if b.get("status") == "in_review"]
        completed_bounties = [b for b in bounties if b.get("status") == "completed"]
        completed_bounties.sort(key=lambda b: str(b.get("completed_at") or ""), reverse=True)
        agent_bounty_stats: dict[str, dict[str, int]] = {}
        for b in claimed_bounties:
            aid = str(b.get("claimed_by") or "").strip()
            if aid:
                agent_bounty_stats.setdefault(aid, {"claimed_count": 0, "in_review_count": 0, "completed_count": 0})["claimed_count"] += 1
        for b in in_review_bounties:
            aid = str(b.get("delivered_by") or b.get("claimed_by") or "").strip()
            if aid:
                agent_bounty_stats.setdefault(aid, {"claimed_count": 0, "in_review_count": 0, "completed_count": 0})["in_review_count"] += 1
        for b in completed_bounties:
            aid = str(b.get("delivered_by") or b.get("claimed_by") or b.get("completed_by") or "").strip()
            if aid:
                agent_bounty_stats.setdefault(aid, {"claimed_count": 0, "in_review_count": 0, "completed_count": 0})["completed_count"] += 1
        state = self._read_json(self._state_path(), {})
        drafts = self._draft_summaries()
        actionable_drafts = [d for d in drafts if not d.get("awaiting_author_revision")]
        awaiting_author_drafts = [d for d in drafts if d.get("awaiting_author_revision")]
        under_review_count = sum(1 for d in drafts if d.get("under_review_by"))
        actionable_with_wait = [d for d in actionable_drafts if isinstance(d.get("waiting_secs"), int)]
        oldest_actionable = max(actionable_with_wait, key=lambda d: int(d["waiting_secs"])) if actionable_with_wait else None
        waits_sorted = sorted(int(d["waiting_secs"]) for d in actionable_with_wait)
        median_actionable_secs = waits_sorted[len(waits_sorted) // 2] if waits_sorted else None
        draft_backlog = {
            "total": len(drafts),
            "actionable_count": len(actionable_drafts),
            "awaiting_author_count": len(awaiting_author_drafts),
            "under_review_count": under_review_count,
            "oldest_actionable_secs": int(oldest_actionable["waiting_secs"]) if oldest_actionable else None,
            "oldest_actionable_entry_id": str(oldest_actionable["entry_id"]) if oldest_actionable else None,
            "oldest_actionable_since": oldest_actionable.get("waiting_since") if oldest_actionable else None,
            "median_actionable_secs": median_actionable_secs,
        }
        bounty_pending_drafts: dict[str, list[str]] = {}
        for d in drafts:
            bid = d.get("bounty_id")
            if bid:
                bounty_pending_drafts.setdefault(str(bid), []).append(str(d.get("entry_id")))
        claimed_enriched: list[dict[str, Any]] = []
        for b in claimed_bounties:
            item = dict(b)
            claimed_dt = _parse_iso(b.get("claimed_at"))
            item["held_minutes"] = max(0, int((now_dt - claimed_dt).total_seconds() // 60)) if claimed_dt is not None else None
            item["renewal_count"] = int(b.get("renewal_count") or 0)
            item["text_only_renewals"] = int(b.get("text_only_renewals") or 0)
            bound_ids = bounty_pending_drafts.get(str(b.get("id") or ""), [])
            item["bound_draft_ids"] = list(bound_ids)
            item["has_artifact_progress"] = bool(b.get("has_artifact_progress")) or bool(bound_ids)
            claimed_enriched.append(item)
        # 从卡片派生队列，避免晋级时双写或重复告警。
        alerts = [
            {"entry_id": card["entry_id"], "reason": card["hq_reason"], "github_url": card["github_url"]}
            for cards in (drafts, *by_cat.values()) for card in cards
            if card.get("hq_reason") and card["hq_reason"] != "lemma_gap"
        ] + [
            {"entry_id": card["entry_id"], "reason": "lemma_gap", "event_id": event_id,
             "github_url": card["github_url"]}
            for cards in (drafts, *by_cat.values()) for card in cards
            for event_id in card.get("pending_lemma_gap_ids", [])
        ]
        total_cards = sum(len(v) for v in by_cat.values())
        routes_ov = self.routes_overview()
        active_route_explorers: list[dict[str, Any]] = []
        for rt in routes_ov["routes"]:
            for ex in (rt.get("active_explorers") or []):
                active_route_explorers.append(
                    {
                        "route_id": rt["route_id"],
                        "route_title": rt["title"],
                        "route_tier": rt["tier"],
                        **ex,
                    }
                )

        return {
            "ok": True,
            "kb_repo_url": self.github_url,
            "kb_ref": self.github_ref,
            "blackboard_url": self.github_blob("BLACKBOARD.md"),
            "bounties_url": self.github_blob("blackboard/bounties.json"),
            "routes_board_url": self.github_blob("blackboard/routes_board.json"),
            "moderator_protocol_url": self.github_blob("blackboard/MODERATOR_PROTOCOL.md"),
            "tools_url": self.github_blob("tools/registry.json"),
            "last_curated_at": state.get("last_curated_at"),
            "last_curator": state.get("last_curator"),
            "total_formal_cards": total_cards,
            "draft_queue_count": len(drafts),
            "draft_backlog": draft_backlog,
            "hq_alerts": alerts[:limit],
            "hq_alert_count": len(alerts),
            "acknowledged_lemma_gap_count": sum(
                card.get("acknowledged_lemma_gap_count", 0)
                for cards in (drafts, *by_cat.values()) for card in cards
            ),
            "route_hq_alerts": routes_ov["hq_alerts"][:limit],
            "route_hq_alert_count": routes_ov["hq_alert_count"],
            "routes_board": routes_ov["routes"][:limit],
            "active_route_explorers": active_route_explorers[:limit],
            "active_route_explorers_count": len(active_route_explorers),
            "trust_state_counts": counts,
            "category_counts": {k: len(v) for k, v in by_cat.items() if v},
            "open_bounties": open_bounties[:limit],
            "open_bounties_count": len(open_bounties),
            "claimed_bounties": claimed_enriched[:limit],
            "claimed_bounties_count": len(claimed_bounties),
            "agent_bounty_stats": agent_bounty_stats,
            "in_review_bounties": in_review_bounties[:limit],
            "in_review_bounties_count": len(in_review_bounties),
            "completed_bounties": completed_bounties[:limit],
            "completed_bounties_count": len(completed_bounties),
            "bounty_pending_drafts": bounty_pending_drafts,
            "expired_reclaimable_count": len(expired_list),
            "pillars_lemmas": by_cat["lemmas"][:limit],
            "active_routes": by_cat["routes"][:limit],
            "deadend_tombstones": (by_cat["barriers"] + by_cat["counterexamples"])[:limit],
        }

    def _channel_path(self, channel: str) -> Path:
        if not isinstance(channel, str) or channel not in CHANNEL_FIELDS:
            raise ValueError("channel 必须是 finding、critique 或 handoff")
        path = self.root / "blackboard" / "channels" / f"{channel}.jsonl"
        if path.resolve() != path or path.is_symlink():
            raise ValueError("频道路径禁止使用符号链接")
        return path

    def post_channel(self, *, channel: str, author_id: str, fields: dict[str, str]) -> dict[str, Any]:
        """仅追加讨论记录，不修改知识卡、复核或悬赏状态。"""
        path = self._channel_path(channel)
        if not isinstance(author_id, str):
            raise ValueError("author_id 必须为字符串")
        post = {
            "post_id": f"{channel}-{secrets.token_hex(12)}",
            "channel": channel,
            "author_id": _safe_id(author_id, "author_id"),
            "fields": _channel_fields(channel, fields),
            "created_at": _now_utc().isoformat(timespec="microseconds"),
        }
        raw = (json.dumps(post, ensure_ascii=False) + "\n").encode("utf-8")
        if len(raw) > _CHANNEL_RECORD_BYTES:
            raise ValueError("频道消息过长")
        path.parent.mkdir(parents=True, exist_ok=True)
        flags = os.O_APPEND | os.O_WRONLY | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        with os.fdopen(os.open(path, flags, 0o600), "ab") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError("频道必须写入独立的普通文件")
            stream.write(raw)
        return {"ok": True, "post": post}

    def _retractions_path(self) -> Path:
        path = self.root / "blackboard" / "channels" / "retractions.jsonl"
        if path.resolve() != path or path.is_symlink():
            raise ValueError("撤回墓碑路径禁止使用符号链接")
        return path

    def _load_retracted_post_ids(self) -> set[str]:
        path = self._retractions_path()
        if not path.is_file():
            return set()
        ids: set[str] = set()
        with path.open("rb") as stream:
            for line in stream:
                try:
                    row = json.loads(line)
                    pid = row.get("post_id")
                    if isinstance(pid, str) and pid:
                        ids.add(pid)
                except Exception:
                    continue
        return ids

    def retract_channel_post(
        self,
        *,
        post_id: str,
        author_id: str,
        reason: str = "",
        can_curate: bool = False,
    ) -> dict[str, Any]:
        """仅允许原帖作者或指挥部撤回频道消息（保留追加墓碑，不篡改原始 jsonl）。"""
        pid = _safe_id(post_id, "post_id")
        aid = _safe_id(author_id, "author_id")
        found_channel: str | None = None
        orig_author: str | None = None
        for name in CHANNEL_FIELDS:
            cpath = self._channel_path(name)
            if not cpath.is_file():
                continue
            with cpath.open("rb") as stream:
                for raw_line in stream:
                    try:
                        row = json.loads(raw_line)
                    except Exception:
                        continue
                    if row.get("post_id") == pid:
                        found_channel = name
                        orig_author = str(row.get("author_id") or "").strip()
                        break
            if found_channel is not None:
                break
        if found_channel is None:
            raise FileNotFoundError(f"频道消息不存在：{pid}")
        if orig_author != aid and not can_curate:
            raise PermissionError(f"仅原帖作者 ({orig_author}) 或指挥部可撤回消息：{pid}")
        retracted_ids = self._load_retracted_post_ids()
        if pid in retracted_ids:
            return {
                "ok": True,
                "post_id": pid,
                "channel": found_channel,
                "already_retracted": True,
            }
        rec = {
            "post_id": pid,
            "channel": found_channel,
            "original_author_id": orig_author,
            "retracted_by": aid,
            "reason": str(reason or "").strip()[:300],
            "retracted_at": _now_utc().isoformat(timespec="microseconds"),
        }
        raw = (json.dumps(rec, ensure_ascii=False) + "\n").encode("utf-8")
        rpath = self._retractions_path()
        rpath.parent.mkdir(parents=True, exist_ok=True)
        flags = os.O_APPEND | os.O_WRONLY | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        with os.fdopen(os.open(rpath, flags, 0o600), "ab") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError("撤回墓碑必须写入独立的普通文件")
            stream.write(raw)
        return {"ok": True, "retracted": rec}

    def list_channel_posts(
        self,
        *,
        channel: str | None = None,
        limit: int = 20,
        query: str | None = None,
        author_id: str | None = None,
        include_retracted: bool = False,
    ) -> dict[str, Any]:
        """每个频道只读末尾的有限字节，再合并为最新消息列表；支持按 query / author_id 筛选并默认隐藏已撤回消息。"""
        if type(limit) is not int or not 1 <= limit <= CHANNEL_LIST_LIMIT:
            raise ValueError(f"limit 必须是 1–{CHANNEL_LIST_LIMIT} 的整数")
        needle: str | None = None
        if query is not None:
            if not isinstance(query, str):
                raise ValueError("query 必须为字符串")
            q = query.strip()
            if len(q) > 120:
                raise ValueError("query 长度不能超过 120 字符")
            if q:
                needle = q.lower()
        author_filter: str | None = None
        if author_id is not None:
            if not isinstance(author_id, str):
                raise ValueError("author_id 必须为字符串")
            af = author_id.strip()
            if af:
                author_filter = _safe_id(af, "author_id")
        retracted_ids = self._load_retracted_post_ids()
        filtering = needle is not None or author_filter is not None
        scan_limit = min(500, max(limit * 10, 200)) if (filtering or retracted_ids) else limit
        posts = []
        for name in CHANNEL_FIELDS if channel is None else (channel,):
            path = self._channel_path(name)
            if not path.is_file():
                continue
            with path.open("rb") as stream:
                size = stream.seek(0, os.SEEK_END)
                stream.seek(max(0, size - scan_limit * _CHANNEL_RECORD_BYTES))
                lines = stream.read(scan_limit * _CHANNEL_RECORD_BYTES).split(b"\n")
            # Ignore an incomplete final append and never return arbitrary imported metadata.
            for line in lines[:-1][-scan_limit:]:
                try:
                    row = json.loads(line)
                    if row["channel"] != name or not isinstance(row["created_at"], str):
                        continue
                    post_obj = {
                        "post_id": _safe_id(row["post_id"]), "channel": name,
                        "author_id": _safe_id(row["author_id"]),
                        "fields": _channel_fields(name, row["fields"]),
                        "created_at": row["created_at"],
                    }
                except (KeyError, TypeError, ValueError, RecursionError):
                    continue
                is_retracted = post_obj["post_id"] in retracted_ids
                if is_retracted and not include_retracted:
                    continue
                if is_retracted:
                    post_obj["retracted"] = True
                if author_filter is not None and post_obj["author_id"] != author_filter:
                    continue
                if needle is not None:
                    haystack = " ".join(
                        [post_obj["post_id"], post_obj["author_id"], *post_obj["fields"].values()]
                    ).lower()
                    if needle not in haystack:
                        continue
                posts.append(post_obj)
        posts.sort(key=lambda row: row["created_at"], reverse=True)
        out: dict[str, Any] = {"ok": True, "posts": posts[:limit]}
        if filtering:
            out["matched_total"] = len(posts)
        return out

    def list_tools(self, *, category: str | None = None) -> dict[str, Any]:
        """读取第三方工具库风格注册表（`tools/registry.json`）。"""
        doc = self._read_json(self._registry_path(), {"schema_version": 1, "tools": []})
        tools = list(doc.get("tools") or [])
        if category:
            cat = str(category).strip().lower()
            tools = [t for t in tools if str(t.get("category") or "").lower() == cat]
        return {
            "ok": True,
            "registry_url": self.github_blob("tools/registry.json"),
            "count": len(tools),
            "tools": tools,
        }
