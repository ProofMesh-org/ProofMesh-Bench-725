"""Shared blackboard policy, identifiers, file locks and atomic writes."""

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
DEFAULT_BOUNTY_TTL_MINUTES = 60
SHORT_BOUNTY_TTL_MINUTES = 30
VALID_MODEL_TIERS = ("S", "A", "B", "L")
_S_TIER_PATTERNS = (
    r"(?:^|[-_/:\s])gpt[-_\s]?6\.3[-_\s]?astra(?:$|[-_.\da-z\s])",
    r"(?:^|[-_/:\s])gpt[-_\s]?6\.2[-_\s]?(?:sol|astra)(?:$|[-_.\da-z\s])",
    r"(?:^|[-_/:\s])gemini[-_\s]?4[-_\s]?(?:neon|carbon|helium)(?:$|[-_.\da-z\s])",
    r"(?:^|[-_/:\s])claude[-_\s]?fable[-_\s]?5[.\-]2(?:$|[-_.\da-z\s])",
    r"(?:^|[-_/:\s])claude[-_\s]?opus[-_\s]?5[.\-][56](?:$|[-_.\da-z\s])",
    r"(?:^|[-_/:])opus(?:$|[-_.\d])",
    r"(?:^|[-_/:])gpt[-_]?5(?:$|[-_.\da-z])",
    r"(?:^|[-_/:])o[134](?:$|[-_.\d])",
    r"(?:^|[-_/:])gemini[-_](?:2\.5|3(?:\.\d+)?)[-_]pro(?:$|[-_.\d])",
    r"(?:^|[-_/:])deepseek[-_]r1(?:$|[-_.\d])",
)
_A_TIER_PATTERNS = (
    r"(?:^|[-_/:])sonnet(?:$|[-_.\d])",
    r"(?:^|[-_/:])claude[-_]4(?:$|[-_.\d])",
    r"(?:^|[-_/:])gpt[-_]?4(?:$|[-_.\da-z])",
    r"(?:^|[-_/:])codex(?:$|[-_.\da-z])",
    r"(?:^|[-_/:])gemini[-_]pro(?:$|[-_.\d])",
    r"(?:^|[-_/:])deepseek[-_]v3(?:$|[-_.\d])",
    r"(?:^|[-_/:])qwen[-_]?(?:3|max)(?:$|[-_.\da-z])",
)
SHORT_TASKS = {"review", "refute", "refuter", "counterexample", "regression", "verify", "verification"}
STANDARD_LEAN_AXIOMS = frozenset({"propext", "Classical.choice", "Quot.sound"})
VALID_ROLES = ("explorer", "refuter", "formalizer", "synthesizer")
VALID_PRIORITIES = ("P0", "P1", "P2")
VALID_REVIEW_DECISIONS = ("accepted", "needs_revision", "refuted")
CHANNEL_FIELDS = {
    "finding": ("claim", "evidence", "confidence"),
    "critique": ("target_id", "objection", "evidence"),
    "handoff": ("current_state", "blocker", "next_step"),
}
CHANNEL_FIELD_LIMIT = 512
CHANNEL_LIST_LIMIT = 50
_CHANNEL_RECORD_BYTES = 8192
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


def _format_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)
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


_REVIEW_PLACEHOLDERS = frozenset({
    "", "lgtm", "approved", "looksgood", "unknown", "manual", "na", "none", "null", "todo",
    "tbd", "未提供", "无", "placeholder", "fixme", "xxx", "待定", "待补充", "暂无",
})


def _review_placeholder(text: str) -> bool:
    return re.sub(r"[\W_]+", "", text.casefold()) in _REVIEW_PLACEHOLDERS


def starts_with_review_placeholder(text: str) -> bool:
    """Ignore punctuation between parts of a leading label such as 'L.G.T.M.'."""
    prefix = ""
    for part in re.finditer(r"[^\W_]+", text.casefold()):
        prefix += part.group()
        if prefix in _REVIEW_PLACEHOLDERS:
            return True
        if not any(label.startswith(prefix) for label in _REVIEW_PLACEHOLDERS):
            break
    return False


def validate_review_evidence(model_id: str, verification_method: str, evidence_summary: str) -> None:
    if not isinstance(evidence_summary, str) or _review_placeholder(evidence_summary):
        raise ValueError("evidence_summary 必须包含可复核证据，禁止裸 LGTM")
    if not isinstance(model_id, str) or _review_placeholder(model_id):
        raise ValueError("model_id 必须提供有效值")
    if not isinstance(verification_method, str) or _review_placeholder(verification_method):
        raise ValueError("verification_method 必须提供有效值")


def _channel_fields(channel: str, fields: dict[str, str]) -> dict[str, str]:
    required = CHANNEL_FIELDS[channel]
    if not isinstance(fields, dict) or set(fields) != set(required):
        raise ValueError(f"{channel} 仅接受以下必填字段：{', '.join(required)}")
    clean = {}
    for key in required:
        value = fields[key]
        if not isinstance(value, str) or len(value) > CHANNEL_FIELD_LIMIT or _review_placeholder(value):
            raise ValueError(f"{key} 必须提供实际内容，最多 {CHANNEL_FIELD_LIMIT} 字符")
        value = value.strip()
        clean[key] = _safe_id(value, key) if key == "target_id" else value
    return clean


def _model_family(model_id: str, explicit: str | None = None) -> str:
    name = model_id.strip().casefold().rsplit("/", 1)[-1]
    families = {
        "claude": "anthropic", "gpt": "openai", "codex": "openai", "gemini": "google",
        "deepseek": "deepseek", "qwen": "qwen", "kimi": "moonshot", "minimax": "minimax",
    }
    known = next((family for prefix, family in families.items() if name.startswith(prefix)), None)
    if re.match(r"o(?:\d|[-_.]|$)", name):
        known = "openai"
    if explicit is not None:
        if not isinstance(explicit, str) or _review_placeholder(explicit):
            raise ValueError("model_family 必须提供有效值")
        family = explicit.strip().casefold()
        family = families.get(family, family)
        if known and known != family:
            raise ValueError("model_family 与已知 model_id 不符")
        return family
    return known or re.split(r"[-_.:\s]+", name, maxsplit=1)[0]


KNOWN_FAMILIES = frozenset({"openai", "anthropic", "google", "deepseek", "qwen", "moonshot", "minimax"})


def provisioned_family(identity: dict[str, Any]) -> str | None:
    """Only server-provisioned information can supply a voting family."""
    model = str(identity.get("model_id") or "")
    explicit = identity.get("model_family")
    if explicit is not None and (not isinstance(explicit, str) or _review_placeholder(explicit)):
        return None
    family = _model_family(model, explicit)
    return family if family in KNOWN_FAMILIES else None


def _verified_family(review: dict[str, Any]) -> str | None:
    family = review.get("model_family")
    if review.get("model_family_verified") is True and isinstance(family, str) and family in KNOWN_FAMILIES:
        return family
    return None


def _is_core(doc: dict[str, Any]) -> bool:
    tags = doc.get("tags") or []
    if isinstance(tags, str):
        tags = [tags]
    return bool(doc.get("core_route")) or any(str(tag).strip().casefold() in {"core", "analytic"} for tag in tags)


def _is_single_review_mode() -> bool:
    """单人非作者审核模式开关（网关默认开启；旧双审单测未设环境变量时保持兼容）。"""
    return os.environ.get("PM1227_SINGLE_REVIEW_MODE", "").strip().lower() in {"1", "true", "yes"}


def _review_gate(doc: dict[str, Any], record: dict[str, Any]) -> str | None:
    """在写入前判定是否留在草稿队列。单审模式下不强制跨品牌第二审。"""
    if _is_single_review_mode():
        if record["decision"] == "needs_revision":
            return "needs_revision"
        return None
    history = doc.get("review_history") or []
    core = _is_core(doc) or doc.get("verification_status") in ("needs_second_review", "disputed")
    family = _verified_family(record)
    if doc.get("verification_status") == "disputed" and doc.get("hq_reason") == "cross_family_dispute":
        raise RuntimeError("异源复核存在分歧，等待 HQ 处理")
    independent = False
    disputed = False
    for prior in history:
        if prior.get("reviewer_id") == record["reviewer_id"]:
            if core and _verified_family(prior):
                raise PermissionError("双审必须由不同复核者完成")
            continue
        if not prior.get("reviewer_id") or prior["reviewer_id"] == doc["author_id"]:
            continue
        if prior.get("decision") not in VALID_REVIEW_DECISIONS:
            continue
        # 旧的裸批注不计入独立复核。
        if any(not isinstance(prior.get(k), str) or _review_placeholder(prior[k])
               for k in ("model_id", "verification_method", "evidence_summary")):
            continue
        previous_family = _verified_family(prior)
        if not previous_family or not family:
            # Legacy/unbound votes can flag a routine disagreement, never establish a quorum or HQ dispute.
            if not core and prior.get("decision") != record["decision"]:
                disputed = True
            continue
        different = previous_family != family
        independent = independent or different
        if prior["decision"] != record["decision"]:
            disputed = True
            if different:
                doc["hq_reason"] = "cross_family_dispute"
    if disputed:
        return "disputed"
    if core and not independent:
        return "disputed" if doc.get("verification_status") == "disputed" else "needs_second_review"
    if record["decision"] == "needs_revision":
        return "needs_revision"
    return None


def _task_type(bounty: dict[str, Any]) -> str:
    task = bounty.get("task_type") or bounty.get("kind") or bounty.get("type") or bounty.get("role")
    return str(task or "").strip().casefold()


def _requires_double_review(bounty: dict[str, Any]) -> bool:
    if _is_single_review_mode():
        return False
    return _task_type(bounty) == "analytic" or _is_core(bounty) or bool(bounty.get("requires_double_review"))


def _resolve_model_tier(model_id: str | None = None, explicit_tier: str | None = None) -> str:
    """解析模型档位（S / A / B）。显式合法档位优先，否则按 model_id 推断，默认 B。"""
    if isinstance(explicit_tier, str) and explicit_tier.strip():
        cand = explicit_tier.strip().upper()
        if cand in VALID_MODEL_TIERS:
            return cand
        raise ValueError(f"非法 model_tier：{explicit_tier!r}，可选 {VALID_MODEL_TIERS}")
    name = str(model_id or "").strip().casefold()
    if not name:
        return "B"
    if any(re.search(pat, name) for pat in _S_TIER_PATTERNS):
        return "S"
    if any(re.search(pat, name) for pat in _A_TIER_PATTERNS):
        return "A"
    return "B"


def _tier_max_overrides() -> dict[str, int]:
    raw = os.environ.get("PM1227_BOUNTY_TIER_MAX_MINUTES", "").strip()
    out: dict[str, int] = {}
    if not raw:
        return out
    for part in raw.split(","):
        if "=" not in part:
            continue
        k, v = part.split("=", 1)
        tk = k.strip().upper()
        if tk not in ("A", "B", "L"):
            continue
        try:
            out[tk] = max(30, min(int(v.strip()), 10080))
        except ValueError:
            continue
    return out


def _max_lease_minutes(bounty: dict[str, Any], model_tier: str, ttl: int) -> int | None:
    """返回单棒最高累计时长（分钟）；S 级返回 None 表示只要按时心跳即可无限自动续约。"""
    tier = _resolve_model_tier(explicit_tier=model_tier)
    if tier == "S":
        return None
    short = _task_type(bounty) in SHORT_TASKS
    overrides = _tier_max_overrides()
    if tier == "A":
        if not short and "A" in overrides:
            return max(overrides["A"], ttl)
        return max(120, 3 * ttl) if short else max(240, ttl)
    # B / L 级（低级/其他/未认证声明）
    override_key = "L" if tier == "L" and "L" in overrides else "B"
    if not short and override_key in overrides:
        return max(overrides[override_key], ttl)
    return max(90, 3 * ttl) if short else max(120, 2 * ttl)


def _lease_minutes(bounty: dict[str, Any], override: int | None = None) -> int:
    if override is None:
        short = _task_type(bounty) in SHORT_TASKS
        tier = "SHORT" if short else "LONG"
        default = SHORT_BOUNTY_TTL_MINUTES if short else DEFAULT_BOUNTY_TTL_MINUTES
        override = int(os.environ.get(f"PM1227_BOUNTY_{tier}_TTL_MINUTES") or default)
    return max(5, min(int(override), 1440))


def _check_claim_generation(bounty: dict[str, Any], expected: int | None) -> None:
    """Compare the original claim token while holding the bounty lock."""
    if expected is None:
        raise ValueError("missing_expected_generation: 请升级客户端并携带认领时返回的 claim_generation；丢失时请重新认领")
    if type(expected) is not int or expected < 0:
        raise ValueError("expected_generation 必须为非负整数")
    current = bounty.get("claim_generation", 0)
    if expected != current:
        raise RuntimeError(f"stale_claim_generation: expected={expected}, current={current}")


def _is_bounty_expired(bounty: dict[str, Any], now_dt: datetime) -> bool:
    if bounty.get("status") != "claimed":
        return False
    exp = _parse_iso(bounty.get("lease_expires_at"))
    return exp is not None and exp <= now_dt


def _reap_expired_bounties(bounties: list[dict[str, Any]], now_dt: datetime) -> list[str]:
    """就地回收所有租约到期的悬赏，返回被回收的悬赏 ID 列表。"""
    reaped: list[str] = []
    now_str = _format_iso(now_dt)
    for b in bounties:
        if _is_bounty_expired(b, now_dt):
            prev_owner = b.get("claimed_by")
            b["status"] = "open"
            b["last_expired_by"] = prev_owner
            b["expired_at"] = now_str
            b["claimed_by"] = None
            b["claimed_role"] = None
            b["claimed_at"] = None
            b["lease_expires_at"] = None
            b["lease_max_until"] = None
            b["unlimited_renewal"] = False
            b["model_tier"] = None
            reaped.append(str(b.get("id")))
    return reaped
