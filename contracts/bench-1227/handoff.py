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
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from client import PMBridgeClient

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
STANDARD_LEAN_AXIOMS = frozenset({"propext", "Classical.choice", "Quot.sound"})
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
        """首次生成时间戳，跨进程重试仅复用时间戳。其余字段仍由 outbox 逐项比对。"""
        if not self.created_at:
            prior = pm.load_outbox(project_id, work_id, request_id)
            if prior is not None:
                frozen = json.loads(prior["payload"]["content"])
                if not isinstance(frozen, dict) or not isinstance(frozen.get("created_at"), str):
                    raise ValueError("outbox 中的交付缺少原始时间戳")
                self.created_at = frozen["created_at"]
            else:
                self.created_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        text, cfg_sha, fp = self.to_pm_delivery_content(entry_id=entry_id, category=category)
        return pm.prepare_delivery(
            project_id=project_id, work_id=work_id, work_version=work_version, lease_epoch=lease_epoch,
            request_id=request_id, kind=self.delivery_kind, config_sha256=cfg_sha,
            evidence_level=self.evidence_level, content_text=text, input_fingerprint=fp,
        )

    def to_pm_knowledge_entry(self, entry_id: str, *, category: str | None = None) -> dict[str, Any]:
        """生成可直接提交到 ProofMesh `/api/v4/projects/{p}/knowledge` 的条目载荷。"""
        _validate_entry_id(entry_id)
        doc = self.to_dict(entry_id=entry_id, category=category)
        body_text = json.dumps(doc, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False)
        if len(body_text.encode("utf-8")) > MAX_DELIVERY_CONTENT_BYTES:
            raise ValueError("知识条目正文超过 64 KiB 上限")
        tags = list(dict.fromkeys([*doc["tags"], doc["conditionality"], doc["delivery_kind"]]))[:32]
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
        cat = category or _DEFAULT_CATEGORY_BY_DELIVERY[self.delivery_kind]
        if cat not in KB_CATEGORIES:
            raise ValueError(f"未知 kb/v3 分类：{cat!r}")
        # 草稿强制锁定 draft / unverified，防止 Agent 自授可信等级。
        doc = self.to_dict(entry_id=entry_id, category=cat)
        doc["trust_state"] = "draft"
        doc["verification_status"] = "unverified"
        if delivery_receipt is not None:
            doc["pm_delivery_receipt"] = delivery_receipt
        target = Path(kb_v3_root) / DRAFTS_DIRNAME / f"{entry_id}.json"
        raw = (json.dumps(doc, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False) + "\n").encode("utf-8")
        _atomic_write_bytes(target, raw)
        return target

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
        target = Path(kb_v3_root) / cat / f"{entry_id}.json"
        raw = (json.dumps(doc, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False) + "\n").encode("utf-8")
        _atomic_write_bytes(target, raw)
        return target


def _is_valid_lean_verified_receipt(lean_receipt: dict[str, Any] | None) -> bool:
    if not isinstance(lean_receipt, dict):
        return False
    if lean_receipt.get("status") != "kernel_checked":
        return False
    axioms = lean_receipt.get("axioms")
    if not isinstance(axioms, list):
        return False
    return all(isinstance(ax, str) and ax in STANDARD_LEAN_AXIOMS for ax in axioms)


def check_pm_draft(
    root: Path, entry_id: str, delivery: dict[str, Any], author_id: str, version: int,
) -> dict[str, Any]:
    """以 PM 原文与回执绑定本地草稿，防止 A 的复核被用于晋级 B。"""
    _validate_entry_id(entry_id)
    draft = json.loads((root / DRAFTS_DIRNAME / f"{entry_id}.json").read_text(encoding="utf-8"))
    receipt = draft.get("pm_delivery_receipt", {})
    keys = ("project_id", "work_id", "delivery_id", "version", "author_id", "content_sha256",
            "bench_id", "manifest_version", "request_id", "lease_epoch")
    if (
        not isinstance(receipt, dict)
        or delivery["author_id"] != author_id
        or delivery["version"] != version
        or receipt.get("work_version") != version
        or any(receipt.get(k) != delivery[k] for k in keys)
    ):
        raise ValueError("草稿交付回执与待复核交付不一致")
    original = json.loads(delivery["content"])
    if original.get("id") != entry_id or original.get("author_id") not in ("", author_id):
        raise ValueError("草稿编号或作者与待复核交付不一致")
    # 普通退修的幂等重放只允许已有的本地复核元数据不同。
    body = dict(draft)
    body.pop("pm_delivery_receipt")
    if body.pop("review", None) and body["verification_status"] == "needs_revision":
        body["verification_status"] = "unverified"
    if (
        _canonical_json_bytes(body) != _canonical_json_bytes(original)
        or hashlib.sha256(delivery["content"].encode("utf-8")).hexdigest() != receipt["content_sha256"]
    ):
        raise ValueError("草稿正文与待复核交付不一致")
    return draft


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
) -> Path:
    """将 `_drafts/<entry_id>.json` 经可信非作者复核晋级写入正式 `kb/v3/`（或保留草稿待退修）。

    - `reviewer_id == author_id` 一律拒绝；
    - `accepted` + 合法标准公理 Lean `kernel_checked` 回执 → `trust_state="verified"`；
    - `accepted`（无 Lean 内核回执） → `trust_state="reviewed"`；
    - `needs_revision` + `statement_false=True` → `trust_state="refuted"` 并落盘 `barriers/` 作避坑资料；
    - 普通 `needs_revision` → 留在 `_drafts/` 并记录退修意见，不进入正式 `kb/v3/`。
    """
    _validate_entry_id(entry_id)
    if reviewer_id == author_id:
        raise ValueError("禁止作者自审晋级（reviewer_id == author_id）")
    if decision not in ("accepted", "needs_revision"):
        raise ValueError(f"不支持的复核决定：{decision!r}")

    root = Path(kb_v3_root)
    draft_path = root / DRAFTS_DIRNAME / f"{entry_id}.json"
    if not draft_path.is_file():
        raise FileNotFoundError(f"草稿不存在：{draft_path}")

    doc = json.loads(draft_path.read_text(encoding="utf-8"))
    if expected_draft is not None and _canonical_json_bytes(doc) != _canonical_json_bytes(expected_draft):
        raise ValueError("复核期间草稿发生变化，拒绝晋级")
    review_meta: dict[str, Any] = {
        "reviewer_id": reviewer_id,
        "author_id": author_id,
        "decision": decision,
        "note": review_note,
        "statement_false": bool(statement_false),
        "reviewed_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    if review_receipt is not None:
        review_meta["pm_review_receipt"] = review_receipt
    if lean_receipt is not None:
        review_meta["lean_receipt"] = lean_receipt
    doc["review"] = review_meta

    if decision == "needs_revision" and not statement_false:
        doc["trust_state"] = "draft"
        doc["verification_status"] = "needs_revision"
        raw = (json.dumps(doc, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False) + "\n").encode("utf-8")
        _atomic_write_bytes(draft_path, raw)
        return draft_path

    if decision == "needs_revision" and statement_false:
        doc["trust_state"] = "refuted"
        doc["verification_status"] = "refuted"
        doc["conditionality"] = "refuted"
        doc["kind"] = "barrier"
        doc["category"] = "barriers"
        target = root / "barriers" / f"{entry_id}.json"
    else:
        cat = str(doc.get("category") or _DEFAULT_CATEGORY_BY_DELIVERY.get(str(doc.get("delivery_kind")), "handoffs"))
        if cat not in KB_CATEGORIES:
            cat = "handoffs"
        doc["category"] = cat
        doc["kind"] = _KIND_BY_CATEGORY[cat]
        if _is_valid_lean_verified_receipt(lean_receipt):
            doc["trust_state"] = "verified"
            doc["verification_status"] = "verified"
        else:
            doc["trust_state"] = "reviewed"
            doc["verification_status"] = "reviewed"
        target = root / cat / f"{entry_id}.json"

    raw = (json.dumps(doc, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False) + "\n").encode("utf-8")
    _atomic_write_bytes(target, raw)
    try:
        draft_path.unlink()
    except OSError:
        pass
    return target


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
