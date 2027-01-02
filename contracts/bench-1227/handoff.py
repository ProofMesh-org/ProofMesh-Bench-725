#!/usr/bin/env python3
"""1227 研究台（V3.0）6 字段极简研究交接单与 `kb/v3/` 落盘契约。

仅依赖 Python 3.11+ 标准库。强制隔离条件定理与无条件定理，
严禁在声明 `unconditional` 时携带未证前提。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from collections.abc import Callable, Sequence
from contextlib import AbstractContextManager, ExitStack, nullcontext
from typing import Any

_HERE = str(Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)
_BRIDGE = str(Path(__file__).resolve().parents[1] / "pm-bridge")
if _BRIDGE not in sys.path:
    sys.path.insert(0, _BRIDGE)

from _blackboard_common import _cross_platform_lock
from client import PMBridgeClient, file_lock, sync_directory
from local_contract import AXIOMS

if __package__:
    from .verifier import check_online_lean, verify_host_leaf, verify_lean_source
else:
    from verifier import check_online_lean, verify_host_leaf, verify_lean_source

from _handoff_payload import (
    CONDITIONALITY_VALUES, DELIVERY_KINDS, DRAFTS_DIRNAME, ENTRY_ID_RE, HANDOFF_SCHEMA,
    KB_CATEGORIES, MAX_DELIVERY_CONTENT_BYTES, STANDARD_LEAN_AXIOMS, TRUST_STATES,
    _DEFAULT_CATEGORY_BY_DELIVERY, _HandoffPayload, _KIND_BY_CATEGORY, _NO_ASSUMPTION_MARKERS,
    _canonical_json_bytes, _has_substantive_assumptions, _sha256_file, _validate_entry_id,
)
from _handoff_drafts import (
    _atomic_write_bytes, _bound_original, _check_owner, _entry_lock, _existing_entry,
    _is_valid_lean_verified_receipt, _read, _review_document,
)


# Keep the annotated fields in an imported dataclass. A file loader may execute
# this entry point without registering it in sys.modules for dataclasses.
@dataclass
class ResearchHandoff(_HandoffPayload):
    """面向多 Agent 接力的 6 字段研究交接单。"""

    @staticmethod
    def _timestamp() -> str:
        return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    def submit_pm_delivery(
        self,
        pm: PMBridgeClient,
        record: dict[str, Any],
        kb_v3_root: str | Path | None,
    ) -> tuple[dict[str, Any], Path | None]:
        """Serialize competing claims on one local ID, including the Host commit."""
        if pm.dry_run or kb_v3_root is None:
            return pm.submit_delivery(record), None

        root = Path(kb_v3_root)
        doc = json.loads(record["payload"]["content"])
        entry_id = doc["id"]
        with _entry_lock(root, entry_id):
            # Avoid committing an unrelated delivery that could never own this draft.
            prior = _existing_entry(root, entry_id)
            if prior:
                previous = _read(prior).get("pm_delivery_receipt", {})
                expected = {
                    "project_id": record["project_id"],
                    "work_id": record["work_id"],
                    "request_id": record["request_id"],
                    "version": record["payload"]["work_version"],
                    "lease_epoch": record["payload"]["lease_epoch"],
                    "content_sha256": record["expected_content_sha256"],
                }
                if any(previous.get(k) != v for k, v in expected.items()):
                    raise ValueError("entry_id 已绑定其他交付")
            receipt = pm.submit_delivery(record)
            if prior:
                _check_owner(previous, receipt)
                # A retry after review must not resurrect the draft or erase a revision note.
                return receipt, prior if prior.parent.name == DRAFTS_DIRNAME else None
            return receipt, _save_draft_locked(root, doc, receipt)

    def save_draft(
        self,
        kb_v3_root: str | Path,
        entry_id: str,
        *,
        category: str | None = None,
        delivery_receipt: dict[str, Any] | None = None,
    ) -> Path:
        """原子落盘未复核草稿至 `kb/v3/_drafts/<entry_id>.json`（绝不进入正式检索索引）。"""
        _validate_entry_id(entry_id)
        root = Path(kb_v3_root)
        doc = self.to_dict(entry_id=entry_id, category=category)
        with _entry_lock(root, entry_id):
            prior = _existing_entry(root, entry_id)
            if prior:
                if prior.parent.name != DRAFTS_DIRNAME or delivery_receipt is None:
                    raise ValueError("entry_id 已有草稿或正式记录")
                _check_owner(_read(prior).get("pm_delivery_receipt", {}), delivery_receipt)
                return prior
            return _save_draft_locked(root, doc, delivery_receipt)

    def save_to_kb_v3(
        self,
        kb_v3_root: str | Path,
        entry_id: str,
        *,
        category: str | None = None,
    ) -> Path:
        """原子落盘至 `kb/v3/<category>/<entry_id>.json`，供 `pm-atlas` 增量索引读取。"""
        _validate_entry_id(entry_id)
        cat = category or _DEFAULT_CATEGORY_BY_DELIVERY[self.delivery_kind]
        if cat not in KB_CATEGORIES:
            raise ValueError(f"未知 kb/v3 分类：{cat!r}")
        doc = self.to_dict(entry_id=entry_id, category=cat)
        if "verified" in (doc["trust_state"], doc["verification_status"]):
            raise ValueError("verified 必须经过受信 Host 和独立内核核验")
        root = Path(kb_v3_root)
        with _entry_lock(root, entry_id), _cross_platform_lock(root / DRAFTS_DIRNAME / ".drafts.lock"):
            prior = _existing_entry(root, entry_id)
            if prior and (prior.parent.name == DRAFTS_DIRNAME or "pm_delivery_receipt" in _read(prior)):
                raise ValueError("禁止覆盖已有草稿或 PM 晋级记录")
            target = root / cat / f"{entry_id}.json"
            _write(target, doc)
            return target


def _write(path: Path, doc: dict[str, Any]) -> None:
    data = json.dumps(doc, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False) + "\n"
    if doc.get("trust_state") == "verified":
        check_online_lean()
        _atomic_write_bytes(path, data.encode("utf-8"), before_replace=check_online_lean)
    else:
        _atomic_write_bytes(path, data.encode("utf-8"))


def _save_draft_locked(root: Path, doc: dict[str, Any], receipt: dict[str, Any] | None) -> Path:
    target = root / DRAFTS_DIRNAME / f"{doc['id']}.json"
    draft = dict(doc, trust_state="draft", verification_status="unverified", _pm_draft_format=2)
    if receipt is not None:
        if receipt.get("dry_run"):
            raise ValueError("禁止保存 dry-run 回执")
        draft["pm_delivery_receipt"] = receipt
    _write(target, draft)
    return target


def _legacy_matches(local: dict[str, Any], original: dict[str, Any]) -> bool:
    """#106 serialized the default category and read the UTC clock twice."""
    kind = original["delivery_kind"]
    if (
        kind == "leaf_proof"
        or original["category"] != _DEFAULT_CATEGORY_BY_DELIVERY.get(kind)
        or local.get("category") not in KB_CATEGORIES
        or local.get("kind") != _KIND_BY_CATEGORY[local["category"]]
    ):
        return False
    if local.get("created_at") != original["created_at"]:
        fmt = "%Y-%m-%dT%H:%M:%SZ"
        try:
            times = [datetime.strptime(d["created_at"], fmt) for d in (original, local)]
        except (KeyError, TypeError, ValueError):
            return False
        if any(t.strftime(fmt) != d["created_at"] for t, d in zip(times, (original, local))):
            return False
        if (times[1] - times[0]).total_seconds() != 1:
            return False
    fixed = dict(local, **{k: original[k] for k in ("category", "kind", "created_at")})
    return _canonical_json_bytes(fixed) == _canonical_json_bytes(original)


def _check_draft_locked(
    path: Path,
    entry_id: str,
    delivery: dict[str, Any],
    author_id: str,
    version: int,
) -> dict[str, Any]:
    draft = _read(path)
    original = _bound_original(draft, entry_id, delivery, author_id, version)
    body = dict(draft)
    legacy = "_pm_draft_format" not in body
    if not legacy and body.pop("_pm_draft_format") != 2:
        raise ValueError("未知草稿格式")
    if body.get("verification_status") == "needs_revision":
        previous = body.pop("review", {})
        if (
            delivery.get("review_status") != "needs_revision"
            or previous.get("decision") != "needs_revision"
            or previous.get("reviewer_id") != delivery.get("reviewer_id")
        ):
            raise ValueError("草稿退修状态与 Host 不一致")
        body["verification_status"] = "unverified"
    if _canonical_json_bytes(body) != _canonical_json_bytes(original):
        if not legacy or not _legacy_matches(body, original):
            raise ValueError("草稿正文与待复核交付不一致")
        # Discard both legacy differences. Only the Host's body may be promoted.
        draft = dict(original, _pm_draft_format=2)
        _write(path, draft)
    return draft


def check_pm_draft(
    root: Path,
    entry_id: str,
    delivery: dict[str, Any],
    author_id: str,
    version: int,
) -> dict[str, Any]:
    with _entry_lock(root, entry_id):
        return _check_draft_locked(
            root / DRAFTS_DIRNAME / f"{entry_id}.json",
            entry_id,
            delivery,
            author_id,
            version,
        )


def _commit_review_locked(root: Path, entry_id: str, doc: dict[str, Any], draft: dict[str, Any]) -> Path:
    # Publish under the same lock as Git sync, after Lean and Host calls.
    with _cross_platform_lock(root / DRAFTS_DIRNAME / ".drafts.lock"):
        path = root / DRAFTS_DIRNAME / f"{entry_id}.json"
        if _canonical_json_bytes(_read(path)) != _canonical_json_bytes(draft):
            raise ValueError("复核期间草稿发生变化，拒绝晋级")
        doc["review"]["reviewed_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        if doc["trust_state"] == "draft":
            _write(path, doc)
            return path
        if doc["category"] not in KB_CATEGORIES or _existing_entry(root, entry_id) != path:
            raise ValueError("禁止覆盖已晋级的记录")
        target = root / doc["category"] / path.name
        # The promoted JSON itself is the durable recovery record. Both PM receipts
        # are saved atomically before removing the draft or attempting /knowledge.
        _write(target, doc)
        if _canonical_json_bytes(_read(path)) == _canonical_json_bytes(draft):
            path.unlink()
            sync_directory(path.parent)
        return target


def promote_draft_to_kb_v3(
    kb_v3_root: str | Path,
    entry_id: str,
    *,
    decision: str,
    reviewer_id: str,
    author_id: str,
    review_note: str = "",
    statement_false: bool = False,
    lean_receipt: dict[str, Any] | None = None,
    review_receipt: dict[str, Any] | None = None,
    expected_draft: dict[str, Any] | None = None,
    lean_artifact: tuple[str, bytes, str | Sequence[str]] | None = None,
    lean_command: list[str] | None = None,
) -> Path:
    """Offline custodian review. Recheck the bound file, never trust reviewer JSON."""
    root = Path(kb_v3_root)
    with _entry_lock(root, entry_id):
        draft = _read(root / DRAFTS_DIRNAME / f"{entry_id}.json")
        kernel = None
        if lean_artifact is not None:
            # Only M4's local custody path uses this option. PM drafts must go
            # through review_pm_handoff and the trusted Host L1 gate instead.
            path, raw, declaration = lean_artifact
            sha = hashlib.sha256(raw).hexdigest()
            if (
                "pm_delivery_receipt" in draft
                or draft["delivery_kind"] == "leaf_proof"
                or decision != "accepted"
                or path not in draft["artifact_paths"]
                or draft["artifact_hashes"].get(path) != sha
                or not path.endswith(".lean")
            ):
                raise ValueError("Lean artifact is not bound to this offline draft")
            target_stmt = draft.get("target_statement")
            if isinstance(target_stmt, str) and target_stmt.strip():
                result = verify_lean_source(
                    raw.decode("utf-8"), declaration=declaration,
                    expected_type=target_stmt, command=lean_command,
                )
                result.pop("command", None)
                kernel = dict(result, source_sha256=sha, source_path=path, target_statement=target_stmt)
                if not _is_valid_lean_verified_receipt(kernel) or result.get("expected_type") != target_stmt:
                    raise ValueError(f"Lean target verification failed: {result.get('reason') or 'target not matched'}")
        doc = _review_document(draft, decision, reviewer_id, author_id, review_note, statement_false, kernel)
        if review_receipt is not None:
            bound = draft.get("pm_delivery_receipt")
            if bound and any(review_receipt.get(k) != bound[k] for k in ("delivery_id", "version")):
                raise ValueError("复核回执与草稿交付版本不一致")
            doc["review"]["pm_review_receipt"] = review_receipt
        return _commit_review_locked(root, entry_id, doc, expected_draft if expected_draft is not None else draft)


def review_pm_handoff(
    pm: PMBridgeClient,
    root: Path,
    entry_id: str,
    *,
    project_id: str,
    delivery_id: str,
    version: int,
    decision: str,
    note: str,
    reviewer_id: str,
    author_id: str,
    statement_false: bool,
    sync_knowledge: bool,
    lean_command: list[str] | None,
    lean_guard: Callable[[], AbstractContextManager] | None = None,
    writer_lock: AbstractContextManager | None = None,
) -> dict[str, Any]:
    """Check, review and durably promote one entry. A failed sync can be replayed."""
    def read_inputs():
        delivery = pm.get_delivery(project_id, delivery_id)
        if delivery["project_id"] != project_id or delivery["delivery_id"] != delivery_id:
            raise ValueError("PM 交付请求与响应不一致")
        path = _existing_entry(root, entry_id)
        if path is None:
            raise FileNotFoundError(f"草稿不存在：{entry_id}")
        saved = _read(path) if path.parent.name != DRAFTS_DIRNAME else None
        if saved is not None:
            draft = _bound_original(saved, entry_id, delivery, author_id, version)
        else:
            draft = _check_draft_locked(path, entry_id, delivery, author_id, version)

        return delivery, draft, saved, path

    with ExitStack() as active:
        def check_leaf(delivery: dict[str, Any], saved: dict[str, Any] | None) -> dict[str, Any] | None:
            # A replay must reproduce the published state, never silently upgrade it.
            if decision != "accepted" or (saved is not None and saved["trust_state"] != "verified"):
                return None

            def guard() -> AbstractContextManager:
                # Start the budget only when verify_host_leaf actually needs Lean.
                # Keep the same deadline in scope until the commit has finished.
                if lean_guard is not None:
                    active.enter_context(lean_guard())
                return nullcontext()

            return verify_host_leaf(pm, delivery, command=lean_command, lean_guard=guard)

        before = None
        if writer_lock is not None and decision == "accepted":
            with _entry_lock(root, entry_id):
                before = read_inputs()
            kernel = check_leaf(before[0], before[2])

        # Match submit's lock order. Neither entry lock nor writer lock spans online Lean.
        if writer_lock is not None:
            active.enter_context(writer_lock)
        active.enter_context(_entry_lock(root, entry_id))
        check_online_lean()
        current = read_inputs()
        delivery, draft, saved, path = current
        if before is None:
            kernel = check_leaf(delivery, saved)
        elif current != before:
            raise ValueError("交付、版本或草稿在核验期间发生变化，拒绝复用核验结果")
        check_online_lean()
        doc = _review_document(draft, decision, reviewer_id, author_id, note, statement_false, kernel)
        if saved is not None:
            previous = saved["review"]
            if (
                any(
                    previous.get(k) != doc["review"][k]
                    for k in ("reviewer_id", "author_id", "decision", "note", "statement_false")
                )
                or delivery.get("review_status") != decision
                or delivery.get("reviewer_id") != reviewer_id
                or _canonical_json_bytes(dict(saved, review=None)) != _canonical_json_bytes(dict(doc, review=None))
                or path.parent.name != doc["category"]
            ):
                raise ValueError("晋级记录与本次复核不匹配")

        knowledge = None
        if sync_knowledge and doc["trust_state"] != "draft":
            entry = handoff_from_dict(doc, allow_trusted_state=True).to_pm_knowledge_entry(
                entry_id,
                category=doc["category"],
            )
            knowledge = pm.prepare_knowledge(project_id=project_id, **entry)

        # Host replay reauthenticates the reviewer and requires the same version,
        # decision and note. It never creates a second review event.
        check_online_lean()
        receipt = pm.review_delivery(
            project_id=project_id,
            delivery_id=delivery_id,
            version=version,
            decision=decision,
            note=note,
            reviewer_id=reviewer_id,
            author_id=author_id,
            statement_false=statement_false,
        )
        if (
            receipt.get("delivery_id") != delivery_id
            or receipt.get("version") != version
            or receipt.get("reviewer_id") != reviewer_id
            or receipt.get("review_status") != decision
        ):
            raise ValueError("PM 复核回执不匹配，拒绝晋级")
        if saved is not None:
            if saved["review"].get("pm_review_receipt") != receipt:
                raise ValueError("PM 重放回执与晋级记录不匹配")
        else:
            doc["review"]["pm_review_receipt"] = receipt
            check_online_lean()
            path = _commit_review_locked(root, entry_id, doc, draft)

    result = dict(receipt, promoted_path=str(path))
    if knowledge is not None:
        result["knowledge_receipt"] = pm.record_knowledge(project_id=project_id, **knowledge)
    return result


def handoff_from_dict(data: dict[str, Any], *, allow_trusted_state: bool = False) -> ResearchHandoff:
    """从字典反序列化 `ResearchHandoff` 并执行全部校验。

    安全默认：除非显式传入 `allow_trusted_state=True`（仅限可信晋级内部调用），
    一律忽略调用方自报的 `trust_state` / `verification_status`，强制降为 `draft` / `unverified`。
    """
    if not isinstance(data, dict):
        raise ValueError("交接单输入必须为 JSON 对象")
    if allow_trusted_state:
        trust_state = str(data.get("trust_state") or "draft")
        verification_status = str(data.get("verification_status") or "unverified")
    else:
        trust_state = "draft"
        verification_status = "unverified"
    return ResearchHandoff(
        goal=str(data.get("goal", "")),
        target_statement=data.get("target_statement"),
        findings=str(data.get("findings", "")),
        assumptions=list(data.get("assumptions") or []),
        evidence=list(data.get("evidence") or []),
        barriers=str(data.get("barriers", "")),
        next_steps=list(data.get("next_steps") or []),
        delivery_kind=str(data.get("delivery_kind") or "research_handoff"),
        conditionality=str(data.get("conditionality") or "conditional"),
        evidence_level=str(data.get("evidence_level") or "analytical"),
        title=str(data.get("title") or ""),
        depends_on=list(data.get("depends_on") or []),
        refutes=list(data.get("refutes") or []),
        supersedes=list(data.get("supersedes") or []),
        derived_from=list(data.get("derived_from") or []),
        tags=list(data.get("tags") or []),
        artifact_paths=list(data.get("artifact_paths") or []),
        artifact_hashes=dict(data.get("artifact_hashes") or {}),
        trust_state=trust_state,
        verification_status=verification_status,
        author_id=str(data.get("author_id") or ""),
        model_id=str(data.get("model_id") or ""),
        created_at=str(data.get("created_at") or ""),
        wall_clock_ms=data.get("wall_clock_ms"),
        tokens_used_by_task=data.get("tokens_used_by_task"),
        parent_ids=list(data.get("parent_ids") or []),
        extra=dict(data.get("extra") or {}),
        proof_body=data.get("proof_body", ""),
    )
