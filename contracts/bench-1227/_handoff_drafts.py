"""Draft storage primitives, Host receipt binding and review decisions."""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

from client import file_lock, sync_directory
from _handoff_payload import (
    DRAFTS_DIRNAME, HANDOFF_SCHEMA, KB_CATEGORIES, STANDARD_LEAN_AXIOMS,
    _KIND_BY_CATEGORY, _canonical_json_bytes, _validate_entry_id,
)


def _atomic_write_bytes(path: Path, data: bytes, *, before_replace: Callable[[], None] | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".kbv3-", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        if before_replace is not None:
            before_replace()
        os.replace(tmp, path)
        sync_directory(path.parent)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _entry_lock(root: Path, entry_id: str):
    _validate_entry_id(entry_id)
    return file_lock(root / DRAFTS_DIRNAME / "_locks" / f"{entry_id}.lock")


def _read(path: Path) -> dict[str, Any]:
    return json.loads(path.read_bytes())


def _existing_entry(root: Path, entry_id: str) -> Path | None:
    # A published record also handles a crash between publication and draft removal.
    for category in (*KB_CATEGORIES, DRAFTS_DIRNAME):
        path = root / category / f"{entry_id}.json"
        if path.is_file():
            return path
    return None


def _check_owner(previous: dict[str, Any], receipt: dict[str, Any]) -> None:
    keys = ("project_id", "delivery_id", "version", "content_sha256")
    if any(not previous.get(k) or previous[k] != receipt.get(k) for k in keys):
        raise ValueError("entry_id 已绑定其他交付")


def _bound_original(
    doc: dict[str, Any],
    entry_id: str,
    delivery: dict[str, Any],
    author_id: str,
    version: int,
) -> dict[str, Any]:
    """Reconstruct the original from the exact Host bytes, never from local edits."""
    receipt = doc.get("pm_delivery_receipt", {})
    keys = (
        "project_id",
        "work_id",
        "delivery_id",
        "version",
        "author_id",
        "content_sha256",
        "bench_id",
        "manifest_version",
        "request_id",
        "lease_epoch",
    )
    expected = {k: delivery[k] for k in keys}
    expected["work_version"] = version
    if (
        delivery["author_id"] != author_id
        or delivery["version"] != version
        or _canonical_json_bytes(receipt) != _canonical_json_bytes(expected)
        or hashlib.sha256(delivery["content"].encode("utf-8")).hexdigest() != delivery["content_sha256"]
    ):
        raise ValueError("草稿交付回执与待复核交付不一致")
    original = json.loads(delivery["content"])
    if (
        original.get("schema") != HANDOFF_SCHEMA
        or original.get("id") != entry_id
        or original.get("author_id") not in ("", author_id)
        or original.get("trust_state") != "draft"
        or original.get("verification_status") != "unverified"
        or original.get("category") not in KB_CATEGORIES
        or original.get("kind") != _KIND_BY_CATEGORY[original["category"]]
    ):
        raise ValueError("草稿编号、类别、状态或作者与待复核交付不一致")
    return dict(original, pm_delivery_receipt=receipt)


def _is_valid_lean_verified_receipt(receipt: Any, *, host_bound: bool = False) -> bool:
    """Structural check for the corpus auditor. Never authorize caller-supplied JSON."""
    return (
        isinstance(receipt, dict)
        and (host_bound or receipt.get("target_matched") is True)
        and receipt.get("status") == "kernel_checked"
        and receipt.get("exit_code") == 0
        and isinstance(receipt.get("axioms"), list)
        and all(isinstance(ax, str) and ax in STANDARD_LEAN_AXIOMS for ax in receipt["axioms"])
        and isinstance(receipt.get("source_sha256"), str)
        and re.fullmatch("[0-9a-f]{64}", receipt["source_sha256"]) is not None
        and isinstance(receipt.get("declaration"), str)
        and bool(receipt["declaration"].strip())
    )


def _review_document(
    draft: dict[str, Any],
    decision: str,
    reviewer_id: str,
    author_id: str,
    note: str,
    statement_false: bool,
    kernel: dict[str, Any] | None,
) -> dict[str, Any]:
    if not reviewer_id or not author_id or reviewer_id == author_id:
        raise ValueError("禁止作者自审晋级（reviewer_id == author_id）")
    if (
        draft.get("author_id") not in ("", author_id)
        or draft.get("pm_delivery_receipt", {}).get("author_id", author_id) != author_id
    ):
        raise ValueError("复核作者与草稿不匹配")
    if decision not in ("accepted", "needs_revision") or type(statement_false) is not bool:
        raise ValueError("非法复核决定或 statement_false 标志")
    if statement_false and decision != "needs_revision":
        raise ValueError("statement_false 必须配合 needs_revision")
    doc = dict(draft)
    review = {
        "reviewer_id": reviewer_id,
        "author_id": author_id,
        "decision": decision,
        "note": note,
        "statement_false": statement_false,
    }
    doc["review"] = review
    # Host leaf verification binds its own work specification, independent of offline targets.
    host_bound = "pm_delivery_receipt" in draft
    target = draft.get("target_statement")
    if decision == "needs_revision" and not statement_false:
        doc.update(trust_state="draft", verification_status="needs_revision")
        return doc
    doc.pop("_pm_draft_format", None)
    if decision == "needs_revision":
        doc.update(conditionality="refuted", kind="barrier", category="barriers")
        state = "refuted"
    elif _is_valid_lean_verified_receipt(kernel, host_bound=host_bound) and (
        host_bound or (isinstance(target, str) and target.strip() and kernel.get("expected_type") == target)
    ):
        review["lean_receipt"] = kernel
        state = "verified"
    else:
        state = "reviewed"
    doc.update(trust_state=state, verification_status=state)
    return doc
