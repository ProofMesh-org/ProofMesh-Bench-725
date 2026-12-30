"""Blackboard card submission, review, promotion and refutation."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from _blackboard_common import (
    STANDARD_LEAN_AXIOMS, VALID_CATEGORIES, VALID_REVIEW_DECISIONS, _atomic_write_json,
    _atomic_write_text, _cross_platform_lock, _is_bounty_expired, _is_core,
    _requires_double_review, _review_gate, _review_placeholder, _safe_id, provisioned_family,
    validate_review_evidence,
)


class _DraftMixin:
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
        now = self._now_iso()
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
            "submitted_at": self._now_iso(),
        }
        with _cross_platform_lock(self._drafts_dir() / ".drafts.lock"):
            if draft_path.is_file():
                raise FileExistsError(f"草稿已存在：{eid}，请换新 entry_id 或先完成复核")
            linked = self._linked_bounty(card["bounty_id"])
            if linked:
                card["core_route"] = core_route or _requires_double_review(linked)
                if linked.get("status") == "open" or (
                    linked.get("status") == "claimed" and linked.get("claimed_by") == aid
                    and not _is_bounty_expired(linked, self._now_utc())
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

            now = self._now_iso()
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
                        verify_res = self._run_lean_verify(lean_source, lean_declaration.strip(), lean_command=lean_command)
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
