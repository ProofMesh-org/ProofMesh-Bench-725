#!/usr/bin/env python3
"""1227 科研大黑板 + 工具库注册表契约（纯标准库，零第三方依赖）。

定位：
- 与独立科研知识大仓（如 `ProofMesh-org/ProofMesh-KB-725-1227`）解耦挂载；
- 大黑板置顶视图 **只返回核心摘要、状态分布、开放悬赏、死路墓碑与精确 GitHub 索引链接**，
  避免 10–50 个 Agent 并发协作时的上下文爆炸；
- 所有新投递卡片强制写入 `kb/v3/_drafts/`（`draft` 门卫状态），未经非作者复核或内核核验
  绝不混入正式基石；
- 支持 4 种自然生态位异步认领悬赏：`explorer` / `refuter` / `formalizer` / `synthesizer`；
- 支持轻量编辑部周期性“擦黑板”（重生成置顶 `BLACKBOARD.md`）。
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

DEFAULT_KB_GITHUB_URL = "https://github.com/ProofMesh-org/ProofMesh-KB-725-1227"
DEFAULT_KB_REF = "main"
VALID_ROLES = ("explorer", "refuter", "formalizer", "synthesizer")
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


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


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
                        "path": rel,
                        "github_url": self.github_blob(rel),
                    }
                )
        return by_cat, counts

    def _draft_count(self) -> int:
        draft_dir = self._kb_v3_dir() / "_drafts"
        if not draft_dir.is_dir():
            return 0
        return sum(1 for p in draft_dir.glob("*.json") if p.is_file())

    def overview(self, *, max_items: int = 8) -> dict[str, Any]:
        """仅返回置顶核心摘要与 GitHub 索引链接（防上下文爆炸）。"""
        limit = max(1, min(int(max_items), 30))
        by_cat, counts = self._scan_formal_cards()
        b_doc = self._read_json(self._bounties_path(), {"schema_version": 1, "bounties": []})
        bounties = list(b_doc.get("bounties") or [])
        open_bounties = [b for b in bounties if b.get("status") == "open"]
        claimed_bounties = [b for b in bounties if b.get("status") == "claimed"]
        state = self._read_json(self._state_path(), {})
        total_cards = sum(len(v) for v in by_cat.values())

        return {
            "ok": True,
            "kb_repo_url": self.github_url,
            "kb_ref": self.github_ref,
            "blackboard_url": self.github_blob("BLACKBOARD.md"),
            "bounties_url": self.github_blob("blackboard/bounties.json"),
            "tools_url": self.github_blob("tools/registry.json"),
            "last_curated_at": state.get("last_curated_at"),
            "last_curator": state.get("last_curator"),
            "total_formal_cards": total_cards,
            "draft_queue_count": self._draft_count(),
            "trust_state_counts": counts,
            "category_counts": {k: len(v) for k, v in by_cat.items() if v},
            "open_bounties": open_bounties[:limit],
            "claimed_bounties_count": len(claimed_bounties),
            "pillars_lemmas": by_cat["lemmas"][:limit],
            "active_routes": by_cat["routes"][:limit],
            "deadend_tombstones": (by_cat["barriers"] + by_cat["counterexamples"])[:limit],
        }

    def claim_bounty(self, bounty_id: str, agent_id: str, role: str) -> dict[str, Any]:
        """按 4 种生态位异步认领悬赏（带锁防并发撞单）。"""
        bid = _safe_id(bounty_id, "bounty_id")
        aid = _safe_id(agent_id, "agent_id")
        r = str(role or "").strip().lower()
        if r not in VALID_ROLES:
            raise ValueError(f"非法生态位角色：{r!r}，可选 {VALID_ROLES}")
        bp = self._bounties_path()
        with _cross_platform_lock(self.root / "blackboard" / ".bounties.lock"):
            doc = self._read_json(bp, {"schema_version": 1, "bounties": []})
            bounties = list(doc.get("bounties") or [])
            target = next((b for b in bounties if b.get("id") == bid), None)
            if target is None:
                raise KeyError(f"悬赏不存在：{bid}")
            if target.get("status") != "open":
                raise RuntimeError(
                    f"悬赏 {bid} 已被认领或关闭（status={target.get('status')}, claimed_by={target.get('claimed_by')}）"
                )
            now = _now_iso()
            target["status"] = "claimed"
            target["claimed_by"] = aid
            target["claimed_role"] = r
            target["claimed_at"] = now
            doc["updated_at"] = now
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

        draft_path = self._kb_v3_dir() / "_drafts" / f"{eid}.json"
        formal_exists = any(
            (self._kb_v3_dir() / c / f"{eid}.json").is_file() for c in VALID_CATEGORIES
        )
        if formal_exists:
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
            "bounty_id": _safe_id(bounty_id, "bounty_id") if bounty_id else None,
            "submitted_at": _now_iso(),
        }
        with _cross_platform_lock(self._kb_v3_dir() / "_drafts" / ".drafts.lock"):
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

    def curate_digest(self, *, editor_id: str, note: str = "") -> dict[str, Any]:
        """轻量编辑部周期性“擦黑板”：刷新置顶 `BLACKBOARD.md` 与 `blackboard/state.json`。"""
        eid = _safe_id(editor_id, "editor_id")
        with _cross_platform_lock(self.root / "blackboard" / ".curate.lock"):
            by_cat, counts = self._scan_formal_cards()
            draft_cnt = self._draft_count()
            b_doc = self._read_json(self._bounties_path(), {"schema_version": 1, "bounties": []})
            bounties = list(b_doc.get("bounties") or [])
            total_cards = sum(len(v) for v in by_cat.values())
            now = _now_iso()

            def fmt_links(items: list[dict[str, Any]], limit: int = 8) -> str:
                if not items:
                    return "- （暂无条目）"
                lines = [
                    f"- [`{x['entry_id']}`]({x['github_url']}) · `{x['trust_state']}` — {x['title']}"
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
                f"- **最近修剪**：`{now}`（`{eid}`）{note_line}\n\n"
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
            bb_path = self.root / "BLACKBOARD.md"
            _atomic_write_text(bb_path, md)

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
