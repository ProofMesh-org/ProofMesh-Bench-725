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
from collections.abc import Sequence
from typing import Any

_BRIDGE = str(Path(__file__).resolve().parents[1] / "pm-bridge")
if _BRIDGE not in sys.path:
    sys.path.insert(0, _BRIDGE)

from client import PMBridgeClient, file_lock, sync_directory
from local_contract import AXIOMS

if __package__:
    from .verifier import verify_host_leaf, verify_lean_source
else:
    from verifier import verify_host_leaf, verify_lean_source

STANDARD_LEAN_AXIOMS = frozenset(AXIOMS)
HANDOFF_SCHEMA = "proofmesh/research-handoff/v3"
MAX_DELIVERY_CONTENT_BYTES = 65_536
ENTRY_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}\Z")

DELIVERY_KINDS = (
    "research_handoff",
    "barrier_report",
    "reusable_tool",
    "formal_certificate",
    "leaf_proof",
)

CONDITIONALITY_VALUES = (
    "unconditional",
    "conditional",
    "finite_numeric",
    "counterexample",
    "refuted",
)

# 四态可信度模型：Agent 提交一律强制为 draft，仅独立复核/内核核验可晋级。
TRUST_STATES = (
    "draft",
    "reviewed",
    "verified",
    "refuted",
)
DRAFTS_DIRNAME = "_drafts"

KB_CATEGORIES = (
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

_DEFAULT_CATEGORY_BY_DELIVERY = {
    "research_handoff": "handoffs",
    "barrier_report": "barriers",
    "reusable_tool": "tools",
    "formal_certificate": "lemmas",
    "leaf_proof": "lemmas",
}

_KIND_BY_CATEGORY = {
    "problems": "problem",
    "routes": "route",
    "lemmas": "lemma",
    "conjectures": "conjecture",
    "barriers": "barrier",
    "counterexamples": "counterexample",
    "experiments": "experiment",
    "tools": "tool",
    "references": "reference",
    "handoffs": "handoff",
}

# 允许在 unconditional 声明中出现的“明确无前提”占位表述。
_NO_ASSUMPTION_MARKERS = frozenset(
    {
        "",
        "none",
        "无",
        "无未证前提",
        "no unproved assumptions",
        "unconditional",
        "仅依赖 lean 标准公理",
    }
)


def _canonical_json_bytes(obj: Any) -> bytes:
    return (
        json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
        .encode("utf-8")
    )


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65_536), b""):
            h.update(chunk)
    return h.hexdigest()


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".kbv3-", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        sync_directory(path.parent)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _validate_entry_id(entry_id: str) -> None:
    if not isinstance(entry_id, str) or not ENTRY_ID_RE.match(entry_id) or ".." in entry_id:
        raise ValueError(f"非法 entry_id：{entry_id!r}")


def _has_substantive_assumptions(assumptions: list[str]) -> list[str]:
    return [a.strip() for a in assumptions if isinstance(a, str) and a.strip().lower() not in _NO_ASSUMPTION_MARKERS]


@dataclass
class ResearchHandoff:
    """面向多 Agent 接力的 6 字段研究交接单。"""

    # 6 个核心必填字段
    goal: str
    findings: str
    assumptions: list[str]
    evidence: list[str]
    barriers: str
    next_steps: list[str]

    # 结构化分类与图谱边
    delivery_kind: str = "research_handoff"
    conditionality: str = "conditional"
    evidence_level: str = "analytical"
    title: str = ""
    depends_on: list[str] = field(default_factory=list)
    refutes: list[str] = field(default_factory=list)
    supersedes: list[str] = field(default_factory=list)
    derived_from: list[str] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)
    artifact_paths: list[str] = field(default_factory=list)
    artifact_hashes: dict[str, str] = field(default_factory=dict)
    trust_state: str = "draft"
    verification_status: str = "unverified"
    author_id: str = ""
    model_id: str = ""
    created_at: str = ""
    wall_clock_ms: int | None = None
    tokens_used_by_task: int | None = None
    parent_ids: list[str] = field(default_factory=list)
    extra: dict[str, Any] = field(default_factory=dict)
    proof_body: str = ""

    def __post_init__(self) -> None:
        self.validate()

    def validate(self) -> None:
        """执行契约完整性与条件/无条件防混标校验。"""
        if not isinstance(self.goal, str) or not self.goal.strip():
            raise ValueError("goal 不能为空")
        if not isinstance(self.findings, str) or not self.findings.strip():
            raise ValueError("findings 不能为空")
        if not isinstance(self.barriers, str) or not self.barriers.strip():
            raise ValueError("barriers 不能为空（若无障碍请明确写明当前终止原因）")
        if not isinstance(self.assumptions, list) or not all(isinstance(x, str) for x in self.assumptions):
            raise ValueError("assumptions 必须为字符串列表")
        if not isinstance(self.evidence, list) or not self.evidence or not all(isinstance(x, str) and x.strip() for x in self.evidence):
            raise ValueError("evidence 必须为非空字符串列表")
        if not isinstance(self.next_steps, list) or not self.next_steps or not all(isinstance(x, str) and x.strip() for x in self.next_steps):
            raise ValueError("next_steps 必须为非空字符串列表")
        if self.delivery_kind not in DELIVERY_KINDS:
            raise ValueError(f"不支持的 delivery_kind：{self.delivery_kind!r}，允许 {DELIVERY_KINDS}")
        if self.delivery_kind == "leaf_proof" and (not isinstance(self.proof_body, str) or not self.proof_body.strip()):
            raise ValueError("lean4-proof 的 leaf_proof 交付必须包含非空 proof_body")
        if self.conditionality not in CONDITIONALITY_VALUES:
            raise ValueError(f"不支持的 conditionality：{self.conditionality!r}，允许 {CONDITIONALITY_VALUES}")
        if self.trust_state not in TRUST_STATES:
            raise ValueError(f"不支持的 trust_state：{self.trust_state!r}，允许 {TRUST_STATES}")
        if self.conditionality == "unconditional":
            substantive = _has_substantive_assumptions(self.assumptions)
            if substantive:
                raise ValueError(
                    f"conditionality='unconditional' 时严禁包含未证前提：{substantive!r}"
                )
        if not isinstance(self.evidence_level, str) or not self.evidence_level.strip():
            raise ValueError("evidence_level 不能为空")

    def compute_artifact_hashes(self, base_dir: Path | None = None) -> dict[str, str]:
        """计算并记录 `artifact_paths` 对应文件的 SHA-256 清单。"""
        hashes: dict[str, str] = dict(self.artifact_hashes)
        for raw_path in self.artifact_paths:
            p = Path(raw_path)
            resolved = (base_dir / p) if (base_dir is not None and not p.is_absolute()) else p
            if not resolved.is_file():
                raise FileNotFoundError(f"交接单引用的工件不存在：{resolved}")
            hashes[raw_path.replace("\\", "/")] = _sha256_file(resolved)
        self.artifact_hashes = hashes
        return hashes

    def to_dict(self, *, entry_id: str | None = None, category: str | None = None) -> dict[str, Any]:
        """序列化为规范化字典（同时供 PM 交付与 `kb/v3/` 落盘使用）。"""
        self.validate()
        cat = category or _DEFAULT_CATEGORY_BY_DELIVERY[self.delivery_kind]
        if cat not in KB_CATEGORIES:
            raise ValueError(f"未知 kb/v3 分类：{cat!r}")
        title = self.title.strip() or self.goal.strip().splitlines()[0][:120]
        created = self.created_at or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        doc: dict[str, Any] = {
            "schema": HANDOFF_SCHEMA,
            "kind": _KIND_BY_CATEGORY[cat],
            "category": cat,
            "delivery_kind": self.delivery_kind,
            "title": title,
            "goal": self.goal.strip(),
            "findings": self.findings.strip(),
            "assumptions": [a.strip() for a in self.assumptions if a.strip()],
            "evidence": [e.strip() for e in self.evidence if e.strip()],
            "barriers": self.barriers.strip(),
            "next_steps": [s.strip() for s in self.next_steps if s.strip()],
            "conditionality": self.conditionality,
            "evidence_level": self.evidence_level.strip(),
            "trust_state": self.trust_state,
            "verification_status": self.verification_status,
            "depends_on": list(dict.fromkeys(self.depends_on)),
            "refutes": list(dict.fromkeys(self.refutes)),
            "supersedes": list(dict.fromkeys(self.supersedes)),
            "derived_from": list(dict.fromkeys(self.derived_from)),
            "tags": list(dict.fromkeys(t.strip() for t in self.tags if t.strip())),
            "artifact_paths": [p.replace("\\", "/") for p in self.artifact_paths],
            "artifact_hashes": dict(sorted(self.artifact_hashes.items())),
            "parent_ids": list(dict.fromkeys(self.parent_ids)),
            "author_id": self.author_id,
            "model_id": self.model_id,
            "created_at": created,
            "wall_clock_ms": self.wall_clock_ms,
            "tokens_used_by_task": self.tokens_used_by_task,
        }
        if entry_id is not None:
            _validate_entry_id(entry_id)
            doc["id"] = entry_id
        if self.extra:
            doc["extra"] = self.extra
        if self.delivery_kind == "leaf_proof":
            # Host 从正文顶层读取证明体，命题与 import 白名单由工单 spec 锁定。
            doc["proof_body"] = self.proof_body
        return doc

    def to_pm_delivery_content(
        self, *, entry_id: str | None = None, category: str | None = None
    ) -> tuple[str, str, str]:
        """生成 ProofMesh 交付正文（UTF-8 LF JSON，<=64 KiB）及摘要。

        返回 `(content_text, config_sha256, input_fingerprint)`。
        """
        if not self.created_at:
            self.created_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        doc = self.to_dict(entry_id=entry_id, category=category)
        text = json.dumps(doc, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False) + "\n"
        raw = text.encode("utf-8")
        if len(raw) > MAX_DELIVERY_CONTENT_BYTES:
            raise ValueError(
                f"交接单 JSON 字节数 {len(raw)} 超过 ProofMesh 64 KiB 上限（{MAX_DELIVERY_CONTENT_BYTES}）"
            )
        cfg_sha = hashlib.sha256(_canonical_json_bytes(doc)).hexdigest()
        return text, cfg_sha, f"sha256:{cfg_sha}"

    def prepare_pm_delivery(
        self,
        pm: PMBridgeClient,
        *,
        project_id: str,
        work_id: str,
        work_version: int,
        lease_epoch: int,
        request_id: str,
        entry_id: str,
        category: str | None = None,
    ) -> dict[str, Any]:
        """在 outbox 的请求键锁内冻结时间戳，重试时按原始交付内容逐项比对。"""

        def encode(prior: dict[str, Any] | None) -> tuple[str, str, str]:
            selected = category
            if prior is not None:
                frozen = json.loads(prior["payload"]["content"])
                if not isinstance(frozen, dict) or not isinstance(frozen.get("created_at"), str):
                    raise ValueError("outbox 中的交付缺少原始时间戳")
                if not self.created_at:
                    self.created_at = frozen["created_at"]
                # #106 applied category overrides only when saving locally. Preserve
                # the frozen wire bytes on replay. New outboxes bind the category.
                if (
                    not prior.get("generated_content")
                    and category in KB_CATEGORIES
                    and self.delivery_kind != "leaf_proof"
                    and frozen.get("category") == _DEFAULT_CATEGORY_BY_DELIVERY[self.delivery_kind]
                ):
                    selected = frozen["category"]
            return self.to_pm_delivery_content(entry_id=entry_id, category=selected)

        return pm.prepare_delivery(
            project_id=project_id,
            work_id=work_id,
            work_version=work_version,
            lease_epoch=lease_epoch,
            request_id=request_id,
            kind=self.delivery_kind,
            evidence_level=self.evidence_level,
            encode=encode,
        )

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

    def to_pm_knowledge_entry(self, entry_id: str, *, category: str | None = None) -> dict[str, Any]:
        """生成可直接提交到 ProofMesh `/api/v4/projects/{p}/knowledge` 的条目载荷。"""
        _validate_entry_id(entry_id)
        doc = self.to_dict(entry_id=entry_id, category=category)
        body_text = json.dumps(doc, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False)
        if len(body_text.encode("utf-8")) > MAX_DELIVERY_CONTENT_BYTES:
            raise ValueError("知识条目正文超过 64 KiB 上限")
        tags = list(dict.fromkeys([*doc["tags"], doc["conditionality"], doc["delivery_kind"]]))
        metadata = {
            "schema": HANDOFF_SCHEMA,
            "conditionality": doc["conditionality"],
            "delivery_kind": doc["delivery_kind"],
            "evidence_level": doc["evidence_level"],
            "trust_state": doc["trust_state"],
            "verification_status": doc["verification_status"],
            "depends_on": doc["depends_on"],
            "refutes": doc["refutes"],
            "supersedes": doc["supersedes"],
            "derived_from": doc["derived_from"],
            "artifact_hashes": doc["artifact_hashes"],
        }
        return {
            "entry_id": entry_id,
            "kind": doc["kind"],
            "title": doc["title"][:200],
            "content": body_text,
            "tags": tags,
            "metadata": metadata,
        }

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
        with _entry_lock(root, entry_id):
            prior = _existing_entry(root, entry_id)
            if prior and (prior.parent.name == DRAFTS_DIRNAME or "pm_delivery_receipt" in _read(prior)):
                raise ValueError("禁止覆盖已有草稿或 PM 晋级记录")
            target = root / cat / f"{entry_id}.json"
            _write(target, doc)
            return target


def _entry_lock(root: Path, entry_id: str):
    _validate_entry_id(entry_id)
    return file_lock(root / DRAFTS_DIRNAME / "_locks" / f"{entry_id}.lock")


def _read(path: Path) -> dict[str, Any]:
    return json.loads(path.read_bytes())


def _write(path: Path, doc: dict[str, Any]) -> None:
    data = json.dumps(doc, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False) + "\n"
    _atomic_write_bytes(path, data.encode("utf-8"))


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


def _save_draft_locked(root: Path, doc: dict[str, Any], receipt: dict[str, Any] | None) -> Path:
    target = root / DRAFTS_DIRNAME / f"{doc['id']}.json"
    draft = dict(doc, trust_state="draft", verification_status="unverified", _pm_draft_format=2)
    if receipt is not None:
        if receipt.get("dry_run"):
            raise ValueError("禁止保存 dry-run 回执")
        draft["pm_delivery_receipt"] = receipt
    _write(target, draft)
    return target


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


def _is_valid_lean_verified_receipt(receipt: Any) -> bool:
    """Structural check for the corpus auditor. Never authorize caller-supplied JSON."""
    return (
        isinstance(receipt, dict)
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
    if decision == "needs_revision" and not statement_false:
        doc.update(trust_state="draft", verification_status="needs_revision")
        return doc
    doc.pop("_pm_draft_format", None)
    if decision == "needs_revision":
        doc.update(conditionality="refuted", kind="barrier", category="barriers")
        state = "refuted"
    elif _is_valid_lean_verified_receipt(kernel):
        review["lean_receipt"] = kernel
        state = "verified"
    else:
        state = "reviewed"
    doc.update(trust_state=state, verification_status=state)
    return doc


def _commit_review_locked(root: Path, entry_id: str, doc: dict[str, Any], draft: dict[str, Any]) -> Path:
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
            result = verify_lean_source(raw.decode("utf-8"), declaration=declaration, command=lean_command)
            result.pop("command", None)
            kernel = dict(result, source_sha256=sha, source_path=path)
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
) -> dict[str, Any]:
    """Check, review and durably promote one entry. A failed sync can be replayed."""
    with _entry_lock(root, entry_id):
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

        # A replay must reproduce the published state, never silently upgrade it.
        kernel = None
        if decision == "accepted" and (saved is None or saved["trust_state"] == "verified"):
            kernel = verify_host_leaf(pm, delivery, command=lean_command)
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
