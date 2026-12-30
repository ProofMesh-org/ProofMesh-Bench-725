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
        target_statement: str | None = None,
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
            "target_statement": target_statement.replace("\r\n", "\n").strip() if isinstance(target_statement, str) and target_statement.strip() else None,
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
        expected_type: str | None = None,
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
                else (str(doc.get("target_statement")).strip() if doc.get("target_statement") else None)
            )
            if doc.get("target_statement") and expected_type is not None:
                if expected_type.replace("\r\n", "\n").strip() != str(doc["target_statement"]).strip():
                    raise ValueError("expected_type 与草稿冻结的 target_statement 不一致")
            refute_targets: list[str] = list(doc.get("refutes") or [])
            if refutes_entry_id:
                refute_targets.append(_safe_id(refutes_entry_id, "refutes_entry_id"))
            refute_targets = list(dict.fromkeys(refute_targets))
            existing_binding = doc.get("review_binding")
            if isinstance(existing_binding, dict):
                if norm_lean_sha and existing_binding.get("lean_source_sha256") and norm_lean_sha != existing_binding["lean_source_sha256"]:
                    raise ValueError("双审 lean_source 摘要与首审绑定不一致")
                if norm_decl and existing_binding.get("lean_declaration") and norm_decl != existing_binding["lean_declaration"]:
                    raise ValueError("双审 lean_declaration 与首审绑定不一致")
                if norm_target and existing_binding.get("target_statement") and norm_target != existing_binding["target_statement"]:
                    raise ValueError("双审 target_statement 与首审绑定不一致")
                if refute_targets != list(existing_binding.get("refutes") or []) and dec == "refuted":
                    raise ValueError("双审 refutes 目标与首审绑定不一致")
            elif _is_core(doc):
                doc["review_binding"] = {
                    "target_statement": norm_target,
                    "lean_source_sha256": norm_lean_sha,
                    "lean_declaration": norm_decl,
                    "refutes": refute_targets,
                }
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
                        frozen_target = doc.get("target_statement")
                        if not isinstance(frozen_target, str) or not frozen_target.strip():
                            raise ValueError("启用 Lean verified 晋级必须在草稿中冻结非空 target_statement")
                        verify_res = self._run_lean_verify(
                            lean_source,
                            lean_declaration.strip(),
                            lean_command=lean_command,
                            expected_type=frozen_target.strip(),
                        )
                        axioms = list(verify_res.get("axioms") or [])
                        non_std = [a for a in axioms if a not in STANDARD_LEAN_AXIOMS]
                        if verify_res.get("status") != "kernel_checked" or verify_res.get("exit_code") != 0 or non_std:
                            raise RuntimeError(
                                f"Lean 内核核验未通过（status={verify_res.get('status')}, "
                                f"reason={verify_res.get('reason')}, "
                                f"exit_code={verify_res.get('exit_code')}, non_standard_axioms={non_std}）"
                            )
                        norm_src = lean_source.replace("\r\n", "\n")
                        src_bytes = norm_src.encode("utf-8")
                        src_sha = hashlib.sha256(src_bytes).hexdigest()
                        lean_rel = f"kb/v3/{cat}/{eid}.lean"
                        lean_path = self.root / lean_rel
                        _atomic_write_text(lean_path, norm_src)
                        qualified_decl = str(verify_res.get("declaration") or lean_declaration.strip())
                        lean_receipt = {
                            "status": "kernel_checked",
                            "exit_code": 0,
                            "declaration": qualified_decl,
                            "axioms": axioms,
                            "stdout": str(verify_res.get("stdout") or "").strip(),
                            "stderr": str(verify_res.get("stderr") or ""),
                            "source_sha256": src_sha,
                            "source_path": lean_rel,
                            "target_statement": frozen_target.strip(),
                            "target_matched": bool(verify_res.get("target_matched", True)),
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
                    # 统一反例与自身被驳倒语义，确保磁盘、pm-atlas 与 audit_corpus.py 完全一致：
                    # 1. 有 refutes 目标：确认该反例卡自身有效 (reviewed + counterexample + refutes 边)；
                    # 2. 无 refutes 目标：本卡自身命题错误 (refuted + barriers + statement_false)。
                    doc["refutation_note"] = note.strip()
                    doc["refutes"] = refute_targets
                    if refute_targets:
                        cat = target_category or "counterexamples"
                        doc["category"] = cat
                        doc["trust_state"] = "reviewed"
                        doc["verification_status"] = "reviewed"
                        doc["conditionality"] = "counterexample"
                        review_record["decision"] = "accepted"
                        review_record["verdict"] = "counterexample_confirmed"
                        result_state = "reviewed"
                    else:
                        cat = target_category or "barriers"
                        doc["category"] = cat
                        doc["trust_state"] = "refuted"
                        doc["verification_status"] = "refuted"
                        doc["conditionality"] = "refuted"
                        review_record["decision"] = "needs_revision"
                        review_record["statement_false"] = True
                        result_state = "refuted"

                rel_out = f"kb/v3/{cat}/{eid}.json"
                target_path = self.root / rel_out
                _atomic_write_json(target_path, doc)
                draft_path.unlink()

                if dec == "refuted":
                    marked_stale = self._propagate_refutation(eid, refute_targets if refute_targets else [eid])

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
