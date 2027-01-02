"""Blackboard card submission, review, promotion and refutation."""

from __future__ import annotations

import hashlib
import json
import os
from datetime import timedelta
from pathlib import Path
from typing import Any

from _blackboard_common import (
    STANDARD_LEAN_AXIOMS, VALID_CATEGORIES, VALID_REVIEW_DECISIONS, _REVIEW_PLACEHOLDERS,
    _atomic_write_json, _cross_platform_lock, _format_iso, _is_bounty_expired,
    _is_core, _parse_iso, _requires_double_review, _review_gate, _review_placeholder,
    _safe_id, provisioned_family, validate_review_evidence,
)
from _hq_lemma_gap import alert_status
from _model_catalog import resolve_catalog_model

_CONDITIONALITY_VALUES = ("unconditional", "conditional", "finite_numeric", "counterexample", "refuted")
_NO_ASSUMPTION_MARKERS_LOCAL = frozenset({
    "",
    "none",
    "no assumptions",
    "no unproved assumptions",
    "unconditional",
    "无",
    "无条件",
    "无假设",
    "无额外假设",
    "无未证前提",
    "仅依赖 lean 标准公理",
})


def _substantive_assumptions_local(assumptions: list[str]) -> list[str]:
    return [a.strip() for a in assumptions if isinstance(a, str) and a.strip().lower() not in _NO_ASSUMPTION_MARKERS_LOCAL]

_EVIDENCE_PLACEHOLDERS = _REVIEW_PLACEHOLDERS | frozenset({
    "none", "n/a", "na", "nil", "null", "tbd", "todo", "lgtm", "ok",
    "无", "暂无", "待补", "略", "-",
})
_REVIEW_LOCK_KEYS = ("under_review_by", "review_claimed_at", "review_lease_expires_at", "review_claim_note")


def _strip_review_lock(doc: dict[str, Any]) -> dict[str, Any]:
    for k in _REVIEW_LOCK_KEYS:
        doc.pop(k, None)
    return doc


def _infer_declared_family(model_id: str | None) -> str | None:
    """仅从官方模型目录精确解析 family，严禁对未知/伪造字符串做前缀猜测。"""
    if not isinstance(model_id, str) or not model_id.strip():
        return None
    try:
        fam = str(resolve_catalog_model(model_id).get("family") or "").strip().lower()
        if fam and fam != "other":
            return fam
    except Exception:
        pass
    return None


_GITHUB_SYNC_NOTE = "网关当前未开启实时 auto_push，github_url 需批次推送后生效；请直接用 pm1227_blackboard_get_card 读取全文"


def _github_auto_push_enabled() -> bool:
    return os.environ.get("PM1227_KB_AUTO_PUSH", "").strip().lower() in {"1", "true", "yes"}


def _github_push_hint(auto_push: bool) -> dict[str, Any]:
    hint: dict[str, Any] = {
        "read_via": "pm1227_blackboard_get_card",
        "github_pushed": auto_push,
    }
    if not auto_push:
        hint["github_url_note"] = _GITHUB_SYNC_NOTE
    return hint


class _DraftMixin:
    def _find_formal_path(self, entry_id: str) -> Path | None:
        kb_v3 = self._kb_v3_dir()
        for cat in VALID_CATEGORIES:
            cand = kb_v3 / cat / f"{entry_id}.json"
            if cand.is_file():
                return cand
        return None

    def _propagate_refutation(self, refuted_by_id: str, targets: list[str]) -> list[str]:
        """沿 `depends_on` / `derived_from` 多跳反向传播 `needs_recheck` 与 `invalidated_by`。"""
        from collections import deque

        seed_ids = [t.strip() for t in targets if isinstance(t, str) and t.strip()]
        if not seed_ids:
            return []
        kb_v3 = self._kb_v3_dir()
        now = self._now_iso()
        records: dict[str, tuple[Path, dict[str, Any]]] = {}
        reverse_edges: dict[str, list[str]] = {}
        for cat in VALID_CATEGORIES:
            cat_dir = kb_v3 / cat
            if not cat_dir.is_dir():
                continue
            for p in sorted(cat_dir.glob("*.json")):
                try:
                    doc = json.loads(p.read_text(encoding="utf-8"))
                except Exception:
                    continue
                eid = str(doc.get("id") or doc.get("entry_id") or p.stem)
                records[eid] = (p, doc)
                parents = {
                    str(x).strip()
                    for field in ("depends_on", "derived_from")
                    for x in (doc.get(field) or [])
                    if str(x).strip()
                }
                for parent in parents:
                    reverse_edges.setdefault(parent, []).append(eid)

        queue: deque[str] = deque(seed_ids)
        visited: set[str] = set()
        marked: list[str] = []
        while queue:
            cur = queue.popleft()
            if cur in visited or cur == refuted_by_id:
                continue
            visited.add(cur)
            if cur in records:
                p, doc = records[cur]
                inv = list(doc.get("invalidated_by") or [])
                if refuted_by_id not in inv:
                    inv.append(refuted_by_id)
                    inv.sort()
                doc["needs_recheck"] = True
                doc["invalidated_by"] = inv
                doc["stale_reason"] = f"refuted_by:{refuted_by_id}"
                doc["stale_marked_at"] = now
                _atomic_write_json(p, doc)
                marked.append(cur)
            for child in reverse_edges.get(cur, ()):
                if child not in visited:
                    queue.append(child)
        return marked

    def _validate_promotion_edges(self, entry_id: str, doc: dict[str, Any]) -> dict[str, list[str]]:
        """规范化并校验四类图谱边：去重、禁自指、目标必须已存在于正式 kb/v3/。"""
        normalized: dict[str, list[str]] = {}
        for rel in ("depends_on", "derived_from", "refutes", "supersedes"):
            raw = doc.get(rel) or []
            if not isinstance(raw, list):
                raise ValueError(f"{rel} 必须为字符串数组")
            seen: list[str] = []
            for item in raw:
                target = str(item).strip()
                if not target or target in seen:
                    continue
                if target == entry_id:
                    raise ValueError(f"禁止自指边：{rel} -> {target}")
                if self._find_formal_path(target) is None:
                    raise ValueError(f"晋级引用目标不存在于正式 kb/v3/：{rel} -> {target}")
                seen.append(target)
            normalized[rel] = seen
        return normalized

    def _build_canonical_promoted_doc(
        self,
        *,
        entry_id: str,
        category: str,
        doc: dict[str, Any],
        trust_state: str,
        conditionality: str,
        edges: dict[str, list[str]],
        assumptions: list[str],
        artifact_paths: list[str],
        artifact_hashes: dict[str, str],
        delivery_kind: str,
        evidence_level: str,
        review_record: dict[str, Any],
    ) -> dict[str, Any]:
        """用 ResearchHandoff.to_dict 生成规范化晋级文档，确保通过 audit_corpus.py。"""
        from handoff import DELIVERY_KINDS, ResearchHandoff, _has_substantive_assumptions

        clean_assumptions = [str(x).strip() for x in assumptions if str(x).strip()]
        if conditionality == "unconditional" and _has_substantive_assumptions(clean_assumptions):
            conditionality = "conditional"
        elif conditionality == "unconditional":
            clean_assumptions = []

        evidence = [str(x) for x in (doc.get("evidence") or []) if str(x).strip()]
        if not evidence:
            evidence = [f"blackboard_draft:{entry_id}"]
        next_steps = [str(x).strip() for x in (doc.get("next_steps") or []) if str(x).strip()]
        if not next_steps:
            next_steps = ["Follow up based on reviewed record."]

        chosen_dk = delivery_kind if delivery_kind in DELIVERY_KINDS else "research_handoff"
        default_dk_by_cat = {
            "barriers": "barrier_report",
            "tools": "reusable_tool",
        }
        if chosen_dk == "research_handoff" and category in default_dk_by_cat:
            chosen_dk = default_dk_by_cat[category]

        created_at = str(doc.get("created_at") or doc.get("submitted_at") or self._now_iso())
        author_id = str(doc.get("author_id") or review_record.get("author_id") or "")
        model_id = str(doc.get("model_id") or "")
        item = ResearchHandoff(
            goal=str(doc.get("goal") or "").strip(),
            findings=str(doc.get("findings") or "").strip(),
            assumptions=clean_assumptions,
            evidence=evidence,
            barriers=str(doc.get("barriers") or "").strip(),
            next_steps=next_steps,
            delivery_kind=chosen_dk,
            conditionality=conditionality,
            evidence_level=evidence_level,
            title=str(doc.get("title") or "").strip(),
            depends_on=edges["depends_on"],
            refutes=edges["refutes"],
            supersedes=edges["supersedes"],
            derived_from=edges["derived_from"],
            tags=[str(t).strip() for t in (doc.get("tags") or []) if str(t).strip()],
            artifact_paths=artifact_paths,
            artifact_hashes=artifact_hashes,
            trust_state=trust_state,
            verification_status=trust_state,
            author_id=author_id,
            model_id=model_id,
            created_at=created_at,
            wall_clock_ms=doc.get("wall_clock_ms"),
            tokens_used_by_task=doc.get("tokens_used_by_task"),
            parent_ids=[str(x).strip() for x in (doc.get("parent_ids") or []) if str(x).strip()],
        )
        canonical = item.to_dict(entry_id=entry_id, category=category)
        # 保留黑板元数据，并确保全部 canonical 字段与 ResearchHandoff.to_dict 完全一致。
        promoted = dict(doc)
        _strip_review_lock(promoted)
        promoted.update(canonical)
        promoted["entry_id"] = entry_id
        promoted["review"] = review_record
        return promoted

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
        expected_generation: int | None = None,
        depends_on: list[str] | None = None,
        derived_from: list[str] | None = None,
        supersedes: list[str] | None = None,
        refutes: list[str] | None = None,
        core_route: bool = False,
        tags: list[str] | None = None,
        target_statement: str | None = None,
        delivery_kind: str | None = None,
        evidence_level: str | None = None,
        conditionality: str | None = None,
        max_pending_drafts: int | None = None,
        require_evidence: bool = False,
        can_curate: bool = False,
        revises: str | None = None,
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

        cleaned_evidence = [str(x) for x in (evidence or []) if str(x).strip()]
        if require_evidence and not can_curate:
            substantive = []
            for item in cleaned_evidence:
                norm = item.strip(" \t\r\n.,;:!?。，；：！？-_`'\"")
                if len(norm) >= 3 and norm.lower() not in _EVIDENCE_PLACEHOLDERS and not _review_placeholder(norm):
                    substantive.append(norm)
            if not substantive:
                raise ValueError(
                    "提交正式草稿时 evidence 至少需包含 1 条可核验依据（精确算例/推导步骤/反例见证/文献定理号）；未成型灵感请先发讨论频道"
                )

        draft_path = self._drafts_dir() / f"{eid}.json"
        if self._find_formal_path(eid) is not None:
            raise FileExistsError(f"正式卡片已存在，禁止覆盖：{eid}")

        if not isinstance(core_route, bool):
            raise ValueError("core_route 必须为布尔值")
        if tags is not None and (not isinstance(tags, list) or not all(isinstance(t, str) for t in tags)):
            raise ValueError("tags 必须为字符串数组")
        cleaned_assumptions = [str(x).strip() for x in (assumptions or []) if str(x).strip()]
        substantive_assumptions = _substantive_assumptions_local(cleaned_assumptions)
        if conditionality is not None and str(conditionality).strip():
            req_cond = str(conditionality).strip().lower()
            if req_cond not in _CONDITIONALITY_VALUES:
                raise ValueError(f"非法 conditionality：{req_cond!r}，可选 {_CONDITIONALITY_VALUES}")
            if req_cond == "unconditional" and substantive_assumptions:
                raise ValueError(
                    "conditionality='unconditional' 不能携带实质 assumptions；请改用 conditional 或移除未证前提"
                )
            resolved_cond = req_cond
            if resolved_cond == "unconditional":
                cleaned_assumptions = []
        elif substantive_assumptions:
            resolved_cond = "conditional"
        else:
            resolved_cond = "unconditional"
            cleaned_assumptions = []
        raw_title = (title or goal).strip()
        title_truncated = len(raw_title) > 240
        stored_title = raw_title[:240]
        card: dict[str, Any] = {
            "core_route": core_route,
            "tags": [t.strip() for t in tags or [] if t.strip()],
            "schema_version": 1,
            "entry_id": eid,
            "category": cat,
            "title": stored_title,
            "author_id": aid,
            "trust_state": "draft",
            "verification_status": "draft",
            "conditionality": resolved_cond,
            "goal": goal.strip(),
            "findings": findings.strip(),
            "assumptions": cleaned_assumptions,
            "evidence": cleaned_evidence,
            "barriers": barriers.strip(),
            "next_steps": [str(x).strip() for x in (next_steps or []) if str(x).strip()],
            "depends_on": [str(x).strip() for x in (depends_on or []) if str(x).strip()],
            "derived_from": [str(x).strip() for x in (derived_from or []) if str(x).strip()],
            "supersedes": [str(x).strip() for x in (supersedes or []) if str(x).strip()],
            "refutes": [str(x).strip() for x in (refutes or []) if str(x).strip()],
            "delivery_kind": str(delivery_kind).strip() if isinstance(delivery_kind, str) and delivery_kind.strip() else "research_handoff",
            "evidence_level": str(evidence_level).strip() if isinstance(evidence_level, str) and evidence_level.strip() else "analytical",
            "bounty_id": _safe_id(bounty_id, "bounty_id") if bounty_id else None,
            "target_statement": target_statement.replace("\r\n", "\n").strip() if isinstance(target_statement, str) and target_statement.strip() else None,
            "submitted_at": self._now_iso(),
        }
        revises_id = _safe_id(revises, "revises") if isinstance(revises, str) and revises.strip() else None
        replaced_draft_id: str | None = None
        if revises_id == eid:
            raise ValueError("revises 不能指向新草稿自身 ID；请使用新 entry_id（如 -v2）")

        with _cross_platform_lock(self._drafts_dir() / ".drafts.lock"):
            if draft_path.is_file():
                raise FileExistsError(f"草稿已存在：{eid}，请换新 entry_id 或先完成复核")
            revises_path: Path | None = None
            rev_doc: dict[str, Any] | None = None
            if revises_id is not None:
                cand_rev = self._drafts_dir() / f"{revises_id}.json"
                if cand_rev.is_symlink():
                    raise ValueError(f"待替换草稿禁止为符号链接：{revises_id}")
                if not cand_rev.is_file():
                    raise FileNotFoundError(f"待替换草稿不存在：{revises_id}")
                rev_doc = json.loads(cand_rev.read_text(encoding="utf-8"))
                rev_author = str(rev_doc.get("author_id") or "").strip()
                if rev_author != aid and not can_curate:
                    raise PermissionError(f"仅原作者或指挥部可替换草稿：{revises_id}")
                revises_path = cand_rev
                card["revises"] = revises_id
                prev_hist = list(rev_doc.get("previous_review_history") or []) + list(rev_doc.get("review_history") or [])
                if prev_hist:
                    card["previous_review_history"] = prev_hist
                if not card["bounty_id"] and rev_doc.get("bounty_id"):
                    card["bounty_id"] = _safe_id(str(rev_doc["bounty_id"]), "bounty_id")

            if max_pending_drafts is not None and max_pending_drafts > 0 and not can_curate:
                pending_for_author = 0
                total_for_author = 0
                drafts_dir = self._drafts_dir()
                if drafts_dir.is_dir():
                    for p in drafts_dir.glob("*.json"):
                        if not p.is_file():
                            continue
                        try:
                            existing = json.loads(p.read_text(encoding="utf-8"))
                        except Exception:
                            continue
                        if str(existing.get("author_id") or "").strip() != aid:
                            continue
                        ex_id = str(existing.get("entry_id") or p.stem)
                        if revises_id is not None and ex_id == revises_id:
                            continue
                        total_for_author += 1
                        if str(existing.get("verification_status") or "draft") != "needs_revision":
                            pending_for_author += 1
                hard_total_cap = max(max_pending_drafts * 2, 6)
                if pending_for_author >= max_pending_drafts:
                    raise RuntimeError(
                        f"作者 {aid} 待审草稿已达上限 ({max_pending_drafts})，请先等待复核或将未成型灵感发至讨论频道"
                    )
                if total_for_author >= hard_total_cap:
                    raise RuntimeError(
                        f"作者 {aid} 草稿区总文件已达硬上限 ({hard_total_cap})，请先用 pm1227_blackboard_withdraw_draft 撤回或用 revises 替换旧退修稿"
                    )
            linked = self._linked_bounty(card["bounty_id"])
            if expected_generation is not None:
                if linked is None:
                    raise KeyError(f"悬赏不存在：{card['bounty_id']}")
                if int(linked.get("claim_generation", 0)) != int(expected_generation):
                    raise RuntimeError(
                        f"stale_claim_generation: expected={expected_generation}, current={linked.get('claim_generation', 0)}"
                    )
            if linked:
                card["core_route"] = core_route or _requires_double_review(linked)
                card["bounty_revision"] = int(linked.get("bounty_revision") or 1)
                linked_status = str(linked.get("status") or "")
                linked_gen = int(linked.get("claim_generation", 0))
                rev_gen_matches = (
                    rev_doc is not None
                    and int(rev_doc.get("claim_generation") or 0) > 0
                    and int(rev_doc.get("claim_generation") or 0) == linked_gen
                )
                if linked_status == "open" or (
                    linked_status == "claimed" and linked.get("claimed_by") == aid
                    and not _is_bounty_expired(linked, self._now_utc())
                ):
                    card["claim_generation"] = linked_gen
                    card["claim_status"] = linked_status
                elif linked_status == "in_review" and (
                    linked.get("delivered_by") == aid or linked.get("claimed_by") == aid or rev_gen_matches
                ):
                    card["claim_generation"] = linked_gen
                    card["claim_status"] = "claimed"
            _atomic_write_json(draft_path, card)
            if revises_path is not None:
                revises_path.unlink(missing_ok=True)
                replaced_draft_id = revises_id
                self._record_replaced_draft(revises_id, eid, aid)

        if replaced_draft_id is not None:
            # 必须在退出 .drafts.lock 后更新 bounties.json，避免嵌套锁顺序冲突。
            self._sync_bounty_in_review_draft_replacement(card.get("bounty_id"), replaced_draft_id, eid)

        rel = f"kb/v3/_drafts/{eid}.json"
        out: dict[str, Any] = {
            "ok": True,
            "entry_id": eid,
            "trust_state": "draft",
            "conditionality": resolved_cond,
            "path": rel,
            "local_draft_only": True,
            "read_via": "pm1227_blackboard_get_draft",
            "github_url": None,
            "title_truncated": title_truncated,
        }
        if title_truncated:
            out["original_title_length"] = len(raw_title)
            out["title_limit"] = 240
        if replaced_draft_id is not None:
            out["replaced_draft_id"] = replaced_draft_id
        return out

    def _replaced_drafts_path(self) -> Path:
        return self.root / "blackboard" / "replaced_drafts.json"

    def _record_replaced_draft(self, old_id: str, new_id: str, author_id: str) -> None:
        rp = self._replaced_drafts_path()
        try:
            doc = json.loads(rp.read_text(encoding="utf-8")) if rp.is_file() else {}
        except Exception:
            doc = {}
        mapping = doc.get("replacements") if isinstance(doc.get("replacements"), dict) else {}
        mapping[old_id] = {
            "replaced_by": new_id,
            "replaced_at": self._now_iso(),
            "author_id": author_id,
        }
        if len(mapping) > 500:
            ordered = sorted(mapping.items(), key=lambda kv: str((kv[1] or {}).get("replaced_at") or ""))
            mapping = dict(ordered[-500:])
        _atomic_write_json(rp, {"schema_version": 1, "replacements": mapping})

    def _draft_summaries(self) -> list[dict[str, Any]]:
        draft_dir = self._drafts_dir()
        now_dt = self._now_utc()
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
                rev_exp = _parse_iso(doc.get("review_lease_expires_at"))
                lease_active = rev_exp is not None and rev_exp > now_dt
                prev_hist = list(doc.get("previous_review_history") or [])
                rev_hist = list(doc.get("review_history") or [])
                all_rev_hist = prev_hist + rev_hist
                last_rev = all_rev_hist[-1] if all_rev_hist and isinstance(all_rev_hist[-1], dict) else None
                last_reviewed_at = last_rev.get("reviewed_at") if last_rev else None
                never_reviewed = last_reviewed_at is None
                submitted_at = doc.get("submitted_at")
                updated_at = doc.get("updated_at") or submitted_at
                sub_dt = _parse_iso(submitted_at)
                wait_dt = _parse_iso(updated_at) or sub_dt
                waiting_since = updated_at or submitted_at
                age_secs = max(0, int((now_dt - sub_dt).total_seconds())) if sub_dt is not None else None
                waiting_secs = max(0, int((now_dt - wait_dt).total_seconds())) if wait_dt is not None else None
                if never_reviewed:
                    revised_since_last_review: bool | None = None
                elif (bool(doc.get("revises")) and not rev_hist) or (
                    bool(updated_at) and str(updated_at) > str(last_reviewed_at)
                ):
                    revised_since_last_review = True
                else:
                    revised_since_last_review = False
                ver_status = str(doc.get("verification_status") or "draft")
                awaiting_author_revision = (ver_status == "needs_revision") and (revised_since_last_review is False)
                items.append(
                    {
                        "entry_id": eid,
                        "category": str(doc.get("category") or ""),
                        "author_id": str(doc.get("author_id") or ""),
                        "title": str(doc.get("title") or doc.get("goal") or eid)[:240],
                        "submitted_at": submitted_at,
                        "updated_at": updated_at,
                        "waiting_since": waiting_since,
                        "age_secs": age_secs,
                        "waiting_secs": waiting_secs,
                        "last_reviewed_at": last_reviewed_at,
                        "never_reviewed": never_reviewed,
                        "previous_review_count": len(prev_hist),
                        "revises": doc.get("revises"),
                        "revised_since_last_review": revised_since_last_review,
                        "awaiting_author_revision": awaiting_author_revision,
                        "bounty_id": doc.get("bounty_id"),
                        "verification_status": ver_status,
                        "review_count": len(rev_hist),
                        "under_review_by": doc.get("under_review_by") if lease_active else None,
                        "review_lease_expires_at": doc.get("review_lease_expires_at") if lease_active else None,
                        "core_route": _is_core(doc),
                        **alert_status(self, doc),
                        "path": rel,
                        "local_draft_only": True,
                        "read_via": "pm1227_blackboard_get_draft",
                        "github_url": None,
                    }
                )
        return items

    def get_card(self, entry_id: str) -> dict[str, Any]:
        """读取单条已晋级正式卡片全文 JSON（解决 auto_push=false 时 GitHub 暂无原文的问题）。"""
        eid = _safe_id(entry_id, "entry_id")
        card_path = self._find_formal_path(eid)
        if card_path is None:
            raise FileNotFoundError(f"正式卡片不存在：{eid}（若尚未晋级，请改调 pm1227_blackboard_get_draft）")
        if card_path.is_symlink():
            raise ValueError(f"正式卡片路径禁止为符号链接：{eid}")
        cat = card_path.parent.name
        rel = f"kb/v3/{cat}/{card_path.name}"
        doc = _strip_review_lock(json.loads(card_path.read_text(encoding="utf-8")))
        return {
            "ok": True,
            "hq_alert_status": alert_status(self, doc),
            "entry_id": eid,
            "category": cat,
            "path": rel,
            "github_url": self.github_blob(rel),
            **_github_push_hint(_github_auto_push_enabled()),
            "card": doc,
        }

    def patch_card_metadata(
        self,
        entry_id: str,
        editor_id: str,
        *,
        reason: str,
        conditionality: str | None = None,
        assumptions: list[str] | None = None,
        title: str | None = None,
        tags: list[str] | None = None,
    ) -> dict[str, Any]:
        """指挥部专属：修正已晋级正式卡的元数据（如 conditionality/assumptions），留存 metadata_errata 审计记录。"""
        eid = _safe_id(entry_id, "entry_id")
        ed = _safe_id(editor_id, "editor_id")
        clean_reason = str(reason or "").strip()
        if not clean_reason or _review_placeholder(clean_reason):
            raise ValueError("reason 必须说明勘误依据")
        with _cross_platform_lock(self._drafts_dir() / ".drafts.lock"):
            card_path = self._find_formal_path(eid)
            if card_path is None:
                raise FileNotFoundError(f"正式卡片不存在：{eid}")
            if card_path.is_symlink():
                raise ValueError(f"正式卡片路径禁止为符号链接：{eid}")
            doc = _strip_review_lock(json.loads(card_path.read_text(encoding="utf-8")))
            before = {
                "conditionality": doc.get("conditionality"),
                "assumptions": list(doc.get("assumptions") or []),
                "title": doc.get("title"),
                "tags": list(doc.get("tags") or []),
            }
            new_assumptions = (
                [str(x).strip() for x in assumptions if str(x).strip()]
                if assumptions is not None
                else list(doc.get("assumptions") or [])
            )
            substantive = _substantive_assumptions_local(new_assumptions)
            new_cond = str(conditionality).strip().lower() if conditionality is not None else str(doc.get("conditionality") or "conditional")
            if new_cond not in _CONDITIONALITY_VALUES:
                raise ValueError(f"非法 conditionality：{new_cond!r}，可选 {_CONDITIONALITY_VALUES}")
            if new_cond == "unconditional":
                if substantive:
                    raise ValueError("conditionality='unconditional' 不能携带实质 assumptions；请同步传入空 assumptions 或保留 conditional")
                new_assumptions = []
            doc["conditionality"] = new_cond
            doc["assumptions"] = new_assumptions
            if title is not None:
                clean_title = str(title).strip()
                if not clean_title:
                    raise ValueError("title 不能为空")
                doc["title"] = clean_title[:120]
            if tags is not None:
                if not isinstance(tags, list) or not all(isinstance(t, str) for t in tags):
                    raise ValueError("tags 必须为字符串数组")
                doc["tags"] = [t.strip() for t in tags if t.strip()]
            now = self._now_iso()
            after = {
                "conditionality": doc.get("conditionality"),
                "assumptions": list(doc.get("assumptions") or []),
                "title": doc.get("title"),
                "tags": list(doc.get("tags") or []),
            }
            errata = list(doc.get("metadata_errata") or [])
            errata.append({"at": now, "by": ed, "reason": clean_reason[:400], "before": before, "after": after})
            doc["metadata_errata"] = errata
            _atomic_write_json(card_path, doc)
            rel = f"kb/v3/{card_path.parent.name}/{card_path.name}"
        return {"ok": True, "entry_id": eid, "path": rel, "before": before, "after": after}

    def withdraw_draft(
        self,
        entry_id: str,
        actor_id: str,
        *,
        reason: str = "",
        can_curate: bool = False,
    ) -> dict[str, Any]:
        """原作者或指挥部撤回未晋级草稿，立即释放待审配额。"""
        eid = _safe_id(entry_id, "entry_id")
        aid = _safe_id(actor_id, "actor_id")
        draft_path = self._drafts_dir() / f"{eid}.json"
        if draft_path.is_symlink():
            raise ValueError(f"草稿路径禁止为符号链接：{eid}")
        with _cross_platform_lock(self._drafts_dir() / ".drafts.lock"):
            if not draft_path.is_file():
                raise FileNotFoundError(f"草稿不存在：{eid}")
            doc = json.loads(draft_path.read_text(encoding="utf-8"))
            author_id = str(doc.get("author_id") or "").strip()
            if aid != author_id and not can_curate:
                raise PermissionError(f"仅原作者 ({author_id}) 或指挥部可撤回草稿：{eid}")
            draft_path.unlink()
        return {
            "ok": True,
            "withdrawn_entry_id": eid,
            "actor_id": aid,
            "reason": str(reason or "").strip()[:300],
        }

    def claim_draft_review(
        self,
        entry_id: str,
        reviewer_id: str,
        *,
        ttl_minutes: int = 15,
        note: str = "",
        can_curate: bool = False,
    ) -> dict[str, Any]:
        """登记或释放轻量审稿意向软锁（传 ttl_minutes=0 主动释放；默认 15 分钟）。"""
        eid = _safe_id(entry_id, "entry_id")
        rid = _safe_id(reviewer_id, "reviewer_id")
        if type(ttl_minutes) is bool or not isinstance(ttl_minutes, int) or not (ttl_minutes == 0 or 5 <= ttl_minutes <= 60):
            raise ValueError("ttl_minutes 必须是 0（释放软锁）或 5–60 的整数")
        draft_path = self._drafts_dir() / f"{eid}.json"
        if draft_path.is_symlink():
            raise ValueError(f"草稿路径禁止为符号链接：{eid}")
        now_dt = self._now_utc()
        now_iso = _format_iso(now_dt)
        with _cross_platform_lock(self._drafts_dir() / ".drafts.lock"):
            if not draft_path.is_file():
                raise FileNotFoundError(f"草稿不存在：{eid}")
            doc = json.loads(draft_path.read_text(encoding="utf-8"))
            cur_holder = str(doc.get("under_review_by") or "").strip()
            cur_exp = _parse_iso(doc.get("review_lease_expires_at"))
            lease_active = bool(cur_holder and cur_exp is not None and cur_exp > now_dt)
            if ttl_minutes == 0:
                if not lease_active:
                    if cur_holder:
                        _strip_review_lock(doc)
                        _atomic_write_json(draft_path, doc)
                    return {
                        "ok": True,
                        "entry_id": eid,
                        "released": True,
                        "was_locked": False,
                        "under_review_by": None,
                        "review_lease_expires_at": None,
                    }
                if cur_holder != rid and not can_curate:
                    raise PermissionError(
                        f"仅当前审稿锁持有者 ({cur_holder}) 或指挥部可释放软锁：{eid}"
                    )
                _strip_review_lock(doc)
                _atomic_write_json(draft_path, doc)
                return {
                    "ok": True,
                    "entry_id": eid,
                    "released": True,
                    "was_locked": True,
                    "under_review_by": None,
                    "review_lease_expires_at": None,
                    "reason": str(note or "").strip()[:200],
                }
            exp_iso = _format_iso(now_dt + timedelta(minutes=ttl_minutes))
            author_id = str(doc.get("author_id") or "").strip()
            if rid == author_id:
                raise PermissionError(f"严禁自审认领（reviewer_id == author_id == {rid!r}）")
            if lease_active and cur_holder != rid:
                raise RuntimeError(
                    f"草稿 {eid} 正由 {cur_holder} 审稿中（软锁至 {doc.get('review_lease_expires_at')}）；请先选其他待审草稿"
                )
            doc["under_review_by"] = rid
            doc["review_claimed_at"] = now_iso
            doc["review_lease_expires_at"] = exp_iso
            if str(note or "").strip():
                doc["review_claim_note"] = str(note).strip()[:200]
            _atomic_write_json(draft_path, doc)
            prev_hist = list(doc.get("previous_review_history") or [])
            rev_hist = list(doc.get("review_history") or [])
            all_rev_hist = prev_hist + rev_hist
            last_rev = all_rev_hist[-1] if all_rev_hist and isinstance(all_rev_hist[-1], dict) else None
            last_reviewed_at = last_rev.get("reviewed_at") if last_rev else None
            updated_at = doc.get("updated_at") or doc.get("submitted_at")
            if last_reviewed_at is None:
                revised_since: bool | None = None
            elif (bool(doc.get("revises")) and not rev_hist) or (
                bool(updated_at) and str(updated_at) > str(last_reviewed_at)
            ):
                revised_since = True
            else:
                revised_since = False
            awaiting_rev = (str(doc.get("verification_status") or "draft") == "needs_revision") and (revised_since is False)
        out: dict[str, Any] = {
            "ok": True,
            "entry_id": eid,
            "under_review_by": rid,
            "review_lease_expires_at": exp_iso,
        }
        if awaiting_rev:
            out["awaiting_author_revision"] = True
            out["last_reviewed_at"] = last_reviewed_at
            out["last_review_note"] = str((last_rev or {}).get("note") or "")[:240]
            out["warning"] = "该草稿已被退修且自上次复核以来未更新；若无需重复复核，可立即传 ttl_minutes=0 释放软锁"
        return out

    def get_draft(self, entry_id: str) -> dict[str, Any]:
        """读取单条待审草稿全文（若已晋级为正式卡，返回 status=promoted；若已被 revises 替换，返回 status=replaced）。"""
        eid = _safe_id(entry_id, "entry_id")
        draft_path = self._drafts_dir() / f"{eid}.json"
        if draft_path.is_symlink():
            raise ValueError(f"草稿路径禁止为符号链接：{eid}")
        if not draft_path.is_file():
            formal_path = self._find_formal_path(eid)
            if formal_path is not None and not formal_path.is_symlink():
                cat = formal_path.parent.name
                rel = f"kb/v3/{cat}/{formal_path.name}"
                card_doc = _strip_review_lock(json.loads(formal_path.read_text(encoding="utf-8")))
                return {
                    "ok": True,
                    "entry_id": eid,
                    "status": "promoted",
                    "hq_alert_status": alert_status(self, card_doc),
                    "local_draft_only": False,
                    "category": cat,
                    "path": rel,
                    "github_url": self.github_blob(rel),
                    **_github_push_hint(_github_auto_push_enabled()),
                    "notice": "该草稿已晋级为正式卡片；后续请直接调用 pm1227_blackboard_get_card 读取。",
                    "card": card_doc,
                    "draft": card_doc,
                }
            rp = self._replaced_drafts_path()
            if rp.is_file():
                try:
                    rmap = (json.loads(rp.read_text(encoding="utf-8")) or {}).get("replacements") or {}
                except Exception:
                    rmap = {}
                if eid in rmap:
                    cur = eid
                    rec: dict[str, Any] = {}
                    for _ in range(10):
                        nxt = rmap.get(cur)
                        if not isinstance(nxt, dict) or not nxt.get("replaced_by"):
                            break
                        rec = nxt
                        nxt_id = str(nxt["replaced_by"])
                        if nxt_id == cur:
                            break
                        cur = nxt_id
                    if cur != eid:
                        is_formal = self._find_formal_path(cur) is not None
                        return {
                            "ok": True,
                            "entry_id": eid,
                            "status": "replaced",
                            "replaced_by": cur,
                            "replaced_at": rec.get("replaced_at"),
                            "read_via": "pm1227_blackboard_get_card" if is_formal else "pm1227_blackboard_get_draft",
                            "notice": f"该草稿已被修订版 {cur} 原子替换，请改查 {cur}。",
                        }
            raise FileNotFoundError(f"草稿不存在：{eid}")
        doc = json.loads(draft_path.read_text(encoding="utf-8"))
        return {
            "ok": True,
            "entry_id": eid,
            "status": "draft",
            "hq_alert_status": alert_status(self, doc),
            "local_draft_only": True,
            "path": f"kb/v3/_drafts/{eid}.json",
            "draft": doc,
        }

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
        expected_type: str | None = None,
        removed_source: str | None = None,
        replacement_source: str | None = None,
        require_irreplaceable: bool = False,
        lean_command: list[str] | None = None,
        bounty_action: str | None = None,
        model_id: str | None = None,
        verification_method: str | None = None,
        evidence_summary: str | None = None,
        reviewer_identity: dict[str, Any] | None = None,
        core_route: bool = False,
        counterexample_ref: str | None = None,
        lemma_gap: str | None = None,
        allow_post_promotion_append: bool = False,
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
        display_family = family or _infer_declared_family(model_id)
        if target_category is not None and target_category not in VALID_CATEGORIES:
            raise ValueError(f"非法目标分类：{target_category!r}，可选 {VALID_CATEGORIES}")
        if bounty_action is not None and bounty_action not in ("complete", "reopen"):
            raise ValueError(f"非法 bounty_action：{bounty_action!r}，可选 ('complete', 'reopen')")

        draft_path = self._drafts_dir() / f"{eid}.json"
        marked_stale: list[str] = []
        bounty_updated: dict[str, Any] | None = None
        rel_out = ""
        lean_receipt: dict[str, Any] | None = None

        has_lean_input = lean_source is not None or lean_declaration is not None
        need_lean_outside_lock = False
        draft_snapshot_sha = ""
        frozen_target_for_lean = ""
        cat_for_lean = ""
        bounty_id: str | None = None
        pending: str | None = None
        result_state = "draft"
        doc: dict[str, Any] = {}
        review_record: dict[str, Any] = {}
        refute_targets: list[str] = []

        def _prepare_and_gate(locked_doc: dict[str, Any]) -> tuple[str | None, dict[str, Any], list[str]]:
            author_id = str(locked_doc.get("author_id") or "").strip()
            if not author_id:
                raise ValueError(f"草稿缺少 author_id，拒绝复核：{eid}")
            if rid == author_id:
                raise PermissionError(f"严禁自审晋级（reviewer_id == author_id == {rid!r}）")

            now = self._now_iso()
            rec = {
                "reviewer_id": rid,
                "author_id": author_id,
                "decision": dec,
                "note": note,
                "reviewed_at": now,
                "model_id": model_id.strip(),
                "model_family": display_family,
                "model_family_verified": family is not None,
                "verification_method": verification_method.strip(),
                "evidence_summary": evidence_summary.strip(),
            }

            for key, detail in (("counterexample_ref", counterexample_ref), ("lemma_gap", lemma_gap)):
                if detail is not None:
                    if not isinstance(detail, str) or _review_placeholder(detail):
                        raise ValueError(f"{key} 必须提供可复核的具体证据")
                    rec[key] = detail.strip()
                    locked_doc.setdefault("hq_reason", key)
            linked = self._linked_bounty(locked_doc.get("bounty_id"))
            if core_route or (linked and _requires_double_review(linked)):
                locked_doc["core_route"] = True
            # 双审绑定首审材料（目标命题、Lean 摘要、声明名、反驳对象），防止次审静默替换。
            norm_lean_sha = (
                hashlib.sha256(lean_source.replace("\r\n", "\n").encode("utf-8")).hexdigest()
                if isinstance(lean_source, str) and lean_source.strip()
                else None
            )
            norm_decl = lean_declaration.strip() if isinstance(lean_declaration, str) and lean_declaration.strip() else None
            norm_target = (
                expected_type.replace("\r\n", "\n").strip()
                if isinstance(expected_type, str) and expected_type.strip()
                else (str(locked_doc.get("target_statement")).strip() if locked_doc.get("target_statement") else None)
            )
            if locked_doc.get("target_statement") and expected_type is not None:
                if expected_type.replace("\r\n", "\n").strip() != str(locked_doc["target_statement"]).strip():
                    raise ValueError("expected_type 与草稿冻结的 target_statement 不一致")
            ref_targets: list[str] = list(locked_doc.get("refutes") or [])
            if refutes_entry_id:
                ref_targets.append(_safe_id(refutes_entry_id, "refutes_entry_id"))
            ref_targets = list(dict.fromkeys(ref_targets))
            existing_binding = locked_doc.get("review_binding")
            if isinstance(existing_binding, dict):
                if norm_lean_sha and existing_binding.get("lean_source_sha256") and norm_lean_sha != existing_binding["lean_source_sha256"]:
                    raise ValueError("双审 lean_source 摘要与首审绑定不一致")
                if norm_decl and existing_binding.get("lean_declaration") and norm_decl != existing_binding["lean_declaration"]:
                    raise ValueError("双审 lean_declaration 与首审绑定不一致")
                if norm_target and existing_binding.get("target_statement") and norm_target != existing_binding["target_statement"]:
                    raise ValueError("双审 target_statement 与首审绑定不一致")
                if ref_targets != list(existing_binding.get("refutes") or []) and dec == "refuted":
                    raise ValueError("双审 refutes 目标与首审绑定不一致")
            elif _is_core(locked_doc):
                locked_doc["review_binding"] = {
                    "target_statement": norm_target,
                    "lean_source_sha256": norm_lean_sha,
                    "lean_declaration": norm_decl,
                    "refutes": ref_targets,
                }
            pend = _review_gate(locked_doc, rec)
            _strip_review_lock(locked_doc)
            locked_doc["needs_hq_review"] = bool(locked_doc.get("hq_reason"))
            locked_doc["review_history"] = [*(locked_doc.get("review_history") or []), rec]
            locked_doc["review"] = rec
            return pend, rec, ref_targets

        def _commit_promoted_locked(
            locked_doc: dict[str, Any],
            rec: dict[str, Any],
            ref_targets: list[str],
            verified_res: dict[str, Any] | None,
            replay_res: dict[str, Any] | None = None,
        ) -> tuple[str, str, dict[str, Any] | None, list[str], dict[str, Any]]:
            if self._find_formal_path(eid) is not None:
                raise FileExistsError(f"正式卡片已存在，禁止覆盖：{eid}")

            artifact_paths = [str(p).replace("\\", "/") for p in (locked_doc.get("artifact_paths") or []) if str(p).strip()]
            artifact_hashes = dict(locked_doc.get("artifact_hashes") or {})
            delivery_kind = str(locked_doc.get("delivery_kind") or "research_handoff")
            evidence_level = str(locked_doc.get("evidence_level") or "analytical")
            raw_assumptions = [str(x).strip() for x in (locked_doc.get("assumptions") or []) if str(x).strip()]
            conditionality = str(locked_doc.get("conditionality") or ("conditional" if raw_assumptions else "unconditional"))
            pending_lean_write: tuple[Path, str] | None = None
            receipt: dict[str, Any] | None = None

            if dec == "accepted":
                cat = target_category or str(locked_doc.get("category") or "handoffs")
                if cat not in VALID_CATEGORIES:
                    raise ValueError(f"非法卡片分类：{cat!r}")
                if verified_res is not None:
                    assert isinstance(lean_source, str) and isinstance(lean_declaration, str)
                    frozen_target = str(locked_doc.get("target_statement") or "").strip()
                    axioms = list(verified_res.get("axioms") or [])
                    norm_src = lean_source.replace("\r\n", "\n")
                    src_sha = hashlib.sha256(norm_src.encode("utf-8")).hexdigest()
                    lean_rel = f"kb/v3/{cat}/{eid}.lean"
                    lean_path = self.root / lean_rel
                    pending_lean_write = (lean_path, norm_src)
                    if lean_rel not in artifact_paths:
                        artifact_paths.append(lean_rel)
                    artifact_hashes[lean_rel] = src_sha
                    qualified_decl = str(verified_res.get("declaration") or lean_declaration.strip())
                    receipt = {
                        "status": "kernel_checked",
                        "exit_code": 0,
                        "declaration": qualified_decl,
                        "axioms": axioms,
                        "stdout": str(verified_res.get("stdout") or "").strip(),
                        "stderr": str(verified_res.get("stderr") or ""),
                        "source_sha256": src_sha,
                        "source_path": lean_rel,
                        "target_statement": frozen_target,
                        "target_matched": verified_res["target_matched"],
                        "lean_version": verified_res.get("lean_version"),
                    }
                    if replay_res is not None:
                        receipt["three_way_replay"] = {
                            "verdict": replay_res.get("verdict"),
                            "dependency": replay_res.get("dependency"),
                        }
                    rec["lean_receipt"] = receipt
                    r_state = "verified"
                    if delivery_kind == "research_handoff":
                        delivery_kind = "formal_certificate"
                    if evidence_level == "analytical":
                        evidence_level = "lean_kernel_checked"
                else:
                    r_state = "reviewed"
            else:
                # 统一反例与自身被驳倒语义，确保磁盘、pm-atlas 与 audit_corpus.py 完全一致：
                # 1. 有 refutes 目标：确认该反例卡自身有效 (reviewed + counterexample + refutes 边)；
                # 2. 无 refutes 目标：本卡自身命题错误 (refuted + barriers + statement_false)。
                locked_doc["refutation_note"] = note.strip()
                locked_doc["refutes"] = ref_targets
                if ref_targets:
                    cat = target_category or "counterexamples"
                    conditionality = "counterexample"
                    rec["decision"] = "accepted"
                    rec["verdict"] = "counterexample_confirmed"
                    r_state = "reviewed"
                else:
                    cat = target_category or "barriers"
                    conditionality = "refuted"
                    rec["decision"] = "needs_revision"
                    rec["statement_false"] = True
                    r_state = "refuted"

            edge_source = dict(locked_doc, refutes=ref_targets)
            edges = self._validate_promotion_edges(eid, edge_source)
            if r_state == "verified" and conditionality == "unconditional":
                for rel_name in ("depends_on", "derived_from"):
                    for target_id in edges.get(rel_name, ()):
                        t_path = self._find_formal_path(target_id)
                        if t_path is None:
                            continue
                        t_doc = json.loads(t_path.read_text(encoding="utf-8"))
                        t_trust = str(t_doc.get("trust_state") or t_doc.get("verification_status") or "")
                        t_cond = str(t_doc.get("conditionality") or "")
                        if t_trust != "verified" or t_cond != "unconditional":
                            raise ValueError(
                                f"无条件 verified 卡片禁止依赖非 verified/unconditional 上游：{rel_name} -> {target_id} "
                                f"(trust={t_trust}, conditionality={t_cond})；请先声明 assumptions 或改用 reviewed"
                            )
            final_doc = self._build_canonical_promoted_doc(
                entry_id=eid,
                category=cat,
                doc=locked_doc,
                trust_state=r_state,
                conditionality=conditionality,
                edges=edges,
                assumptions=raw_assumptions,
                artifact_paths=artifact_paths,
                artifact_hashes=artifact_hashes,
                delivery_kind=delivery_kind,
                evidence_level=evidence_level,
                review_record=rec,
            )

            out_rel = f"kb/v3/{cat}/{eid}.json"
            if pending_lean_write is None:
                _atomic_write_json(self.root / out_rel, final_doc)
            else:
                from _handoff_drafts import _atomic_write_bytes
                from verifier import LeanAdmissionError, check_online_lean

                source_path, source_text = pending_lean_write
                source_bytes = source_text.encode("utf-8")
                document = (json.dumps(final_doc, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
                check_online_lean()
                try:
                    existing = source_path.read_bytes()
                except FileNotFoundError:
                    existing = None
                if existing is not None and existing != source_bytes:
                    raise FileExistsError(f"禁止覆盖已有 Lean 源码：{eid}")
                if existing is None:
                    _atomic_write_bytes(source_path, source_bytes, before_replace=check_online_lean)
                try:
                    check_online_lean()
                    _atomic_write_bytes(self.root / out_rel, document, before_replace=check_online_lean)
                except LeanAdmissionError:
                    # The callback aborts before the document rename. Never delete an existing artifact.
                    if existing is None and source_path.read_bytes() == source_bytes:
                        source_path.unlink()
                    raise
            draft_path.unlink()

            stale: list[str] = []
            if dec == "refuted":
                stale = self._propagate_refutation(eid, ref_targets if ref_targets else [eid])
            return out_rel, r_state, receipt, stale, final_doc

        if dec == "accepted" and has_lean_input and os.environ.get("PM1227_DISABLE_LEAN_VERIFIED", "").strip().lower() in {"1", "true", "yes"}:
            raise PermissionError("管理员已临时关闭 Lean verified 晋级（PM1227_DISABLE_LEAN_VERIFIED=1），请改用 reviewed 复核")
        # 阶段 1（短锁）：读取草稿并校验门卫；非 Lean 晋级直接落盘，Lean 校验放到锁外执行。
        with _cross_platform_lock(self._drafts_dir() / ".drafts.lock"):
            if not draft_path.is_file():
                formal_path = self._find_formal_path(eid)
                if formal_path is not None and allow_post_promotion_append:
                    f_doc = json.loads(formal_path.read_text(encoding="utf-8"))
                    f_author = str(f_doc.get("author_id") or "").strip()
                    if rid == f_author:
                        raise PermissionError(f"严禁自审追加复核（reviewer_id == author_id == {rid!r}）")
                    f_hist = list(f_doc.get("review_history") or [])
                    if any(isinstance(r, dict) and r.get("reviewer_id") == rid for r in f_hist):
                        raise RuntimeError(f"审稿人 {rid} 已对该正式卡提交过复核记录：{eid}")
                    now = self._now_iso()
                    appended_rec: dict[str, Any] = {
                        "reviewer_id": rid,
                        "author_id": f_author,
                        "decision": dec,
                        "note": note,
                        "reviewed_at": now,
                        "model_id": model_id.strip(),
                        "model_family": display_family,
                        "model_family_verified": family is not None,
                        "verification_method": verification_method.strip(),
                        "evidence_summary": evidence_summary.strip(),
                        "post_promotion_append": True,
                    }
                    if counterexample_ref and not _review_placeholder(counterexample_ref):
                        appended_rec["counterexample_ref"] = counterexample_ref.strip()
                    if lemma_gap and not _review_placeholder(lemma_gap):
                        appended_rec["lemma_gap"] = lemma_gap.strip()
                    f_hist.append(appended_rec)
                    f_doc["review_history"] = f_hist
                    if dec == "refuted":
                        f_doc["needs_hq_review"] = True
                        f_doc["hq_reason"] = "post_promotion_refutation_review"
                    _atomic_write_json(formal_path, f_doc)
                    f_rel = f"kb/v3/{formal_path.parent.name}/{formal_path.name}"
                    return {
                        "ok": True,
                        "entry_id": eid,
                        "decision": dec,
                        "appended_post_promotion": True,
                        "trust_state": str(f_doc.get("trust_state") or "reviewed"),
                        "verification_status": str(f_doc.get("verification_status") or "reviewed"),
                        **alert_status(self, f_doc),
                        "model_family": display_family,
                        "model_family_verified": family is not None,
                        "path": f_rel,
                        "github_url": self.github_blob(f_rel),
                        **_github_push_hint(_github_auto_push_enabled()),
                        "review_count": len(f_hist),
                    }
                if formal_path is not None:
                    raise FileNotFoundError(
                        f"草稿不存在（已晋级为正式卡）：{eid}；如需追加独立复核意见，请带 allow_post_promotion_append=true 重试"
                    )
                raise FileNotFoundError(f"草稿不存在：{eid}")
            raw_bytes = draft_path.read_bytes()
            doc = json.loads(raw_bytes.decode("utf-8"))
            pending, review_record, refute_targets = _prepare_and_gate(doc)
            bounty_id = doc.get("bounty_id")
            if pending:
                doc["trust_state"] = "draft"
                doc["verification_status"] = pending
                _atomic_write_json(draft_path, doc)
                rel_out = f"kb/v3/_drafts/{eid}.json"
                result_state = "draft"
            elif dec == "accepted" and has_lean_input:
                if self._find_formal_path(eid) is not None:
                    raise FileExistsError(f"正式卡片已存在，禁止覆盖：{eid}")
                cat_for_lean = target_category or str(doc.get("category") or "handoffs")
                if cat_for_lean not in VALID_CATEGORIES:
                    raise ValueError(f"非法卡片分类：{cat_for_lean!r}")
                if not (isinstance(lean_source, str) and lean_source.strip() and isinstance(lean_declaration, str) and lean_declaration.strip()):
                    raise ValueError("启用 Lean 内核晋级必须同时提供非空 lean_source 与 lean_declaration")
                frozen_target = doc.get("target_statement")
                if not isinstance(frozen_target, str) or not frozen_target.strip():
                    raise ValueError("启用 Lean verified 晋级必须在草稿中冻结非空 target_statement")
                draft_snapshot_sha = hashlib.sha256(raw_bytes).hexdigest()
                frozen_target_for_lean = frozen_target.strip()
                need_lean_outside_lock = True
            else:
                rel_out, result_state, lean_receipt, marked_stale, doc = _commit_promoted_locked(
                    doc, review_record, refute_targets, None
                )

        # 阶段 2（锁外）：执行耗时 Lean 内核核验（及可选三路重放门禁），不阻塞并发 post_card / list_drafts / 其他复核。
        replay_res: dict[str, Any] | None = None
        if need_lean_outside_lock:
            from verifier import check_online_lean

            assert isinstance(lean_source, str) and isinstance(lean_declaration, str)
            if require_irreplaceable and not (isinstance(removed_source, str) and removed_source.strip()):
                raise ValueError("启用 require_irreplaceable 必须同时提供 removed_source")
            verify_res = self._run_lean_verify(
                lean_source,
                lean_declaration.strip(),
                lean_command=lean_command,
                expected_type=frozen_target_for_lean,
            )
            axioms = list(verify_res.get("axioms") or [])
            non_std = [a for a in axioms if a not in STANDARD_LEAN_AXIOMS]
            if (verify_res.get("status") != "kernel_checked" or verify_res.get("exit_code") != 0
                    or verify_res.get("target_matched") is not True or non_std):
                raise RuntimeError(
                    f"Lean 内核核验未通过（status={verify_res.get('status')}, "
                    f"reason={verify_res.get('reason')}, "
                    f"exit_code={verify_res.get('exit_code')}, non_standard_axioms={non_std}）"
                )
            if isinstance(removed_source, str) and removed_source.strip():
                replay_res = self._run_three_way_replay(
                    lean_source,
                    removed_source,
                    replacement_source if isinstance(replacement_source, str) and replacement_source.strip() else None,
                    declaration=lean_declaration.strip(),
                    lean_command=lean_command,
                )
                if require_irreplaceable and replay_res.get("verdict") != "verified_irreplaceable":
                    raise RuntimeError(
                        f"三路重放未通过不可替代门禁（verdict={replay_res.get('verdict')}）"
                    )
            # 阶段 3（短锁）：复核草稿字节摘要未发生变化后原子提交晋级。
            with _cross_platform_lock(self._drafts_dir() / ".drafts.lock"):
                check_online_lean()
                if not draft_path.is_file():
                    raise RuntimeError(f"Lean 核验期间草稿已被处理或删除：{eid}")
                cur_bytes = draft_path.read_bytes()
                if hashlib.sha256(cur_bytes).hexdigest() != draft_snapshot_sha:
                    raise RuntimeError(f"Lean 核验期间草稿发生变化，拒绝晋级：{eid}")
                doc = json.loads(cur_bytes.decode("utf-8"))
                pending, review_record, refute_targets = _prepare_and_gate(doc)
                bounty_id = doc.get("bounty_id")
                check_online_lean()
                if pending:
                    doc["trust_state"] = "draft"
                    doc["verification_status"] = pending
                    _atomic_write_json(draft_path, doc)
                    rel_out = f"kb/v3/_drafts/{eid}.json"
                    result_state = "draft"
                else:
                    rel_out, result_state, lean_receipt, marked_stale, doc = _commit_promoted_locked(
                        doc, review_record, refute_targets, verify_res, replay_res
                    )

        if bounty_id and bounty_action and pending not in ("needs_second_review", "disputed"):
            if bounty_action != "complete" or result_state in ("reviewed", "verified"):
                bounty_updated = self._update_bounty_after_review(
                    str(bounty_id), bounty_action, rid, doc.get("claim_generation"), doc.get("claim_status"),
                    expected_revision=doc.get("bounty_revision"),
                    delivered_entry_id=eid,
                )
        elif bounty_id and not bounty_action and pending not in ("needs_second_review", "disputed") and result_state in ("reviewed", "verified"):
            from _blackboard_bounties import (
                _is_partial_or_non_closing_delivery,
                _should_auto_complete_after_peer_promotion,
            )
            note_text = str(review_record.get("note") or "")
            if _should_auto_complete_after_peer_promotion(doc, result_state, note_text):
                bounty_updated = self._update_bounty_after_review(
                    str(bounty_id),
                    "complete",
                    rid,
                    doc.get("claim_generation"),
                    doc.get("claim_status"),
                    expected_revision=doc.get("bounty_revision"),
                    delivered_entry_id=eid,
                )
            else:
                reason = (
                    "barrier_or_partial"
                    if _is_partial_or_non_closing_delivery(doc, note_text)
                    else "awaiting_hq_acceptance"
                )
                bounty_updated = self._mark_bounty_in_review_after_promotion(
                    str(bounty_id),
                    eid,
                    str(doc.get("author_id") or ""),
                    rid,
                    doc.get("claim_generation"),
                    expected_revision=doc.get("bounty_revision"),
                    in_review_reason=reason,
                )

        extra_read_hint = (
            {"read_via": "pm1227_blackboard_get_draft"}
            if result_state == "draft"
            else _github_push_hint(_github_auto_push_enabled())
        )
        return {
            "ok": True,
            "entry_id": eid,
            "decision": dec,
            "trust_state": result_state,
            "verification_status": doc["verification_status"],
            "needs_hq_review": doc["needs_hq_review"],
            "hq_reason": doc.get("hq_reason"),
            "model_family": display_family,
            "model_family_verified": family is not None,
            "path": rel_out,
            "local_draft_only": result_state == "draft",
            "github_url": None if result_state == "draft" else self.github_blob(rel_out),
            **extra_read_hint,
            "lean_receipt": lean_receipt,
            "marked_stale_entries": marked_stale,
            "bounty_updated": bounty_updated,
            "hq_alert_status": alert_status(self, doc),
        }
