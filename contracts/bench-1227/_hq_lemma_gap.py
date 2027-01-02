"""HQ handling of individual lemma_gap observations, separate from review and risk decisions."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

from _blackboard_common import (
    VALID_CATEGORIES, VALID_REVIEW_DECISIONS, _atomic_write_json, _cross_platform_lock,
    _parse_iso, _review_placeholder, _safe_id, validate_review_evidence,
)


class ReceiptError(Exception):
    """Never suppress alerts or overwrite receipts when the local journal cannot be verified."""


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _local(path: Path) -> Path:
    if path.is_symlink() or path.resolve() != path:
        raise ReceiptError("invalid local path")
    return path


def _journal(store, eid: str) -> Path:
    # Drafts and these local moderation receipts are excluded from Git publication.
    return _local(store._drafts_dir() / "_hq_lemma_gaps" / f"{_safe_id(eid)}.json")


def _read_history(path: Path, eid: str) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    try:
        events = json.loads(path.read_bytes())
        if not isinstance(events, list) or not events:
            raise ReceiptError("invalid journal")
        previous = None
        states = {}
        for event in events:
            if (not isinstance(event, dict) or event.get("entry_id") != eid
                    or event.get("action") not in ("acknowledge", "reopen")
                    or not isinstance(event.get("event_id"), str) or not event["event_id"]
                    or (states.get(event["event_id"]) == "acknowledge") != (event["action"] == "reopen")
                    or event.get("previous") != previous
                    or event.get("receipt_id") != _digest({k: v for k, v in event.items() if k != "receipt_id"})):
                raise ReceiptError("invalid receipt chain")
            previous = event["receipt_id"]
            states[event["event_id"]] = event["action"]
        return events
    except (OSError, ValueError, TypeError, RecursionError) as exc:
        raise ReceiptError("unreadable journal") from exc


def _gaps(doc: dict[str, Any]) -> list[dict[str, Any]]:
    """A new review at the same second is still a distinct issue. Only this version counts."""
    reviews = doc.get("review_history") or []
    if not isinstance(reviews, list):
        raise ReceiptError("malformed review history")
    gaps = []
    subject = None
    for index, review in enumerate(reviews):
        if not isinstance(review, dict):
            raise ReceiptError("malformed review history item")
        if not review.get("lemma_gap"):
            continue
        try:
            for field in ("author_id", "reviewer_id"):
                if not isinstance(review.get(field), str) or _safe_id(review[field], field) != review[field]:
                    raise ReceiptError("invalid review identity")
            validate_review_evidence(review.get("model_id"), review.get("verification_method"),
                                     review.get("evidence_summary"))
        except ValueError as exc:
            raise ReceiptError("invalid review identity or evidence") from exc
        if (not isinstance(review["lemma_gap"], str) or _review_placeholder(review["lemma_gap"])
                or review.get("decision") not in VALID_REVIEW_DECISIONS or not _parse_iso(review.get("reviewed_at"))
                or review.get("reviewer_id") == doc.get("author_id")
                or review.get("author_id") != doc.get("author_id")):
            raise ReceiptError("unbound lemma_gap")
        if subject is None:
            # Ignore soft leases and additional review records. Substantive changes invalidate prior receipts.
            subject = _digest({k: v for k, v in doc.items() if k not in {
                "review", "review_history", "under_review_by", "review_claimed_at",
                "review_lease_expires_at", "review_claim_note", "hq_reason", "needs_hq_review",
            }})
        gaps.append({
            "event_id": _digest([subject, index, review]),
            "review_index": index, "reviewer_id": review["reviewer_id"], "reviewed_at": review["reviewed_at"],
            "decision": review.get("decision"), "lemma_gap": review["lemma_gap"],
        })
    return gaps


def _states(history: list[dict[str, Any]]) -> dict[str, str]:
    return {r["event_id"]: r["action"] for r in history}


def alert_status(store, doc: dict[str, Any]) -> dict[str, Any]:
    """Effective queue state only. Never change the stored card, review, lease or risk score."""
    reason = doc.get("hq_reason")
    extra_reason = reason if reason != "lemma_gap" else None
    try:
        if not extra_reason and any(isinstance(r, dict) and r.get("counterexample_ref")
                                    for r in (doc.get("review_history") or [])):
            extra_reason = "counterexample_ref"
        gaps = _gaps(doc)
        if not gaps and reason != "lemma_gap":
            return {"hq_reason": extra_reason, "needs_hq_review": bool(extra_reason or doc.get("needs_hq_review"))}
        if not gaps:
            raise ReceiptError("missing review history")
        eid = _safe_id(doc.get("entry_id") or doc.get("id"))
        states = _states(_read_history(_journal(store, eid), eid))
        pending = [g["event_id"] for g in gaps if states.get(g["event_id"]) != "acknowledge"]
        count = len(gaps) - len(pending)
    except (OSError, KeyError, ValueError, TypeError, ReceiptError, RecursionError):
        # A missing/invalid binding is visible, never treated as a completed disposition.
        pending, count = [None], 0
    return {
        "hq_reason": extra_reason or ("lemma_gap" if pending else None),
        "needs_hq_review": bool(extra_reason or pending),
        "pending_lemma_gap_ids": pending,
        "acknowledged_lemma_gap_count": count,
    }


def _read_subject(store, eid: str) -> tuple[dict[str, Any], str]:
    paths = [store._drafts_dir() / f"{eid}.json"]
    paths.extend(store._kb_v3_dir() / cat / f"{eid}.json" for cat in VALID_CATEGORIES)
    matches = [_local(p) for p in paths if p.is_file()]
    if not matches:
        raise FileNotFoundError("entry no longer present")
    if len(matches) != 1:
        raise RuntimeError("ambiguous entry")
    raw = matches[0].read_bytes()
    doc = json.loads(raw)
    if (not isinstance(doc, dict) or doc.get("entry_id") != eid or doc.get("id", eid) != eid
            or not doc.get("author_id")
            or (matches[0] == paths[0]) != (doc.get("trust_state") == "draft")):
        raise RuntimeError("entry identity changed")
    return doc, hashlib.sha256(raw).hexdigest()


def manage_lemma_gap(store, identity: dict[str, Any], body: dict[str, Any]) -> dict[str, Any]:
    """Inspect before committing one evidence-bound disposition. Only the gateway supplies identity."""
    if identity.get("scope") != "full" or identity.get("can_curate") is not True:
        raise PermissionError("需要完整 HQ 权限")
    actor = _safe_id(identity.get("agent_id"), "actor_id")
    action = body.get("action")
    if action not in ("inspect", "history", "acknowledge", "reopen") or not isinstance(body.get("entry_id"), str):
        raise ValueError("action 或 entry_id 无效")
    required = {"action", "entry_id"}
    if action in ("acknowledge", "reopen"):
        required.update(("event_id", "binding", "note"))
    if action == "acknowledge":
        required.add("disposition")
    if set(body) != required or not all(isinstance(v, str) for v in body.values()):
        raise ValueError("请按动作逐项填写所需字段，不接受批量操作或自报身份")
    eid = _safe_id(body["entry_id"], "entry_id")
    with _cross_platform_lock(_local(store._drafts_dir() / ".drafts.lock")):
        path = _journal(store, eid)
        history = _read_history(path, eid)
        if action == "history":
            return {"ok": True, "entry_id": eid, "history": history}
        doc, revision = _read_subject(store, eid)
        states = _states(history)
        previous = history[-1]["receipt_id"] if history else None
        gaps = _gaps(doc)
        for gap in gaps:
            key = gap["event_id"]
            gap["pending"] = states.get(key) != "acknowledge"
            gap["binding"] = _digest([actor, eid, key, revision, previous])
        status = doc.get("verification_status")
        source = {k: doc.get(k) for k in (
            "author_id", "trust_state", "bounty_id", "bounty_revision", "claim_generation", "revises",
        )}
        if action == "inspect":
            return {"ok": True, "entry_id": eid, "verification_status": status, "gaps": gaps,
                    "source": source, "revision_sha256": revision,
                    "hq_alert_status": alert_status(store, doc)}
        if actor == doc.get("author_id"):
            raise PermissionError("原作者不得处置本人稿件的审稿异议")
        gap = next((g for g in gaps if g["event_id"] == body["event_id"]), None)
        if gap is None or body["binding"] != gap["binding"] or gap["pending"] != (action == "acknowledge"):
            raise RuntimeError("稿件、异议或处置状态已变，请重新 inspect")
        note = body["note"].strip()
        if (not 12 <= len(note) <= 1200 or _review_placeholder(note)
                or all(_review_placeholder(part) for part in re.findall(r"[^\W_]+", note))):
            raise ValueError("须填写 12–1200 字的核实依据或重开理由")
        if action == "acknowledge":
            if status == "needs_revision" and doc.get("trust_state") == "draft":
                updated = _parse_iso(doc.get("updated_at") or doc.get("submitted_at"))
                reviewed = _parse_iso(doc["review_history"][-1].get("reviewed_at"))
                if (gap["decision"] != "needs_revision" or not updated or not reviewed
                        or updated > reviewed):
                    raise RuntimeError("稿件已更新或原意见不属于退修，须重新核查")
                allowed = ("awaiting_author_revision",)
            elif status in ("reviewed", "verified") and doc.get("trust_state") == status:
                allowed = ("metadata_only", "addressed") if gap["decision"] == "accepted" else ("addressed",)
            else:
                raise RuntimeError("当前状态须继续复核")
            if body["disposition"] not in allowed:
                raise ValueError(f"当前状态允许的处置为 {allowed}")
        event = {k: gap[k] for k in ("event_id", "review_index", "reviewer_id", "reviewed_at", "decision", "lemma_gap")}
        event.update(entry_id=eid, actor_id=actor, action=action, disposition=body.get("disposition"),
                     note=note, at=store._now_iso(), verification_status=status,
                     revision_sha256=revision, source=source, previous=previous)
        event["receipt_id"] = _digest(event)
        _local(path.with_suffix(".json.tmp"))
        _atomic_write_json(path, [*history, event])
        return {"ok": True, "entry_id": eid, "receipt": event,
                "verification_status": status, "hq_alert_status": alert_status(store, doc)}
