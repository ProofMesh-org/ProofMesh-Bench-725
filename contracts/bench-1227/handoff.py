#!/usr/bin/env python3
"""1227 研究台（V3.0）6 字段极简研究交接单与 `kb/v3/` 落盘契约。

仅依赖 Python 3.11+ 标准库。强制隔离条件定理与无条件定理，
严禁在声明 `unconditional` 时携带未证前提。
"""

from __future__ import annotations

import codecs
import graphlib
import hashlib
import json
import os
import re
import stat
import tempfile
import unicodedata
from dataclasses import dataclass, field, fields
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

HANDOFF_SCHEMA = "proofmesh/research-handoff/v3"
MAX_DELIVERY_CONTENT_BYTES = 65_536
ENTRY_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}\Z")

DELIVERY_KINDS = (
    "research_handoff",
    "barrier_report",
    "reusable_tool",
    "formal_certificate",
)

CONDITIONALITY_VALUES = (
    "unconditional",
    "conditional",
    "finite_numeric",
    "counterexample",
    "refuted",
)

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


# 以 kb/snapshots/openai-math.json 的两个模块树为边界，覆盖路径及 Lean 导入。
_FORBIDDEN = re.compile(
    r"(?<![a-z0-9])atg(?![a-z0-9])|(?:famil(?:y|ies)|openai[ /_-]math|题族)"
    r"[\W_]{0,24}38[2-6](?!\d)|(?<!\d)38[2-6][-–]\d+\b"
    r"|openai-math-effective-abc|front2[./\\-]+tensor[_-]sandbox"
    r"|(?<![a-z0-9_])oai[./\\]+numbertheory[./\\]+(?:abc|extendedriemannhypothesis)(?![a-z0-9_'])",
    re.IGNORECASE,
)


def _check_source(text: str) -> None:
    normalized = unicodedata.normalize("NFKC", text).replace("«", "").replace("»", "")
    if _FORBIDDEN.search(normalized):
        raise ValueError("交接单或工件含禁用来源")


def _parts(name: str) -> list[str]:
    if not isinstance(name, str) or re.search(r"[\\:\x00-\x1f]", name):
        raise ValueError("工件路径必须是使用 / 的相对路径")
    parts = name.split("/")
    if any(part in ("", ".", "..", ".git") for part in parts):
        raise ValueError("非法工件路径")
    return parts


def _reject_links(path: Path) -> None:
    for part in (*reversed(path.parents), path):
        if part.is_symlink() or (hasattr(part, "is_junction") and part.is_junction()):
            raise ValueError(f"拒绝链接：{part}")


def _open_regular(root: Path, name: str):
    parts = _parts(name)
    path = root.joinpath(*parts)
    _reject_links(path)
    if os.open in os.supports_dir_fd and hasattr(os, "O_NOFOLLOW"):
        # 逐段固定目录描述符，避免检查后被换成链接。
        flags = os.O_RDONLY | os.O_NOFOLLOW
        parent = os.open(root, flags | os.O_DIRECTORY)
        try:
            for part in parts[:-1]:
                child = os.open(part, flags | os.O_DIRECTORY, dir_fd=parent)
                os.close(parent)
                parent = child
            fd = os.open(parts[-1], flags | os.O_NONBLOCK, dir_fd=parent)
        finally:
            os.close(parent)
    else:
        if not path.resolve(strict=True).is_relative_to(root.resolve(strict=True)):
            raise ValueError("工件路径越界")
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0))
    meta = os.fstat(fd)
    if not stat.S_ISREG(meta.st_mode) or meta.st_nlink != 1:
        os.close(fd)
        raise ValueError("仅允许普通单链接文件")
    return os.fdopen(fd, "rb")


def _artifact_digest(root: Path, name: str) -> str:
    digest = hashlib.sha256()
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    tail = ""
    with _open_regular(root, name) as stream:
        for chunk in iter(lambda: stream.read(65536), b""):
            digest.update(chunk)
            text = tail + decoder.decode(chunk)
            _check_source(text)
            tail = text[-128:]
    return digest.hexdigest()


def _check_parents(root: Path, doc: dict[str, Any]) -> None:
    graph = graphlib.TopologicalSorter()
    graph.add(doc["id"], *doc["parent_ids"])
    seen = {doc["id"]}
    pending = list(doc["parent_ids"])
    while pending:
        key = pending.pop()
        if key in seen:
            continue
        seen.add(key)
        _validate_entry_id(key)
        matches = [f"{cat}/{key}.json" for cat in KB_CATEGORIES if (root / cat / f"{key}.json").exists()]
        if len(matches) != 1:
            raise ValueError(f"父项缺失或不唯一：{key}")
        with _open_regular(root, matches[0]) as stream:
            parent = json.load(stream)
        if not isinstance(parent, dict) or parent.get("id") != key:
            raise ValueError(f"父项标识不匹配：{key}")
        _check_source(json.dumps(parent, ensure_ascii=False))
        parents = parent.get("parent_ids", [])
        if not isinstance(parents, list) or not all(isinstance(p, str) for p in parents):
            raise ValueError("非法父项列表")
        if doc["conditionality"] == "unconditional" and (
            parent.get("conditionality") != "unconditional"
            or parent.get("verification_status") != "verified"
            or parent.get("kind") in ("barrier", "counterexample", "conjecture")
            or parent.get("status") in ("conditional", "unverified", "refuted", "counterexample", "retracted")
            or parent.get("dependency_tier", "unconditional") != "unconditional"
            or parent.get("has_sorry") or parent.get("assumptions")
        ):
            raise ValueError(f"无条件交接单不能依赖未核验或有条件父项：{key}")
        graph.add(key, *parents)
        pending.extend(parents)
    graph.prepare()  # CycleError 是 ValueError 子类。


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    _reject_links(path)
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
    _check_source(entry_id)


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
    referenced_decls: list[str] = field(default_factory=list)
    refutes: list[str] = field(default_factory=list)
    supersedes: list[str] = field(default_factory=list)
    derived_from: list[str] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)
    artifact_paths: list[str] = field(default_factory=list)
    artifact_hashes: dict[str, str] = field(default_factory=dict)
    verification_status: str = "unverified"
    author_id: str = ""
    model_id: str = ""
    created_at: str = ""
    wall_clock_ms: int | None = None
    tokens_used_by_task: int | None = None
    parent_ids: list[str] = field(default_factory=list)
    extra: dict[str, Any] = field(default_factory=dict)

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
        if self.conditionality not in CONDITIONALITY_VALUES:
            raise ValueError(f"不支持的 conditionality：{self.conditionality!r}，允许 {CONDITIONALITY_VALUES}")
        if self.conditionality == "unconditional":
            substantive = _has_substantive_assumptions(self.assumptions)
            if substantive:
                raise ValueError(
                    f"conditionality='unconditional' 时严禁包含未证前提：{substantive!r}"
                )
        if not isinstance(self.evidence_level, str) or not self.evidence_level.strip():
            raise ValueError("evidence_level 不能为空")

        _check_source(json.dumps(vars(self), ensure_ascii=False, allow_nan=False))
        tokens = self.tokens_used_by_task
        if tokens is not None and (type(tokens) is not int or not 0 < tokens <= 2**63 - 1):
            raise ValueError("tokens_used_by_task 必须为正整数，未知填 null")
        for values in (self.parent_ids, self.depends_on, self.derived_from, self.referenced_decls,
                       self.artifact_paths, self.tags, self.refutes, self.supersedes):
            if not isinstance(values, list) or not all(isinstance(x, str) and x.strip() for x in values):
                raise ValueError("列表字段必须由非空字符串组成")
        for key in self.parent_ids:
            _validate_entry_id(key)
        if not isinstance(self.artifact_hashes, dict):
            raise ValueError("artifact_hashes 必须为对象")
        for name in (*self.artifact_paths, *self.artifact_hashes):
            _parts(name)
        for digest in self.artifact_hashes.values():
            if not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest):
                raise ValueError("非法 SHA-256 摘要")

    def compute_artifact_hashes(self, base_dir: Path | None = None) -> dict[str, str]:
        """按原始字节校验已有摘要，并补齐缺失的工件摘要。"""
        self.validate()
        hashes = {}
        for name in dict.fromkeys([*self.artifact_paths, *self.artifact_hashes]):
            actual = _artifact_digest(Path(base_dir or "."), name)
            if self.artifact_hashes.get(name, actual) != actual:
                raise ValueError(f"工件摘要不匹配：{name}")
            hashes[name] = actual
        self.artifact_hashes = hashes
        return hashes

    def to_dict(self, *, entry_id: str | None = None, category: str | None = None) -> dict[str, Any]:
        """序列化为规范化字典（同时供 PM 交付与 `kb/v3/` 落盘使用）。"""
        self.validate()
        cat = category or _DEFAULT_CATEGORY_BY_DELIVERY[self.delivery_kind]
        if cat not in KB_CATEGORIES:
            raise ValueError(f"未知 kb/v3 分类：{cat!r}")
        title = self.title.strip() or self.goal.strip().splitlines()[0][:120]
        if not self.created_at:
            self.created_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        doc: dict[str, Any] = {
            "schema": HANDOFF_SCHEMA,
            "kind": _KIND_BY_CATEGORY[cat],
            "category": cat,
            "delivery_kind": self.delivery_kind,
            "title": title,
            "goal": self.goal.strip(),
            "findings": self.findings.strip(),
            "assumptions": [] if self.conditionality == "unconditional" else [a.strip() for a in self.assumptions if a.strip()],
            "evidence": [e.strip() for e in self.evidence if e.strip()],
            "barriers": self.barriers.strip(),
            "next_steps": [s.strip() for s in self.next_steps if s.strip()],
            "conditionality": self.conditionality,
            "evidence_level": self.evidence_level.strip(),
            "verification_status": self.verification_status,
            "depends_on": list(dict.fromkeys(self.depends_on)),
            "referenced_decls": list(dict.fromkeys(self.referenced_decls)),
            "refutes": list(dict.fromkeys(self.refutes)),
            "supersedes": list(dict.fromkeys(self.supersedes)),
            "derived_from": list(dict.fromkeys(self.derived_from)),
            "tags": list(dict.fromkeys(t.strip() for t in self.tags if t.strip())),
            "artifact_paths": list(self.artifact_paths),
            "artifact_hashes": dict(sorted(self.artifact_hashes.items())),
            "parent_ids": list(dict.fromkeys(self.parent_ids)),
            "author_id": self.author_id,
            "model_id": self.model_id,
            "created_at": self.created_at,
            "wall_clock_ms": self.wall_clock_ms,
            "tokens_used_by_task": self.tokens_used_by_task,
        }
        if entry_id is not None:
            _validate_entry_id(entry_id)
            if entry_id in self.parent_ids:
                raise ValueError("交接单不得自引用")
            doc["id"] = entry_id
        if self.extra:
            doc["extra"] = self.extra
        return doc

    def to_pm_delivery_content(self, *, entry_id: str | None = None, category: str | None = None) -> tuple[str, str, str]:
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
            "verification_status": doc["verification_status"],
            "depends_on": doc["depends_on"],
            "parent_ids": doc["parent_ids"],
            "referenced_decls": doc["referenced_decls"],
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

    def save_to_kb_v3(
        self,
        kb_v3_root: str | Path,
        entry_id: str,
        *,
        category: str | None = None,
        artifact_root: Path | None = None,
    ) -> Path:
        """原子落盘至 `kb/v3/<category>/<entry_id>.json`，供 `pm-atlas` 增量索引读取。"""
        _validate_entry_id(entry_id)
        cat = category or _DEFAULT_CATEGORY_BY_DELIVERY[self.delivery_kind]
        if cat not in KB_CATEGORIES:
            raise ValueError(f"未知 kb/v3 分类：{cat!r}")
        self.compute_artifact_hashes(artifact_root or Path(kb_v3_root))
        doc = self.to_dict(entry_id=entry_id, category=cat)
        _check_parents(Path(kb_v3_root), doc)
        target = Path(kb_v3_root) / cat / f"{entry_id}.json"
        raw = (json.dumps(doc, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False) + "\n").encode("utf-8")
        _atomic_write_bytes(target, raw)
        return target


def handoff_from_dict(data: dict[str, Any]) -> ResearchHandoff:
    """从字典反序列化 `ResearchHandoff` 并执行全部校验。"""
    if not isinstance(data, dict):
        raise ValueError("交接单输入必须为 JSON 对象")
    _check_source(json.dumps(data, ensure_ascii=False, allow_nan=False))
    required = {"goal", "findings", "assumptions", "evidence", "barriers", "next_steps"}
    if not required.issubset(data):
        raise ValueError("交接单缺少必填字段")
    handoff = ResearchHandoff(**{f.name: data[f.name] for f in fields(ResearchHandoff) if f.name in data})
    if "id" in data:
        handoff.to_dict(entry_id=data["id"])
    return handoff
