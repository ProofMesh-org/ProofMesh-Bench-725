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
import stat
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

DEFAULT_KB_GITHUB_URL = "https://github.com/ProofMesh-org/ProofMesh-KB-725-1227"
DEFAULT_KB_REF = "main"
DEFAULT_BOUNTY_TTL_MINUTES = 120
SHORT_BOUNTY_TTL_MINUTES = 30
SHORT_TASKS = {"review", "refute", "refuter", "counterexample", "regression", "verify", "verification"}
STANDARD_LEAN_AXIOMS = frozenset({"propext", "Classical.choice", "Quot.sound"})
VALID_ROLES = ("explorer", "refuter", "formalizer", "synthesizer")
VALID_PRIORITIES = ("P0", "P1", "P2")
VALID_REVIEW_DECISIONS = ("accepted", "needs_revision", "refuted")
CHANNEL_FIELDS = {
    "finding": ("claim", "evidence", "confidence"),
    "critique": ("target_id", "objection", "evidence"),
    "handoff": ("current_state", "blocker", "next_step"),
}
CHANNEL_FIELD_LIMIT = 512
CHANNEL_LIST_LIMIT = 50
_CHANNEL_RECORD_BYTES = 8192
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


_REVIEW_PLACEHOLDERS = frozenset({
    "", "lgtm", "approved", "looksgood", "unknown", "manual", "na", "none", "null", "todo",
    "tbd", "未提供", "无", "placeholder", "fixme", "xxx", "待定", "待补充", "暂无",
})


def _review_placeholder(text: str) -> bool:
    return re.sub(r"[\W_]+", "", text.casefold()) in _REVIEW_PLACEHOLDERS


def starts_with_review_placeholder(text: str) -> bool:
    """Ignore punctuation between parts of a leading label such as 'L.G.T.M.'."""
    prefix = ""
    for part in re.finditer(r"[^\W_]+", text.casefold()):
        prefix += part.group()
        if prefix in _REVIEW_PLACEHOLDERS:
            return True
        if not any(label.startswith(prefix) for label in _REVIEW_PLACEHOLDERS):
            break
    return False


def validate_review_evidence(model_id: str, verification_method: str, evidence_summary: str) -> None:
    if not isinstance(evidence_summary, str) or _review_placeholder(evidence_summary):
        raise ValueError("evidence_summary 必须包含可复核证据，禁止裸 LGTM")
    if not isinstance(model_id, str) or _review_placeholder(model_id):
        raise ValueError("model_id 必须提供有效值")
    if not isinstance(verification_method, str) or _review_placeholder(verification_method):
        raise ValueError("verification_method 必须提供有效值")


def _channel_fields(channel: str, fields: dict[str, str]) -> dict[str, str]:
    required = CHANNEL_FIELDS[channel]
    if not isinstance(fields, dict) or set(fields) != set(required):
        raise ValueError(f"{channel} 仅接受以下必填字段：{', '.join(required)}")
    clean = {}
    for key in required:
        value = fields[key]
        if not isinstance(value, str) or len(value) > CHANNEL_FIELD_LIMIT or _review_placeholder(value):
            raise ValueError(f"{key} 必须提供实际内容，最多 {CHANNEL_FIELD_LIMIT} 字符")
        value = value.strip()
        clean[key] = _safe_id(value, key) if key == "target_id" else value
    return clean


def _model_family(model_id: str, explicit: str | None = None) -> str:
    name = model_id.strip().casefold().rsplit("/", 1)[-1]
    families = {
        "claude": "anthropic", "gpt": "openai", "codex": "openai", "gemini": "google",
        "deepseek": "deepseek", "qwen": "qwen", "kimi": "moonshot", "minimax": "minimax",
    }
    known = next((family for prefix, family in families.items() if name.startswith(prefix)), None)
    if re.match(r"o(?:\d|[-_.]|$)", name):
        known = "openai"
    if explicit is not None:
        if not isinstance(explicit, str) or _review_placeholder(explicit):
            raise ValueError("model_family 必须提供有效值")
        family = explicit.strip().casefold()
        family = families.get(family, family)
        if known and known != family:
            raise ValueError("model_family 与已知 model_id 不符")
        return family
    return known or re.split(r"[-_.:\s]+", name, maxsplit=1)[0]


KNOWN_FAMILIES = frozenset({"openai", "anthropic", "google", "deepseek", "qwen", "moonshot", "minimax"})


def provisioned_family(identity: dict[str, Any]) -> str | None:
    """Only server-provisioned information can supply a voting family."""
    model = str(identity.get("model_id") or "")
    explicit = identity.get("model_family")
    if explicit is not None and (not isinstance(explicit, str) or _review_placeholder(explicit)):
        return None
    family = _model_family(model, explicit)
    return family if family in KNOWN_FAMILIES else None


def _verified_family(review: dict[str, Any]) -> str | None:
    family = review.get("model_family")
    if review.get("model_family_verified") is True and isinstance(family, str) and family in KNOWN_FAMILIES:
        return family
    return None


def _is_core(doc: dict[str, Any]) -> bool:
    tags = doc.get("tags") or []
    if isinstance(tags, str):
        tags = [tags]
    return bool(doc.get("core_route")) or any(str(tag).strip().casefold() in {"core", "analytic"} for tag in tags)


def _review_gate(doc: dict[str, Any], record: dict[str, Any]) -> str | None:
    """在写入前判定是否留在草稿队列。异源分歧交由 HQ，后续投票不能覆盖。"""
    history = doc.get("review_history") or []
    core = _is_core(doc) or doc.get("verification_status") in ("needs_second_review", "disputed")
    family = _verified_family(record)
    if doc.get("verification_status") == "disputed" and doc.get("hq_reason") == "cross_family_dispute":
        raise RuntimeError("异源复核存在分歧，等待 HQ 处理")
    independent = False
    disputed = False
    for prior in history:
        if prior.get("reviewer_id") == record["reviewer_id"]:
            if core and _verified_family(prior):
                raise PermissionError("双审必须由不同复核者完成")
            continue
        if not prior.get("reviewer_id") or prior["reviewer_id"] == doc["author_id"]:
            continue
        if prior.get("decision") not in VALID_REVIEW_DECISIONS:
            continue
        # 旧的裸批注不计入独立复核。
        if any(not isinstance(prior.get(k), str) or _review_placeholder(prior[k])
               for k in ("model_id", "verification_method", "evidence_summary")):
            continue
        previous_family = _verified_family(prior)
        if not previous_family or not family:
            # Legacy/unbound votes can flag a routine disagreement, never establish a quorum or HQ dispute.
            if not core and prior.get("decision") != record["decision"]:
                disputed = True
            continue
        different = previous_family != family
        independent = independent or different
        if prior["decision"] != record["decision"]:
            disputed = True
            if different:
                doc["hq_reason"] = "cross_family_dispute"
    if disputed:
        return "disputed"
    if core and not independent:
        return "disputed" if doc.get("verification_status") == "disputed" else "needs_second_review"
    if record["decision"] == "needs_revision":
        return "needs_revision"
    return None


def _task_type(bounty: dict[str, Any]) -> str:
    task = bounty.get("task_type") or bounty.get("kind") or bounty.get("type") or bounty.get("role")
    return str(task or "").strip().casefold()


def _requires_double_review(bounty: dict[str, Any]) -> bool:
    return _task_type(bounty) == "analytic" or _is_core(bounty) or bool(bounty.get("requires_double_review"))


def _lease_minutes(bounty: dict[str, Any], override: int | None = None) -> int:
    if override is None:
        short = _task_type(bounty) in SHORT_TASKS
        tier = "SHORT" if short else "LONG"
        default = SHORT_BOUNTY_TTL_MINUTES if short else DEFAULT_BOUNTY_TTL_MINUTES
        override = int(os.environ.get(f"PM1227_BOUNTY_{tier}_TTL_MINUTES") or default)
    return max(5, min(int(override), 1440))


def _is_bounty_expired(bounty: dict[str, Any], now_dt: datetime) -> bool:
    if bounty.get("status") != "claimed":
        return False
    exp = _parse_iso(bounty.get("lease_expires_at"))
    return exp is not None and exp <= now_dt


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
                        "hq_reason": doc.get("hq_reason"),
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

    def _linked_bounty(self, bounty_id: str | None) -> dict[str, Any] | None:
        if not bounty_id:
            return None
        # The file is atomically replaced. Recheck the generation under lock before any transition.
        doc = self._read_json(self._bounties_path(), {})
        return next((b for b in doc.get("bounties", []) if b.get("id") == bounty_id), None)

    def _update_bounty_after_review(
        self, bounty_id: str, action: str, actor_id: str, generation: int | None,
        claim_status: str | None,
    ) -> dict[str, Any] | None:
        if action not in ("complete", "reopen"):
            raise ValueError(f"非法 bounty_action：{action!r}，可选 ('complete', 'reopen')")
        bp = self._bounties_path()
        with _cross_platform_lock(self.root / "blackboard" / ".bounties.lock"):
            doc = self._read_json(bp, {"schema_version": 1, "bounties": []})
            bounties = list(doc.get("bounties") or [])
            target = next((b for b in bounties if b.get("id") == bounty_id), None)
            if target is None or generation is None or target.get("claim_generation", 0) != generation:
                return None
            # Reaping/releasing returns a claim to open without incrementing its generation.
            # Older drafts with a positive generation cannot prove they were posted after release.
            if claim_status is None and generation > 0:
                claim_status = "claimed"
            if claim_status is not None and target.get("status") != claim_status:
                return None
            if target.get("status") not in ("claimed", "open") or _is_bounty_expired(target, _now_utc()):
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
        drafts = self._draft_summaries()
        # 从卡片派生队列，避免晋级时双写或重复告警。
        alerts = [
            {"entry_id": card["entry_id"], "reason": card["hq_reason"], "github_url": card["github_url"]}
            for cards in (drafts, *by_cat.values()) for card in cards if card.get("hq_reason")
        ]
        total_cards = sum(len(v) for v in by_cat.values())

        return {
            "ok": True,
            "kb_repo_url": self.github_url,
            "kb_ref": self.github_ref,
            "blackboard_url": self.github_blob("BLACKBOARD.md"),
            "bounties_url": self.github_blob("blackboard/bounties.json"),
            "moderator_protocol_url": self.github_blob("blackboard/MODERATOR_PROTOCOL.md"),
            "tools_url": self.github_blob("tools/registry.json"),
            "last_curated_at": state.get("last_curated_at"),
            "last_curator": state.get("last_curator"),
            "total_formal_cards": total_cards,
            "draft_queue_count": len(drafts),
            "hq_alerts": alerts[:limit],
            "hq_alert_count": len(alerts),
            "trust_state_counts": counts,
            "category_counts": {k: len(v) for k, v in by_cat.items() if v},
            "open_bounties": open_bounties[:limit],
            "claimed_bounties": claimed_bounties[:limit],
            "claimed_bounties_count": len(claimed_bounties),
            "expired_reclaimable_count": len(expired_list),
            "pillars_lemmas": by_cat["lemmas"][:limit],
            "active_routes": by_cat["routes"][:limit],
            "deadend_tombstones": (by_cat["barriers"] + by_cat["counterexamples"])[:limit],
        }

    def claim_bounty(
        self,
        bounty_id: str,
        agent_id: str,
        role: str,
        *,
        ttl_minutes: int | None = None,
        can_curate: bool = False,
    ) -> dict[str, Any]:
        """按 4 种生态位异步认领悬赏（带锁防撞单 + 自动回收过期租约）。"""
        bid = _safe_id(bounty_id, "bounty_id")
        aid = _safe_id(agent_id, "agent_id")
        r = str(role or "").strip().lower()
        if r not in VALID_ROLES:
            raise ValueError(f"非法生态位角色：{r!r}，可选 {VALID_ROLES}")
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
            tier = _lease_minutes(target)
            ttl = _lease_minutes(target, ttl_minutes) if ttl_minutes is not None else tier
            if not can_curate:
                ttl = min(ttl, tier)
            target["claim_generation"] = target.get("claim_generation", 0) + 1
            target["lease_ttl_minutes"] = ttl
            target["lease_max_until"] = _format_iso(now_dt + timedelta(minutes=max(3 * tier, ttl)))
            target.pop("last_heartbeat", None)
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

    def renew_bounty(
        self,
        bounty_id: str,
        agent_id: str,
        *,
        progress_note: str = "",
        artifact_ref: str = "",
    ) -> dict[str, Any]:
        """仅允许当前租户凭进展续租。窗口从本次心跳起算，不叠加剩余时间。"""
        bid = _safe_id(bounty_id, "bounty_id")
        aid = _safe_id(agent_id, "agent_id")
        if not isinstance(progress_note, str) or not isinstance(artifact_ref, str):
            raise ValueError("progress_note 与 artifact_ref 必须为字符串")
        if not (progress_note.strip() or artifact_ref.strip()):
            raise ValueError("续租必须提供 progress_note 或 artifact_ref")
        bp = self._bounties_path()
        with _cross_platform_lock(self.root / "blackboard" / ".bounties.lock"):
            doc = self._read_json(bp, {})
            target = next((b for b in doc.get("bounties", []) if b.get("id") == bid), None)
            if target is None:
                raise KeyError(f"悬赏不存在：{bid}")
            now = _now_utc()
            expiry = _parse_iso(target.get("lease_expires_at"))
            if target.get("status") != "claimed" or expiry is None or expiry <= now:
                raise RuntimeError(f"悬赏 {bid} 无有效租约")
            if target.get("claimed_by") != aid:
                raise PermissionError(f"仅当前认领者可续租悬赏 {bid}")
            horizon = _parse_iso(target.get("lease_max_until"))
            if horizon is None:  # Pre-upgrade claims did not persist the tier ceiling.
                start = _parse_iso(target.get("claimed_at"))
                if start is None:
                    raise RuntimeError("缺少租约起始时间")
                horizon = start + timedelta(minutes=3 * _lease_minutes(target))
            if now >= horizon:
                raise RuntimeError("已达到累计租期上限")
            ttl = _lease_minutes(target, target.get("lease_ttl_minutes"))
            target["lease_expires_at"] = _format_iso(min(horizon, max(expiry, now + timedelta(minutes=ttl))))
            target["last_heartbeat"] = {
                "at": _format_iso(now),
                "progress_note": progress_note.strip()[:500],
                "artifact_ref": artifact_ref.strip()[:500],
            }
            doc["updated_at"] = _format_iso(now)
            _atomic_write_json(bp, doc)
        return {"ok": True, "bounty": target, "bounties_url": self.github_blob("blackboard/bounties.json")}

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

    def list_channel_posts(self, *, channel: str | None = None, limit: int = 20) -> dict[str, Any]:
        """每个频道只读末尾的有限字节，再合并为最新消息列表。"""
        if type(limit) is not int or not 1 <= limit <= CHANNEL_LIST_LIMIT:
            raise ValueError(f"limit 必须是 1–{CHANNEL_LIST_LIMIT} 的整数")
        posts = []
        for name in CHANNEL_FIELDS if channel is None else (channel,):
            path = self._channel_path(name)
            if not path.is_file():
                continue
            with path.open("rb") as stream:
                size = stream.seek(0, os.SEEK_END)
                stream.seek(max(0, size - limit * _CHANNEL_RECORD_BYTES))
                lines = stream.read(limit * _CHANNEL_RECORD_BYTES).split(b"\n")
            # Ignore an incomplete final append and never return arbitrary imported metadata.
            for line in lines[:-1][-limit:]:
                try:
                    row = json.loads(line)
                    if row["channel"] != name or not isinstance(row["created_at"], str):
                        continue
                    posts.append({
                        "post_id": _safe_id(row["post_id"]), "channel": name,
                        "author_id": _safe_id(row["author_id"]),
                        "fields": _channel_fields(name, row["fields"]),
                        "created_at": row["created_at"],
                    })
                except (KeyError, TypeError, ValueError, RecursionError):
                    continue
        posts.sort(key=lambda row: row["created_at"], reverse=True)
        return {"ok": True, "posts": posts[:limit]}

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
        core_route: bool = False,
        tags: list[str] | None = None,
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

        if not isinstance(core_route, bool):
            raise ValueError("core_route 必须为布尔值")
        if tags is not None and (not isinstance(tags, list) or not all(isinstance(t, str) for t in tags)):
            raise ValueError("tags 必须为字符串数组")
        card: dict[str, Any] = {
            "core_route": core_route,
            "tags": [t.strip() for t in tags or [] if t.strip()],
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
            linked = self._linked_bounty(card["bounty_id"])
            if linked:
                card["core_route"] = core_route or _requires_double_review(linked)
                if linked.get("status") == "open" or (
                    linked.get("status") == "claimed" and linked.get("claimed_by") == aid
                    and not _is_bounty_expired(linked, _now_utc())
                ):
                    card["claim_generation"] = linked.get("claim_generation", 0)
                    card["claim_status"] = linked["status"]
            _atomic_write_json(draft_path, card)

        rel = f"kb/v3/_drafts/{eid}.json"
        return {
            "ok": True,
            "entry_id": eid,
            "trust_state": "draft",
            "path": rel,
            "github_url": self.github_blob(rel),
        }

    def _draft_summaries(self) -> list[dict[str, Any]]:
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
                        "core_route": _is_core(doc),
                        "needs_hq_review": bool(doc.get("needs_hq_review")),
                        "hq_reason": doc.get("hq_reason"),
                        "path": rel,
                        "github_url": self.github_blob(rel),
                    }
                )
        return items

    def list_drafts(self, *, limit: int = 30) -> dict[str, Any]:
        """列出待审队列摘要（不返回长正文）。"""
        lim = max(1, min(int(limit), 100))
        items = self._draft_summaries()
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
        model_id: str | None = None,
        verification_method: str | None = None,
        evidence_summary: str | None = None,
        reviewer_identity: dict[str, Any] | None = None,
        core_route: bool = False,
        counterexample_ref: str | None = None,
        lemma_gap: str | None = None,
    ) -> dict[str, Any]:
        """脱离完整 ProofMesh 主服务的纯黑板非作者独立复核与晋级/立墓碑。"""
        eid = _safe_id(entry_id, "entry_id")
        rid = _safe_id(reviewer_id, "reviewer_id")
        dec = str(decision or "").strip().lower()
        if dec not in VALID_REVIEW_DECISIONS:
            raise ValueError(f"非法复核决定：{dec!r}，可选 {VALID_REVIEW_DECISIONS}")
        if not isinstance(note, str) or not note.strip():
            raise ValueError("复核说明 note 不能为空")
        note = note.strip()
        validate_review_evidence(model_id, verification_method, evidence_summary)
        if not isinstance(core_route, bool):
            raise ValueError("core_route 必须为布尔值")
        identity = reviewer_identity or {}
        if identity and identity.get("agent_id") != rid:
            raise PermissionError("复核身份与 reviewer_id 不符")
        family = provisioned_family(identity)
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
                "note": note,
                "reviewed_at": now,
                "model_id": model_id.strip(),
                "model_family": family,
                "model_family_verified": family is not None,
                "verification_method": verification_method.strip(),
                "evidence_summary": evidence_summary.strip(),
            }

            for key, detail in (("counterexample_ref", counterexample_ref), ("lemma_gap", lemma_gap)):
                if detail is not None:
                    if not isinstance(detail, str) or _review_placeholder(detail):
                        raise ValueError(f"{key} 必须提供可复核的具体证据")
                    review_record[key] = detail.strip()
                    doc.setdefault("hq_reason", key)
            linked = self._linked_bounty(doc.get("bounty_id"))
            if core_route or (linked and _requires_double_review(linked)):
                doc["core_route"] = True
            pending = _review_gate(doc, review_record)
            doc["needs_hq_review"] = bool(doc.get("hq_reason"))
            doc["review_history"] = [*(doc.get("review_history") or []), review_record]
            doc["review"] = review_record
            bounty_id = doc.get("bounty_id")
            if pending:
                doc["trust_state"] = "draft"
                doc["verification_status"] = pending
                _atomic_write_json(draft_path, doc)
                rel_out = f"kb/v3/_drafts/{eid}.json"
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

                rel_out = f"kb/v3/{cat}/{eid}.json"
                target_path = self.root / rel_out
                _atomic_write_json(target_path, doc)
                draft_path.unlink()

                if dec == "refuted" and doc.get("refutes"):
                    marked_stale = self._propagate_refutation(eid, list(doc.get("refutes") or []))

        if bounty_id and bounty_action and pending not in ("needs_second_review", "disputed"):
            if bounty_action != "complete" or result_state in ("reviewed", "verified"):
                bounty_updated = self._update_bounty_after_review(
                    str(bounty_id), bounty_action, rid, doc.get("claim_generation"), doc.get("claim_status"),
                )

        return {
            "ok": True,
            "entry_id": eid,
            "decision": dec,
            "trust_state": result_state,
            "verification_status": doc["verification_status"],
            "needs_hq_review": doc["needs_hq_review"],
            "hq_reason": doc.get("hq_reason"),
            "model_family": family,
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
                            "task_type": _task_type(item),
                            "requires_double_review": _requires_double_review(item),
                            "claim_generation": 0,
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
            note_line = f"\n- **本轮修剪备注**：{note.strip()}" if note.strip() else ""

            md = (
                "# ProofMesh 725-1221 · 科研大黑板（置顶一页总览）\n\n"
                "> 只保留核心状态、活跃路线、悬赏缺口与死路墓碑；详情一律通过 GitHub 索引链接按需读取。\n\n"
                f"- **独立知识大仓**：[{self.github_url}]({self.github_url})\n"
                f"- **正式卡片数**：`{total_cards}`（待复核草稿：`{draft_cnt}`，状态分布：`{json.dumps(counts, ensure_ascii=False)}`）\n"
                f"- **最近修剪**：`{now}`（`{eid}`）{note_line}\n"
                f"- **草稿门卫**：所有未复核提交强制写入 [`kb/v3/_drafts/`]({self.github_tree('kb/v3/_drafts')})，禁止混入基石。\n"
                f"- **轻量主持人（编辑部）协议**：[`blackboard/MODERATOR_PROTOCOL.md`]({self.github_blob('blackboard/MODERATOR_PROTOCOL.md')})\n\n"
                "---\n\n"
                "## 一、悬赏看板（Open / Claimed Bounties）\n\n"
                "| ID | 生态位 | 优先级 | 任务摘要 | 认领人 |\n"
                "| --- | --- | --- | --- | --- |\n"
                f"{bounty_table}\n\n"
                "机读表："
                f"[`blackboard/bounties.json`]({self.github_blob('blackboard/bounties.json')})\n\n"
                "## 二、已核验基石（Lemmas）\n\n"
                f"{fmt_links(by_cat['lemmas'])}\n\n"
                f"目录：[`kb/v3/lemmas/`]({self.github_tree('kb/v3/lemmas')})\n\n"
                "## 三、活跃主路线（Routes）\n\n"
                f"{fmt_links(by_cat['routes'])}\n\n"
                f"目录：[`kb/v3/routes/`]({self.github_tree('kb/v3/routes')})\n\n"
                "## 四、死路墓碑区（Barriers / Counterexamples）\n\n"
                f"{fmt_links(by_cat['barriers'] + by_cat['counterexamples'])}\n\n"
                f"目录：[`kb/v3/barriers/`]({self.github_tree('kb/v3/barriers')}) · "
                f"[`kb/v3/counterexamples/`]({self.github_tree('kb/v3/counterexamples')})\n\n"
                "## 五、工具库入口\n\n"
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
