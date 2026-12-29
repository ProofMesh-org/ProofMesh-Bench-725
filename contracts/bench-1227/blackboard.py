#!/usr/bin/env python3
"""1227 科研大黑板 + 工具库注册表契约（纯标准库，零第三方依赖）。

定位：
- 与独立科研知识大仓（如 `ProofMesh-org/ProofMesh-KB-725-1227`）解耦挂载；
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
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

DEFAULT_KB_GITHUB_URL = "https://github.com/ProofMesh-org/ProofMesh-KB-725-1227"
DEFAULT_KB_REF = "main"
DEFAULT_BOUNTY_TTL_MINUTES = 90
STANDARD_LEAN_AXIOMS = frozenset({"propext", "Classical.choice", "Quot.sound"})
VALID_ROLES = ("explorer", "refuter", "formalizer", "synthesizer")
VALID_PRIORITIES = ("P0", "P1", "P2")
VALID_REVIEW_DECISIONS = ("accepted", "needs_revision", "refuted")
VALID_BOARD_CHANNELS = ("idea", "insight", "assessment", "question", "handoff")
VALID_STANCES = ("support", "concern", "unreasonable")
DOWNGRADE_MIN_UNREASONABLE = 3
DOWNGRADE_MIN_RATIO = 0.60
DOWNGRADE_DELTA = 20
FREEZE_WARN_MIN_UNREASONABLE = 5
FREEZE_WARN_MIN_RATIO = 0.75
VALID_CATEGORIES = (
    "problems",
    "routes",
    "lemmas",
    "conjectures",
    "barriers",
    "counterexamples",
    "experiments",
    "tools",
    "references",
    "handoffs",
)
_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{1,95}$")
_PROCESS_LOCKS: dict[str, threading.Lock] = {}
_PROCESS_LOCKS_GUARD = threading.Lock()


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _format_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _now_iso() -> str:
    return _format_iso(_now_utc())


def _parse_iso(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def _atomic_write_json(path: Path, obj: dict[str, Any]) -> None:
    _atomic_write_text(path, json.dumps(obj, ensure_ascii=False, indent=2) + "\n")


@contextlib.contextmanager
def _cross_platform_lock(lock_path: Path) -> Iterator[None]:
    """跨平台（Windows/POSIX）进程内 + 文件锁。"""
    key = str(lock_path.resolve())
    with _PROCESS_LOCKS_GUARD:
        tlock = _PROCESS_LOCKS.setdefault(key, threading.Lock())
    with tlock:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with lock_path.open("a+", encoding="utf-8") as fh:
            if os.name == "posix":
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            else:
                yield


def _safe_id(value: str, label: str = "id") -> str:
    text = str(value or "").strip()
    if not _ID_RE.fullmatch(text):
        raise ValueError(f"非法 {label}：{text!r}（仅允许字母数字与 ._-，长度 2–96）")
    return text


def _is_bounty_expired(bounty: dict[str, Any], now_dt: datetime) -> bool:
    if bounty.get("status") != "claimed":
        return False
    exp = _parse_iso(bounty.get("lease_expires_at"))
    return exp is not None and exp <= now_dt


def _compute_tier(weight: int, status: str) -> str:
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


def _tally_assessments(assessments: dict[str, Any]) -> dict[str, Any]:
    support = concern = unreasonable = 0
    for rec in assessments.values():
        st = str((rec or {}).get("stance") or "")
        if st == "support":
            support += 1
        elif st == "concern":
            concern += 1
        elif st == "unreasonable":
            unreasonable += 1
    total = support + concern + unreasonable
    ratio = round(unreasonable / total, 4) if total else 0.0
    return {
        "support": support,
        "concern": concern,
        "unreasonable": unreasonable,
        "total": total,
        "unreasonable_ratio": ratio,
    }


def _reap_expired_bounties(bounties: list[dict[str, Any]], now_dt: datetime) -> list[str]:
    """就地回收所有租约到期的悬赏，返回被回收的悬赏 ID 列表。"""
    reaped: list[str] = []
    now_str = _format_iso(now_dt)
    for b in bounties:
        if _is_bounty_expired(b, now_dt):
            prev_owner = b.get("claimed_by")
            b["status"] = "open"
            b["last_expired_by"] = prev_owner
            b["expired_at"] = now_str
            b["claimed_by"] = None
            b["claimed_role"] = None
            b["claimed_at"] = None
            b["lease_expires_at"] = None
            reaped.append(str(b.get("id")))
    return reaped


def resolve_kb_repo_dir(repo_root: Path | None = None) -> Path | None:
    """按优先级解析独立知识大仓本地目录。"""
    env_dir = os.environ.get("PM1227_KB_REPO_DIR", "").strip()
    if env_dir:
        return Path(env_dir)
    if repo_root is not None:
        ext = repo_root / "external_kb"
        if ext.is_dir():
            return ext
        sibling = repo_root.parent / "ProofMesh-KB-725-1227"
        if sibling.is_dir():
            return sibling
    return None


def _run_lean_verify(source: str, declaration: str, lean_command: list[str] | None = None) -> dict[str, Any]:
    if __package__:
        from .verifier import verify_lean_source
    else:
        from verifier import verify_lean_source
    return verify_lean_source(source, declaration=declaration, command=lean_command)


class BlackboardStore:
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

    def _board_path(self) -> Path:
        return self.root / "blackboard" / "board.json"

    def _routes_board_path(self) -> Path:
        return self.root / "blackboard" / "routes_board.json"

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

    def _find_formal_path(self, entry_id: str) -> Path | None:
        kb_v3 = self._kb_v3_dir()
        for cat in VALID_CATEGORIES:
            cand = kb_v3 / cat / f"{entry_id}.json"
            if cand.is_file():
                return cand
        return None

    def _propagate_refutation(self, refuted_by_id: str, targets: list[str]) -> list[str]:
        """将证伪目标与 `depends_on` 依赖它们的正式卡片标记为 `needs_recheck`。"""
        target_set = {t.strip() for t in targets if isinstance(t, str) and t.strip()}
        if not target_set:
            return []
        marked: list[str] = []
        kb_v3 = self._kb_v3_dir()
        now = _now_iso()
        for cat in VALID_CATEGORIES:
            cat_dir = kb_v3 / cat
            if not cat_dir.is_dir():
                continue
            for p in sorted(cat_dir.glob("*.json")):
                try:
                    doc = json.loads(p.read_text(encoding="utf-8"))
                except Exception:
                    continue
                eid = str(doc.get("entry_id") or p.stem)
                if eid == refuted_by_id:
                    continue
                deps = {str(x).strip() for x in (doc.get("depends_on") or []) if str(x).strip()}
                if eid in target_set or (deps & target_set):
                    doc["needs_recheck"] = True
                    doc["stale_reason"] = f"refuted_by:{refuted_by_id}"
                    doc["stale_marked_at"] = now
                    _atomic_write_json(p, doc)
                    marked.append(eid)
        return marked

    def _update_bounty_after_review(self, bounty_id: str, action: str, actor_id: str) -> dict[str, Any] | None:
        if action not in ("complete", "reopen"):
            raise ValueError(f"非法 bounty_action：{action!r}，可选 ('complete', 'reopen')")
        bp = self._bounties_path()
        with _cross_platform_lock(self.root / "blackboard" / ".bounties.lock"):
            doc = self._read_json(bp, {"schema_version": 1, "bounties": []})
            bounties = list(doc.get("bounties") or [])
            target = next((b for b in bounties if b.get("id") == bounty_id), None)
            if target is None:
                return None
            now = _now_iso()
            if action == "complete":
                target["status"] = "completed"
                target["completed_at"] = now
                target["completed_by"] = actor_id
                target["lease_expires_at"] = None
            else:
                target["status"] = "open"
                target["claimed_by"] = None
                target["claimed_role"] = None
                target["claimed_at"] = None
                target["lease_expires_at"] = None
                target["reopened_at"] = now
            doc["updated_at"] = now
            doc["bounties"] = bounties
            _atomic_write_json(bp, doc)
            return dict(target)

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
        state = self._read_json(self._state_path(), {})
        total_cards = sum(len(v) for v in by_cat.values())
        routes_ranking = self._summarize_routes_ranking(limit=limit)
        recent_messages = self.list_board_messages(limit=min(limit, 8)).get("messages", [])

        return {
            "ok": True,
            "kb_repo_url": self.github_url,
            "kb_ref": self.github_ref,
            "blackboard_url": self.github_blob("BLACKBOARD.md"),
            "bounties_url": self.github_blob("blackboard/bounties.json"),
            "routes_board_url": self.github_blob("blackboard/routes_board.json"),
            "board_url": self.github_blob("blackboard/board.json"),
            "moderator_protocol_url": self.github_blob("blackboard/MODERATOR_PROTOCOL.md"),
            "tools_url": self.github_blob("tools/registry.json"),
            "last_curated_at": state.get("last_curated_at"),
            "last_curator": state.get("last_curator"),
            "total_formal_cards": total_cards,
            "draft_queue_count": self._draft_count(),
            "trust_state_counts": counts,
            "category_counts": {k: len(v) for k, v in by_cat.items() if v},
            "open_bounties": open_bounties[:limit],
            "claimed_bounties": claimed_bounties[:limit],
            "claimed_bounties_count": len(claimed_bounties),
            "expired_reclaimable_count": len(expired_list),
            "routes_ranking": routes_ranking,
            "recent_board_messages": recent_messages,
            "pillars_lemmas": by_cat["lemmas"][:limit],
            "active_routes": by_cat["routes"][:limit],
            "deadend_tombstones": (by_cat["barriers"] + by_cat["counterexamples"])[:limit],
        }

    def _summarize_routes_ranking(self, *, limit: int = 20) -> list[dict[str, Any]]:
        doc = self._read_json(self._routes_board_path(), {"schema_version": 1, "routes": []})
        routes = list(doc.get("routes") or [])
        items: list[dict[str, Any]] = []
        for r in routes:
            weight = int(r.get("weight", 0))
            status = str(r.get("status") or "active")
            tally = _tally_assessments(dict(r.get("assessments") or {}))
            items.append(
                {
                    "route_id": str(r.get("route_id") or ""),
                    "title": str(r.get("title") or r.get("route_id") or ""),
                    "summary": str(r.get("summary") or "")[:160],
                    "weight": weight,
                    "tier": _compute_tier(weight, status),
                    "status": status,
                    "votes": tally,
                    "auto_downgrade_level": int(r.get("auto_downgrade_level", 0)),
                    "last_activity_at": r.get("last_activity_at"),
                }
            )
        items.sort(key=lambda x: (-x["weight"], x["route_id"]))
        return items[:limit]

    def post_board_message(
        self,
        *,
        channel: str,
        author_id: str,
        title: str,
        content: str,
        route_id: str | None = None,
        refs: list[str] | None = None,
        stance: str | None = None,
    ) -> dict[str, Any]:
        """向多频道综合大黑板发帖（交换证明思路、数学洞察、路线评估、卡点求助、阶段交接）。"""
        ch = str(channel or "").strip().lower()
        if ch not in VALID_BOARD_CHANNELS:
            raise ValueError(f"非法黑板频道：{ch!r}，可选 {VALID_BOARD_CHANNELS}")
        aid = _safe_id(author_id, "author_id")
        t = str(title or "").strip()
        c = str(content or "").strip()
        if not t:
            raise ValueError("title 不能为空")
        if not c:
            raise ValueError("content 不能为空")
        if len(c) > 4000:
            raise ValueError("content 长度超过 4000 字符上限")
        if stance is not None and stance not in VALID_STANCES:
            raise ValueError(f"非法立场 stance：{stance!r}，可选 {VALID_STANCES}")
        rid = _safe_id(route_id, "route_id") if route_id else None
        now_dt = _now_utc()
        now_str = _format_iso(now_dt)
        msg_id = f"msg-{now_dt.strftime('%Y%m%d')}-{secrets.token_hex(3)}"
        entry = {
            "id": msg_id,
            "channel": ch,
            "author_id": aid,
            "title": t[:140],
            "content": c,
            "route_id": rid,
            "stance": stance,
            "refs": [str(x).strip() for x in (refs or []) if str(x).strip()][:20],
            "created_at": now_str,
        }
        bp = self._board_path()
        with _cross_platform_lock(self.root / "blackboard" / ".board.lock"):
            doc = self._read_json(bp, {"schema_version": 1, "messages": []})
            messages = list(doc.get("messages") or [])
            messages.append(entry)
            doc["updated_at"] = now_str
            doc["messages"] = messages[-500:]
            _atomic_write_json(bp, doc)
        return {
            "ok": True,
            "message": {
                "id": msg_id,
                "channel": ch,
                "author_id": aid,
                "title": entry["title"],
                "route_id": rid,
                "stance": stance,
                "created_at": now_str,
            },
            "board_url": self.github_blob("blackboard/board.json"),
        }

    def list_board_messages(
        self,
        *,
        channel: str | None = None,
        route_id: str | None = None,
        limit: int = 20,
    ) -> dict[str, Any]:
        """按频道或路线倒序查询大黑板消息摘要。"""
        lim = max(1, min(int(limit), 100))
        ch_filter = str(channel).strip().lower() if channel else None
        if ch_filter and ch_filter not in VALID_BOARD_CHANNELS:
            raise ValueError(f"非法黑板频道：{ch_filter!r}，可选 {VALID_BOARD_CHANNELS}")
        rid_filter = _safe_id(route_id, "route_id") if route_id else None
        doc = self._read_json(self._board_path(), {"schema_version": 1, "messages": []})
        messages = list(doc.get("messages") or [])
        filtered = []
        for m in reversed(messages):
            if ch_filter and m.get("channel") != ch_filter:
                continue
            if rid_filter and m.get("route_id") != rid_filter:
                continue
            filtered.append(m)
            if len(filtered) >= lim:
                break
        return {
            "ok": True,
            "count": len(filtered),
            "messages": filtered,
            "board_url": self.github_blob("blackboard/board.json"),
        }

    def upsert_route(
        self,
        *,
        route_id: str,
        title: str,
        summary: str,
        actor_id: str,
        initial_weight: int = 50,
        tags: list[str] | None = None,
    ) -> dict[str, Any]:
        """指挥部创建或更新数学路线条目。"""
        rid = _safe_id(route_id, "route_id")
        aid = _safe_id(actor_id, "actor_id")
        t = str(title or "").strip()
        if not t:
            raise ValueError("路线 title 不能为空")
        w = max(0, min(int(initial_weight), 100))
        now = _now_iso()
        rp = self._routes_board_path()
        with _cross_platform_lock(self.root / "blackboard" / ".routes.lock"):
            doc = self._read_json(rp, {"schema_version": 1, "routes": []})
            routes = list(doc.get("routes") or [])
            target = next((r for r in routes if r.get("route_id") == rid), None)
            if target is None:
                status = "frozen" if w == 0 else "active"
                target = {
                    "route_id": rid,
                    "title": t[:140],
                    "summary": str(summary or "").strip()[:600],
                    "tags": [str(x).strip() for x in (tags or []) if str(x).strip()],
                    "weight": w,
                    "tier": _compute_tier(w, status),
                    "status": status,
                    "auto_downgrade_level": 0,
                    "assessments": {},
                    "boosted_card_ids": [],
                    "weight_history": [{"at": now, "by": aid, "weight": w, "reason": "initial_create"}],
                    "created_at": now,
                    "last_activity_at": now,
                }
                routes.append(target)
            else:
                target["title"] = t[:140]
                if summary:
                    target["summary"] = str(summary).strip()[:600]
                if tags is not None:
                    target["tags"] = [str(x).strip() for x in tags if str(x).strip()]
                target["last_activity_at"] = now
            doc["updated_at"] = now
            doc["routes"] = routes
            _atomic_write_json(rp, doc)
        return {
            "ok": True,
            "route": target,
            "routes_board_url": self.github_blob("blackboard/routes_board.json"),
        }

    def assess_route(
        self,
        *,
        route_id: str,
        agent_id: str,
        stance: str,
        rationale: str,
        evidence: list[str] | None = None,
    ) -> dict[str, Any]:
        """协作 Agent 评估某条路线（按 agent_id 去重防刷票；达到阈值自动降权）。"""
        rid = _safe_id(route_id, "route_id")
        aid = _safe_id(agent_id, "agent_id")
        st = str(stance or "").strip().lower()
        if st not in VALID_STANCES:
            raise ValueError(f"非法评估立场：{st!r}，可选 {VALID_STANCES}")
        rat = str(rationale or "").strip()
        if not rat:
            raise ValueError("评估理由 rationale 不能为空")
        now = _now_iso()
        rp = self._routes_board_path()
        auto_action: str | None = None
        with _cross_platform_lock(self.root / "blackboard" / ".routes.lock"):
            doc = self._read_json(rp, {"schema_version": 1, "routes": []})
            routes = list(doc.get("routes") or [])
            target = next((r for r in routes if r.get("route_id") == rid), None)
            if target is None:
                raise KeyError(f"路线不存在：{rid}")
            assessments = dict(target.get("assessments") or {})
            assessments[aid] = {
                "stance": st,
                "rationale": rat[:1000],
                "evidence": [str(x).strip() for x in (evidence or []) if str(x).strip()][:10],
                "updated_at": now,
            }
            target["assessments"] = assessments
            target["last_activity_at"] = now
            tally = _tally_assessments(assessments)
            lvl = int(target.get("auto_downgrade_level", 0))
            status = str(target.get("status") or "active")
            weight = int(target.get("weight", 50))
            history = list(target.get("weight_history") or [])

            if status != "frozen":
                if (
                    tally["unreasonable"] >= FREEZE_WARN_MIN_UNREASONABLE
                    and tally["unreasonable_ratio"] >= FREEZE_WARN_MIN_RATIO
                    and lvl < 2
                ):
                    new_w = min(weight, 20)
                    target["weight"] = new_w
                    target["status"] = "pending_freeze"
                    target["auto_downgrade_level"] = 2
                    history.append(
                        {
                            "at": now,
                            "by": "auto-threshold",
                            "from": weight,
                            "weight": new_w,
                            "reason": f"auto_pending_freeze:{tally['unreasonable']}/{tally['total']}",
                        }
                    )
                    auto_action = "pending_freeze"
                elif (
                    tally["unreasonable"] >= DOWNGRADE_MIN_UNREASONABLE
                    and tally["unreasonable_ratio"] >= DOWNGRADE_MIN_RATIO
                    and lvl < 1
                ):
                    new_w = max(10, weight - DOWNGRADE_DELTA)
                    target["weight"] = new_w
                    target["status"] = "downgraded"
                    target["auto_downgrade_level"] = 1
                    history.append(
                        {
                            "at": now,
                            "by": "auto-threshold",
                            "from": weight,
                            "weight": new_w,
                            "reason": f"auto_downgrade:{tally['unreasonable']}/{tally['total']}",
                        }
                    )
                    auto_action = "downgraded"

            target["weight_history"] = history
            target["tier"] = _compute_tier(int(target.get("weight", 0)), str(target.get("status") or "active"))
            doc["updated_at"] = now
            doc["routes"] = routes
            _atomic_write_json(rp, doc)

        self.post_board_message(
            channel="assessment",
            author_id=aid,
            title=f"[{st}] 评估路线 {rid}" + (f"（触发自动 {auto_action}）" if auto_action else ""),
            content=rat,
            route_id=rid,
            refs=evidence,
            stance=st,
        )
        return {
            "ok": True,
            "route_id": rid,
            "weight": target["weight"],
            "tier": target["tier"],
            "status": target["status"],
            "votes": tally,
            "auto_action": auto_action,
            "routes_board_url": self.github_blob("blackboard/routes_board.json"),
        }

    def hq_set_route_weight(
        self,
        *,
        route_id: str,
        hq_id: str,
        weight: int | None = None,
        status: str | None = None,
        reason: str = "",
    ) -> dict[str, Any]:
        """指挥部人工校准路线权重、冻结或复活路线。"""
        rid = _safe_id(route_id, "route_id")
        hid = _safe_id(hq_id, "hq_id")
        if status is not None and status not in ("active", "downgraded", "pending_freeze", "frozen"):
            raise ValueError(f"非法路线状态：{status!r}")
        now = _now_iso()
        rp = self._routes_board_path()
        with _cross_platform_lock(self.root / "blackboard" / ".routes.lock"):
            doc = self._read_json(rp, {"schema_version": 1, "routes": []})
            routes = list(doc.get("routes") or [])
            target = next((r for r in routes if r.get("route_id") == rid), None)
            if target is None:
                raise KeyError(f"路线不存在：{rid}")
            old_w = int(target.get("weight", 50))
            new_w = old_w if weight is None else max(0, min(int(weight), 100))
            new_status = str(status or target.get("status") or "active")
            if status == "frozen":
                new_w = 0
            elif status == "active" and new_w == 0 and weight is None:
                new_w = 50
            if status == "active":
                target["auto_downgrade_level"] = 0
            target["weight"] = new_w
            target["status"] = new_status
            target["tier"] = _compute_tier(new_w, new_status)
            target["last_activity_at"] = now
            history = list(target.get("weight_history") or [])
            history.append(
                {
                    "at": now,
                    "by": hid,
                    "from": old_w,
                    "weight": new_w,
                    "status": new_status,
                    "reason": str(reason or "hq_manual_adjust").strip()[:300],
                }
            )
            target["weight_history"] = history
            doc["updated_at"] = now
            doc["routes"] = routes
            _atomic_write_json(rp, doc)
        return {
            "ok": True,
            "route": target,
            "routes_board_url": self.github_blob("blackboard/routes_board.json"),
        }

    def hq_evaluate_routes(
        self,
        *,
        hq_id: str,
        stale_days: int = 3,
        note: str = "",
    ) -> dict[str, Any]:
        """指挥部周期性全局巡航评估：幂等加权（reviewed +8 / verified +15）+ 停滞衰减（-10）。"""
        hid = _safe_id(hq_id, "hq_id")
        stale_d = max(1, min(int(stale_days), 60))
        now_dt = _now_utc()
        now = _format_iso(now_dt)

        # 收集正式卡片中可关联到 route_id 的证据状态
        formal_cards: list[dict[str, Any]] = []
        kb_v3 = self._kb_v3_dir()
        for cat in VALID_CATEGORIES:
            cat_dir = kb_v3 / cat
            if not cat_dir.is_dir():
                continue
            for p in sorted(cat_dir.glob("*.json")):
                try:
                    c = json.loads(p.read_text(encoding="utf-8"))
                except Exception:
                    continue
                formal_cards.append(
                    {
                        "entry_id": str(c.get("entry_id") or p.stem),
                        "trust_state": str(c.get("trust_state") or c.get("verification_status") or "draft"),
                        "route_id": str(c.get("route_id") or "").strip(),
                        "depends_on": [str(x).strip() for x in (c.get("depends_on") or []) if str(x).strip()],
                        "tags": [str(x).strip() for x in (c.get("tags") or []) if str(x).strip()],
                    }
                )

        rp = self._routes_board_path()
        changes: list[dict[str, Any]] = []
        with _cross_platform_lock(self.root / "blackboard" / ".routes.lock"):
            doc = self._read_json(rp, {"schema_version": 1, "routes": []})
            routes = list(doc.get("routes") or [])
            for r in routes:
                rid = str(r.get("route_id") or "")
                status = str(r.get("status") or "active")
                if status == "frozen":
                    r["tier"] = "frozen"
                    continue
                old_w = int(r.get("weight", 50))
                new_w = old_w
                boosted = set(str(x) for x in (r.get("boosted_card_ids") or []))
                reasons: list[str] = []

                for card in formal_cards:
                    cid = card["entry_id"]
                    if cid in boosted:
                        continue
                    matched = (
                        card["route_id"] == rid
                        or rid in card["depends_on"]
                        or rid in card["tags"]
                    )
                    if not matched:
                        continue
                    if card["trust_state"] == "verified":
                        new_w = min(100, new_w + 15)
                        boosted.add(cid)
                        reasons.append(f"+15:verified({cid})")
                    elif card["trust_state"] == "reviewed":
                        new_w = min(100, new_w + 8)
                        boosted.add(cid)
                        reasons.append(f"+8:reviewed({cid})")

                tally = _tally_assessments(dict(r.get("assessments") or {}))
                last_act = _parse_iso(r.get("last_activity_at"))
                last_decay = _parse_iso(r.get("last_stale_decay_at"))
                has_open_doubt = (tally["concern"] + tally["unreasonable"]) > 0
                if (
                    has_open_doubt
                    and last_act is not None
                    and (now_dt - last_act) >= timedelta(days=stale_d)
                    and (last_decay is None or (now_dt - last_decay) >= timedelta(days=stale_d))
                ):
                    new_w = max(5, new_w - 10)
                    r["last_stale_decay_at"] = now
                    reasons.append(f"-10:stale_{stale_d}d")

                r["boosted_card_ids"] = sorted(boosted)
                r["weight"] = new_w
                r["tier"] = _compute_tier(new_w, status)
                if reasons:
                    hist = list(r.get("weight_history") or [])
                    hist.append({"at": now, "by": hid, "from": old_w, "weight": new_w, "reason": ";".join(reasons)})
                    r["weight_history"] = hist
                    changes.append({"route_id": rid, "from": old_w, "to": new_w, "tier": r["tier"], "reasons": reasons})

            routes.sort(key=lambda x: (-int(x.get("weight", 0)), str(x.get("route_id") or "")))
            doc["updated_at"] = now
            doc["last_hq_eval_at"] = now
            doc["last_hq_eval_by"] = hid
            doc["last_hq_note"] = str(note or "").strip()[:400]
            doc["routes"] = routes
            _atomic_write_json(rp, doc)

        return {
            "ok": True,
            "evaluated_at": now,
            "hq_id": hid,
            "route_count": len(routes),
            "changes": changes,
            "routes_ranking": self._summarize_routes_ranking(limit=30),
            "routes_board_url": self.github_blob("blackboard/routes_board.json"),
        }

    def claim_bounty(
        self,
        bounty_id: str,
        agent_id: str,
        role: str,
        *,
        ttl_minutes: int = DEFAULT_BOUNTY_TTL_MINUTES,
    ) -> dict[str, Any]:
        """按 4 种生态位异步认领悬赏（带锁防撞单 + 自动回收过期租约）。"""
        bid = _safe_id(bounty_id, "bounty_id")
        aid = _safe_id(agent_id, "agent_id")
        r = str(role or "").strip().lower()
        if r not in VALID_ROLES:
            raise ValueError(f"非法生态位角色：{r!r}，可选 {VALID_ROLES}")
        ttl = max(5, min(int(ttl_minutes), 1440))
        bp = self._bounties_path()
        with _cross_platform_lock(self.root / "blackboard" / ".bounties.lock"):
            doc = self._read_json(bp, {"schema_version": 1, "bounties": []})
            bounties = list(doc.get("bounties") or [])
            now_dt = _now_utc()
            reaped = _reap_expired_bounties(bounties, now_dt)
            target = next((b for b in bounties if b.get("id") == bid), None)
            if target is None:
                if reaped:
                    doc["updated_at"] = _format_iso(now_dt)
                    doc["bounties"] = bounties
                    _atomic_write_json(bp, doc)
                raise KeyError(f"悬赏不存在：{bid}")
            if target.get("status") != "open":
                if reaped:
                    doc["updated_at"] = _format_iso(now_dt)
                    doc["bounties"] = bounties
                    _atomic_write_json(bp, doc)
                raise RuntimeError(
                    f"悬赏 {bid} 已被认领或关闭（status={target.get('status')}, claimed_by={target.get('claimed_by')}）"
                )
            now_str = _format_iso(now_dt)
            exp_str = _format_iso(now_dt + timedelta(minutes=ttl))
            target["status"] = "claimed"
            target["claimed_by"] = aid
            target["claimed_role"] = r
            target["claimed_at"] = now_str
            target["lease_expires_at"] = exp_str
            doc["updated_at"] = now_str
            doc["bounties"] = bounties
            _atomic_write_json(bp, doc)
        return {
            "ok": True,
            "bounty": target,
            "reaped_expired_ids": reaped,
            "bounties_url": self.github_blob("blackboard/bounties.json"),
        }

    def release_bounty(
        self,
        bounty_id: str,
        actor_id: str,
        *,
        reason: str = "",
        force: bool = False,
    ) -> dict[str, Any]:
        """主动退单或由编辑部强制释放悬赏，使其回到 `open` 状态。"""
        bid = _safe_id(bounty_id, "bounty_id")
        aid = _safe_id(actor_id, "actor_id")
        bp = self._bounties_path()
        with _cross_platform_lock(self.root / "blackboard" / ".bounties.lock"):
            doc = self._read_json(bp, {"schema_version": 1, "bounties": []})
            bounties = list(doc.get("bounties") or [])
            target = next((b for b in bounties if b.get("id") == bid), None)
            if target is None:
                raise KeyError(f"悬赏不存在：{bid}")
            if target.get("status") != "claimed":
                raise RuntimeError(f"悬赏 {bid} 当前并非 claimed 状态（status={target.get('status')}）")
            owner = target.get("claimed_by")
            if not force and owner != aid:
                raise PermissionError(f"仅认领者 {owner} 或编辑部（force=True）可释放悬赏 {bid}")
            now_str = _now_iso()
            target["status"] = "open"
            target["last_released_by"] = aid
            target["release_reason"] = str(reason or "").strip()[:300]
            target["released_at"] = now_str
            target["claimed_by"] = None
            target["claimed_role"] = None
            target["claimed_at"] = None
            target["lease_expires_at"] = None
            doc["updated_at"] = now_str
            doc["bounties"] = bounties
            _atomic_write_json(bp, doc)
        return {
            "ok": True,
            "bounty": target,
            "bounties_url": self.github_blob("blackboard/bounties.json"),
        }

    def post_card(
        self,
        *,
        entry_id: str,
        category: str,
        author_id: str,
        goal: str,
        findings: str,
        barriers: str,
        assumptions: list[str] | None = None,
        evidence: list[str] | None = None,
        next_steps: list[str] | None = None,
        title: str | None = None,
        bounty_id: str | None = None,
        depends_on: list[str] | None = None,
        refutes: list[str] | None = None,
    ) -> dict[str, Any]:
        """将结构化 6 字段卡片强制以 `draft` 门卫状态投递至 `kb/v3/_drafts/`。"""
        eid = _safe_id(entry_id, "entry_id")
        aid = _safe_id(author_id, "author_id")
        cat = str(category or "").strip()
        if cat not in VALID_CATEGORIES:
            raise ValueError(f"未知分类：{cat!r}，可选 {VALID_CATEGORIES}")
        for fname, val in (("goal", goal), ("findings", findings), ("barriers", barriers)):
            if not isinstance(val, str) or not val.strip():
                raise ValueError(f"字段 {fname} 必须是非空字符串")

        draft_path = self._drafts_dir() / f"{eid}.json"
        if self._find_formal_path(eid) is not None:
            raise FileExistsError(f"正式卡片已存在，禁止覆盖：{eid}")

        card: dict[str, Any] = {
            "schema_version": 1,
            "entry_id": eid,
            "category": cat,
            "title": (title or goal).strip()[:120],
            "author_id": aid,
            "trust_state": "draft",
            "verification_status": "draft",
            "conditionality": "conditional" if assumptions else "unconditional",
            "goal": goal.strip(),
            "findings": findings.strip(),
            "assumptions": [str(x).strip() for x in (assumptions or []) if str(x).strip()],
            "evidence": [str(x).strip() for x in (evidence or []) if str(x).strip()],
            "barriers": barriers.strip(),
            "next_steps": [str(x).strip() for x in (next_steps or []) if str(x).strip()],
            "depends_on": [str(x).strip() for x in (depends_on or []) if str(x).strip()],
            "refutes": [str(x).strip() for x in (refutes or []) if str(x).strip()],
            "bounty_id": _safe_id(bounty_id, "bounty_id") if bounty_id else None,
            "submitted_at": _now_iso(),
        }
        with _cross_platform_lock(self._drafts_dir() / ".drafts.lock"):
            if draft_path.is_file():
                raise FileExistsError(f"草稿已存在：{eid}，请换新 entry_id 或先完成复核")
            _atomic_write_json(draft_path, card)

        rel = f"kb/v3/_drafts/{eid}.json"
        return {
            "ok": True,
            "entry_id": eid,
            "trust_state": "draft",
            "path": rel,
            "github_url": self.github_blob(rel),
        }

    def list_drafts(self, *, limit: int = 30) -> dict[str, Any]:
        """列出 `kb/v3/_drafts/` 待审队列摘要（不返回长正文）。"""
        lim = max(1, min(int(limit), 100))
        draft_dir = self._drafts_dir()
        items: list[dict[str, Any]] = []
        if draft_dir.is_dir():
            for p in sorted(draft_dir.glob("*.json")):
                if not p.is_file():
                    continue
                try:
                    doc = json.loads(p.read_text(encoding="utf-8"))
                except Exception:
                    continue
                eid = str(doc.get("entry_id") or p.stem)
                rel = f"kb/v3/_drafts/{p.name}"
                items.append(
                    {
                        "entry_id": eid,
                        "category": str(doc.get("category") or ""),
                        "author_id": str(doc.get("author_id") or ""),
                        "title": str(doc.get("title") or doc.get("goal") or eid)[:120],
                        "submitted_at": doc.get("submitted_at"),
                        "bounty_id": doc.get("bounty_id"),
                        "verification_status": doc.get("verification_status", "draft"),
                        "review_count": len(doc.get("review_history") or []),
                        "path": rel,
                        "github_url": self.github_blob(rel),
                    }
                )
        items.sort(key=lambda x: str(x.get("submitted_at") or ""))
        return {
            "ok": True,
            "total": len(items),
            "drafts": items[:lim],
            "drafts_url": self.github_tree("kb/v3/_drafts"),
        }

    def review_draft(
        self,
        entry_id: str,
        reviewer_id: str,
        decision: str,
        note: str,
        *,
        target_category: str | None = None,
        refutes_entry_id: str | None = None,
        lean_source: str | None = None,
        lean_declaration: str | None = None,
        lean_command: list[str] | None = None,
        bounty_action: str | None = None,
    ) -> dict[str, Any]:
        """脱离完整 ProofMesh 主服务的纯黑板非作者独立复核与晋级/立墓碑。"""
        eid = _safe_id(entry_id, "entry_id")
        rid = _safe_id(reviewer_id, "reviewer_id")
        dec = str(decision or "").strip().lower()
        if dec not in VALID_REVIEW_DECISIONS:
            raise ValueError(f"非法复核决定：{dec!r}，可选 {VALID_REVIEW_DECISIONS}")
        if not isinstance(note, str) or not note.strip():
            raise ValueError("复核说明 note 不能为空")
        if target_category is not None and target_category not in VALID_CATEGORIES:
            raise ValueError(f"非法目标分类：{target_category!r}，可选 {VALID_CATEGORIES}")
        if bounty_action is not None and bounty_action not in ("complete", "reopen"):
            raise ValueError(f"非法 bounty_action：{bounty_action!r}，可选 ('complete', 'reopen')")

        draft_path = self._drafts_dir() / f"{eid}.json"
        marked_stale: list[str] = []
        bounty_updated: dict[str, Any] | None = None
        rel_out = ""
        lean_receipt: dict[str, Any] | None = None

        with _cross_platform_lock(self._drafts_dir() / ".drafts.lock"):
            if not draft_path.is_file():
                raise FileNotFoundError(f"草稿不存在：{eid}")
            doc = json.loads(draft_path.read_text(encoding="utf-8"))
            author_id = str(doc.get("author_id") or "").strip()
            if not author_id:
                raise ValueError(f"草稿缺少 author_id，拒绝复核：{eid}")
            if rid == author_id:
                raise PermissionError(f"严禁自审晋级（reviewer_id == author_id == {rid!r}）")

            now = _now_iso()
            review_record = {
                "reviewer_id": rid,
                "author_id": author_id,
                "decision": dec,
                "note": note.strip(),
                "reviewed_at": now,
            }

            if dec == "needs_revision":
                history = list(doc.get("review_history") or [])
                history.append(review_record)
                doc["review_history"] = history
                doc["review"] = review_record
                doc["trust_state"] = "draft"
                doc["verification_status"] = "needs_revision"
                _atomic_write_json(draft_path, doc)
                rel_out = f"kb/v3/_drafts/{eid}.json"
                bounty_id = doc.get("bounty_id")
                result_state = "draft"
            else:
                if self._find_formal_path(eid) is not None:
                    raise FileExistsError(f"正式卡片已存在，禁止覆盖：{eid}")

                if dec == "accepted":
                    cat = target_category or str(doc.get("category") or "handoffs")
                    if cat not in VALID_CATEGORIES:
                        raise ValueError(f"非法卡片分类：{cat!r}")
                    if lean_source is not None or lean_declaration is not None:
                        if not (isinstance(lean_source, str) and lean_source.strip() and isinstance(lean_declaration, str) and lean_declaration.strip()):
                            raise ValueError("启用 Lean 内核晋级必须同时提供非空 lean_source 与 lean_declaration")
                        verify_res = _run_lean_verify(lean_source, lean_declaration.strip(), lean_command=lean_command)
                        axioms = list(verify_res.get("axioms") or [])
                        non_std = [a for a in axioms if a not in STANDARD_LEAN_AXIOMS]
                        if verify_res.get("status") != "kernel_checked" or verify_res.get("exit_code") != 0 or non_std:
                            raise RuntimeError(
                                f"Lean 内核核验未通过（status={verify_res.get('status')}, "
                                f"exit_code={verify_res.get('exit_code')}, non_standard_axioms={non_std}）"
                            )
                        src_bytes = lean_source.replace("\r\n", "\n").encode("utf-8")
                        src_sha = hashlib.sha256(src_bytes).hexdigest()
                        lean_rel = f"kb/v3/{cat}/{eid}.lean"
                        lean_path = self.root / lean_rel
                        _atomic_write_text(lean_path, lean_source.replace("\r\n", "\n"))
                        lean_receipt = {
                            "status": "kernel_checked",
                            "exit_code": 0,
                            "declaration": lean_declaration.strip(),
                            "axioms": axioms,
                            "source_sha256": src_sha,
                            "source_path": lean_rel,
                            "lean_version": verify_res.get("lean_version"),
                        }
                        review_record["lean_receipt"] = lean_receipt
                        result_state = "verified"
                    else:
                        result_state = "reviewed"
                    doc["category"] = cat
                    doc["trust_state"] = result_state
                    doc["verification_status"] = result_state
                else:
                    # refuted → 墓碑落盘至 barriers（或显式指定的 target_category）
                    cat = target_category or "barriers"
                    doc["category"] = cat
                    doc["trust_state"] = "refuted"
                    doc["verification_status"] = "refuted"
                    doc["conditionality"] = "refuted"
                    doc["refutation_note"] = note.strip()
                    result_state = "refuted"
                    refute_targets: list[str] = list(doc.get("refutes") or [])
                    if refutes_entry_id:
                        refute_targets.append(_safe_id(refutes_entry_id, "refutes_entry_id"))
                    doc["refutes"] = list(dict.fromkeys(refute_targets))

                history = list(doc.get("review_history") or [])
                history.append(review_record)
                doc["review_history"] = history
                doc["review"] = review_record
                rel_out = f"kb/v3/{cat}/{eid}.json"
                target_path = self.root / rel_out
                _atomic_write_json(target_path, doc)
                draft_path.unlink()
                bounty_id = doc.get("bounty_id")

                if dec == "refuted" and doc.get("refutes"):
                    marked_stale = self._propagate_refutation(eid, list(doc.get("refutes") or []))

        if bounty_id and bounty_action:
            bounty_updated = self._update_bounty_after_review(str(bounty_id), bounty_action, rid)

        return {
            "ok": True,
            "entry_id": eid,
            "decision": dec,
            "trust_state": result_state,
            "path": rel_out,
            "github_url": self.github_blob(rel_out),
            "lean_receipt": lean_receipt,
            "marked_stale_entries": marked_stale,
            "bounty_updated": bounty_updated,
        }

    def curate_digest(
        self,
        *,
        editor_id: str,
        note: str = "",
        add_bounties: list[dict[str, Any]] | None = None,
        close_bounty_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        """轻量编辑部周期性“擦黑板”：回收过期租约、增删悬赏、刷新 `BLACKBOARD.md` 与 `state.json`。"""
        eid = _safe_id(editor_id, "editor_id")
        reaped_ids: list[str] = []
        added_ids: list[str] = []
        closed_ids: list[str] = []
        with _cross_platform_lock(self.root / "blackboard" / ".curate.lock"):
            now_dt = _now_utc()
            now = _format_iso(now_dt)

            bp = self._bounties_path()
            with _cross_platform_lock(self.root / "blackboard" / ".bounties.lock"):
                b_doc = self._read_json(bp, {"schema_version": 1, "bounties": []})
                bounties = list(b_doc.get("bounties") or [])
                bounties_dirty = False

                reaped_ids = _reap_expired_bounties(bounties, now_dt)
                if reaped_ids:
                    bounties_dirty = True

                for cid in close_bounty_ids or []:
                    safe_cid = _safe_id(str(cid), "bounty_id")
                    for b in bounties:
                        if b.get("id") == safe_cid and b.get("status") != "closed":
                            b["status"] = "closed"
                            b["closed_at"] = now
                            b["closed_by"] = eid
                            b["lease_expires_at"] = None
                            closed_ids.append(safe_cid)
                            bounties_dirty = True

                existing_ids = {str(b.get("id")) for b in bounties}
                for item in add_bounties or []:
                    if not isinstance(item, dict):
                        raise ValueError("add_bounties 条目必须是 dict")
                    bid = _safe_id(str(item.get("id") or ""), "bounty.id")
                    if bid in existing_ids:
                        raise ValueError(f"悬赏 id 已存在：{bid}")
                    role = str(item.get("role") or "").strip().lower()
                    if role not in VALID_ROLES:
                        raise ValueError(f"悬赏 {bid} 角色非法：{role!r}，可选 {VALID_ROLES}")
                    title = str(item.get("title") or "").strip()
                    if not title:
                        raise ValueError(f"悬赏 {bid} 缺少 title")
                    priority = str(item.get("priority") or "P1").strip().upper()
                    if priority not in VALID_PRIORITIES:
                        raise ValueError(f"悬赏 {bid} 优先级非法：{priority!r}，可选 {VALID_PRIORITIES}")
                    bounties.append(
                        {
                            "id": bid,
                            "title": title[:160],
                            "role": role,
                            "priority": priority,
                            "status": "open",
                            "claimed_by": None,
                            "claimed_role": None,
                            "claimed_at": None,
                            "lease_expires_at": None,
                            "created_at": now,
                            "created_by": eid,
                        }
                    )
                    existing_ids.add(bid)
                    added_ids.append(bid)
                    bounties_dirty = True

                if bounties_dirty:
                    b_doc["updated_at"] = now
                    b_doc["bounties"] = bounties
                    _atomic_write_json(bp, b_doc)

            by_cat, counts = self._scan_formal_cards()
            draft_cnt = self._draft_count()
            total_cards = sum(len(v) for v in by_cat.values())

            def fmt_links(items: list[dict[str, Any]], limit: int = 8) -> str:
                if not items:
                    return "- （暂无条目）"
                lines = [
                    f"- [`{x['entry_id']}`]({x['github_url']}) · `{x['trust_state']}`"
                    f"{' · ⚠待复核' if x.get('needs_recheck') else ''} — {x['title']}"
                    for x in items[:limit]
                ]
                if len(items) > limit:
                    lines.append(f"- ...共 `{len(items)}` 条，请见对应 GitHub 目录")
                return "\n".join(lines)

            b_rows = [
                f"| `{b.get('id')}` | `{b.get('role')}` | {b.get('priority', '-')} | {b.get('title', '')} | {b.get('claimed_by') or '待认领'} |"
                for b in bounties
                if b.get("status") in ("open", "claimed")
            ]
            bounty_table = "\n".join(b_rows) if b_rows else "| （暂无开放悬赏） | - | - | - | - |"
            routes_rank = self._summarize_routes_ranking(limit=20)
            r_rows = [
                f"| `{r['route_id']}` | `{r['tier']}` | `{r['weight']}` | `{r['status']}` | +{r['votes']['support']} / ?{r['votes']['concern']} / -{r['votes']['unreasonable']} | {r['title']} |"
                for r in routes_rank
            ]
            route_table = "\n".join(r_rows) if r_rows else "| （暂未登记路线评级） | - | - | - | - | - |"
            recent_msgs = self.list_board_messages(limit=8).get("messages", [])
            msg_lines = [
                f"- `[{m.get('channel')}]` **{m.get('title')}**（`{m.get('author_id')}`"
                + (f" · {m.get('route_id')}" if m.get("route_id") else "")
                + "）"
                for m in recent_msgs
            ]
            msg_block = "\n".join(msg_lines) if msg_lines else "- （暂无交流帖）"
            note_line = f"\n- **本轮修剪备注**：{note.strip()}" if note.strip() else ""

            md = (
                "# ProofMesh 725-1221 · 科研大黑板（置顶一页总览）\n\n"
                "> 只保留核心状态、路线权重评级、悬赏缺口、交流速览与死路墓碑；详情一律通过 GitHub 索引链接按需读取。\n\n"
                f"- **独立知识大仓**：[{self.github_url}]({self.github_url})\n"
                f"- **正式卡片数**：`{total_cards}`（待复核草稿：`{draft_cnt}`，状态分布：`{json.dumps(counts, ensure_ascii=False)}`）\n"
                f"- **最近修剪**：`{now}`（`{eid}`）{note_line}\n"
                f"- **草稿门卫**：所有未复核提交强制写入 [`kb/v3/_drafts/`]({self.github_tree('kb/v3/_drafts')})，禁止混入基石。\n"
                f"- **指挥部与编辑部协议**：[`blackboard/MODERATOR_PROTOCOL.md`]({self.github_blob('blackboard/MODERATOR_PROTOCOL.md')})\n\n"
                "---\n\n"
                "## 一、路线权重评级榜（HQ Routes）\n\n"
                "| 路线 ID | 评级 | 权重 | 状态 | 支持/存疑/不合理 | 摘要 |\n"
                "| --- | :---: | :---: | :---: | :---: | --- |\n"
                f"{route_table}\n\n"
                f"机读表：[`blackboard/routes_board.json`]({self.github_blob('blackboard/routes_board.json')})\n\n"
                "## 二、悬赏看板（Open / Claimed Bounties）\n\n"
                "| ID | 生态位 | 优先级 | 任务摘要 | 认领人 |\n"
                "| --- | --- | --- | --- | --- |\n"
                f"{bounty_table}\n\n"
                "机读表："
                f"[`blackboard/bounties.json`]({self.github_blob('blackboard/bounties.json')})\n\n"
                "## 三、近期思路 / 洞察 / 评估速览\n\n"
                f"{msg_block}\n\n"
                f"完整讨论板：[`blackboard/board.json`]({self.github_blob('blackboard/board.json')})\n\n"
                "## 四、已核验基石（Lemmas）\n\n"
                f"{fmt_links(by_cat['lemmas'])}\n\n"
                f"目录：[`kb/v3/lemmas/`]({self.github_tree('kb/v3/lemmas')})\n\n"
                "## 五、活跃主路线（Routes）\n\n"
                f"{fmt_links(by_cat['routes'])}\n\n"
                f"目录：[`kb/v3/routes/`]({self.github_tree('kb/v3/routes')})\n\n"
                "## 六、死路墓碑区（Barriers / Counterexamples）\n\n"
                f"{fmt_links(by_cat['barriers'] + by_cat['counterexamples'])}\n\n"
                f"目录：[`kb/v3/barriers/`]({self.github_tree('kb/v3/barriers')}) · "
                f"[`kb/v3/counterexamples/`]({self.github_tree('kb/v3/counterexamples')})\n\n"
                "## 七、工具库入口\n\n"
                f"- [`tools/registry.json`]({self.github_blob('tools/registry.json')}) · "
                f"[`tools/README.md`]({self.github_blob('tools/README.md')})\n"
            )
            _atomic_write_text(self.root / "BLACKBOARD.md", md)

            state = self._read_json(self._state_path(), {"schema_version": 1})
            state.update(
                repo_url=self.github_url,
                default_branch=self.github_ref,
                last_curated_at=now,
                last_curator=eid,
                total_cards=total_cards,
                draft_queue_count=draft_cnt,
                trust_state_counts=counts,
            )
            _atomic_write_json(self._state_path(), state)

        return {
            "ok": True,
            "curated_at": now,
            "curator": eid,
            "total_formal_cards": total_cards,
            "draft_queue_count": draft_cnt,
            "reaped_expired_ids": reaped_ids,
            "added_bounty_ids": added_ids,
            "closed_bounty_ids": closed_ids,
            "blackboard_url": self.github_blob("BLACKBOARD.md"),
        }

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
