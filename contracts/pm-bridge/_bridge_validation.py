"""ProofMesh protocol identifiers, payload limits and manifest validation."""

from __future__ import annotations

import hashlib
import re
from typing import Any

MAX_DELIVERY_CONTENT_BYTES = 65_536
SHA256_RE = re.compile(r"^[0-9a-f]{64}\Z")
# 资源路径 ID（保持禁 `:`，防止 Windows NTFS ADS 绕过与路径注入）。
ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}\Z")
# ProofMesh C-038 协议标识符（允许 `:`，用于 bench_id/version/kind/capability/evidence_level）。
PROTOCOL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}\Z")
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z")
_MANIFEST_TOP_KEYS = frozenset(
    {"schema_version", "bench_id", "version", "display_name", "work_kinds", "delivery_kinds"}
)
_DELIVERY_KIND_KEYS = frozenset(
    {
        "auto_verify_capability",
        "capabilities",
        "auto_accept_on_verify_pass",
        "dispatch_evidence_levels",
        "require_spec_task_id_match",
    }
)
MIN_DISPATCH_GUARD_TTL_SECS = 60
MAX_DISPATCH_GUARD_TTL_SECS = 86_400
MAX_KNOWLEDGE_CONTENT_BYTES = 64 * 1024
MAX_KNOWLEDGE_TAGS = 32
MAX_KNOWLEDGE_TAG_BYTES = 128
MAX_KNOWLEDGE_TITLE_BYTES = 512
MAX_SOURCES = 64


class BridgeError(RuntimeError):
    """Structured client error for PM v4 bridge operations."""

    def __init__(self, message: str, status_code: int | None = None, error_code: str | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.error_code = error_code


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def is_statement_false_note(note: str) -> bool:
    """Match v4's literal, case-sensitive review_failure_class rule."""
    return note == "STATEMENT_FALSE" or note.startswith("STATEMENT_FALSE:")


def _validate_id(name: str, value: Any) -> None:
    if not isinstance(value, str) or not ID_RE.match(value) or ".." in value:
        raise BridgeError(f"invalid {name}: {value!r}", error_code="invalid_project_request")


def _validate_protocol_id(name: str, value: Any) -> None:
    if not isinstance(value, str) or not PROTOCOL_ID_RE.match(value) or ".." in value:
        raise BridgeError(f"invalid {name}: {value!r}", error_code="invalid_project_request")


def _validate_uuid(name: str, value: Any) -> None:
    if not isinstance(value, str) or not UUID_RE.match(value):
        raise BridgeError(f"invalid {name}: expected lowercase UUID, got {value!r}", error_code="invalid_project_request")


def _validate_text(name: str, value: Any, max_bytes: int) -> None:
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        raise BridgeError(f"invalid {name}: must be non-blank without NUL", error_code="invalid_project_request")
    if len(value.encode("utf-8")) > max_bytes:
        raise BridgeError(
            f"invalid {name}: exceeds {max_bytes} UTF-8 bytes",
            error_code="invalid_project_request",
        )


def _assert_no_nul_json(obj: Any, path: str = "$") -> None:
    """递归拒绝 JSON 中的 NUL 字符，对齐 PostgreSQL jsonb 限制。"""
    if isinstance(obj, str):
        if "\x00" in obj:
            raise BridgeError(f"NUL character forbidden in JSON at {path}", error_code="invalid_project_request")
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            _assert_no_nul_json(item, f"{path}[{idx}]")
    elif isinstance(obj, dict):
        for k, v in obj.items():
            if not isinstance(k, str) or "\x00" in k:
                raise BridgeError(f"invalid JSON key at {path}", error_code="invalid_project_request")
            _assert_no_nul_json(v, f"{path}.{k}")


def _label_ok(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    if not (1 <= len(value) <= 128) or not value.strip():
        return False
    return not any(ord(ch) < 0x20 or ord(ch) == 0x7F or 0x80 <= ord(ch) <= 0x9F for ch in value)


def _zero_version(value: str) -> bool:
    return bool(value) and all(ch in ("0", ".") for ch in value)


def validate_bench_manifest(manifest: dict[str, Any], bench_id: str) -> None:
    """严格对齐 ProofMesh `pm-domain/src/projects.rs` 的 `BenchManifest::validate_for`。"""
    if not isinstance(manifest, dict):
        raise BridgeError("manifest must be a JSON object", error_code="invalid_project_json")
    unknown_top = set(manifest.keys()) - _MANIFEST_TOP_KEYS
    if unknown_top:
        raise BridgeError(
            f"unknown manifest fields: {sorted(unknown_top)}",
            error_code="invalid_project_json",
        )
    missing_top = _MANIFEST_TOP_KEYS - set(manifest.keys())
    if missing_top:
        raise BridgeError(
            f"missing manifest fields: {sorted(missing_top)}",
            error_code="invalid_project_json",
        )
    schema_version = manifest.get("schema_version")
    if type(schema_version) is not int or schema_version != 1:
        raise BridgeError(
            f"schema_version must be 1, got {schema_version!r}",
            error_code="invalid_project_request",
        )
    _validate_protocol_id("manifest.bench_id", manifest.get("bench_id"))
    _validate_protocol_id("bench_id", bench_id)
    if manifest["bench_id"] != bench_id:
        raise BridgeError(
            f"bench_id {manifest['bench_id']!r} does not match binding {bench_id!r}",
            error_code="invalid_project_request",
        )
    version = manifest.get("version")
    if not isinstance(version, str) or version in ("", ".", ".."):
        raise BridgeError(f"invalid version {version!r}", error_code="invalid_project_request")
    if _zero_version(version):
        raise BridgeError(f"version {version!r} must not be zero", error_code="invalid_project_request")
    _validate_protocol_id("manifest.version", version)

    if not _label_ok(manifest.get("display_name")):
        raise BridgeError(
            "display_name: must be 1..=128 non-control characters and not blank",
            error_code="invalid_project_request",
        )

    for table_name in ("work_kinds", "delivery_kinds"):
        table = manifest.get(table_name)
        if not isinstance(table, dict) or not (1 <= len(table) <= 64):
            raise BridgeError(
                f"{table_name} must be an object with 1..=64 entries",
                error_code="invalid_project_request",
            )
        for name, meta in table.items():
            _validate_protocol_id(f"{table_name}.{name}", name)
            if not isinstance(meta, dict):
                raise BridgeError(
                    f"{table_name}.{name} must be an object",
                    error_code="invalid_project_request",
                )
            _assert_no_nul_json(meta, f"{table_name}.{name}")

    for name, meta in manifest["work_kinds"].items():
        unknown = set(meta.keys()) - {"label"}
        if unknown:
            raise BridgeError(
                f"work_kinds.{name}: unknown field {sorted(unknown)}",
                error_code="invalid_project_request",
            )
        if "label" in meta and not _label_ok(meta["label"]):
            raise BridgeError(
                f"work_kinds.{name}.label: must be 1..=128 non-control characters and not blank",
                error_code="invalid_project_request",
            )

    for name, meta in manifest["delivery_kinds"].items():
        unknown = set(meta.keys()) - _DELIVERY_KIND_KEYS
        if unknown:
            raise BridgeError(
                f"delivery_kinds.{name}: unknown field {sorted(unknown)}",
                error_code="invalid_project_request",
            )
        if "auto_accept_on_verify_pass" in meta and meta["auto_accept_on_verify_pass"] is not False:
            raise BridgeError(
                f"delivery_kinds.{name}.auto_accept_on_verify_pass: must be false or omitted",
                error_code="invalid_project_request",
            )
        primary: str | None = None
        if "auto_verify_capability" in meta:
            _validate_protocol_id(f"delivery_kinds.{name}.auto_verify_capability", meta["auto_verify_capability"])
            primary = meta["auto_verify_capability"]
        if "capabilities" in meta:
            caps = meta["capabilities"]
            if not isinstance(caps, list) or len(caps) > 64:
                raise BridgeError(
                    f"delivery_kinds.{name}.capabilities: must be a list of at most 64 identifiers",
                    error_code="invalid_project_request",
                )
            seen_caps: set[str] = set()
            for cap in caps:
                _validate_protocol_id(f"delivery_kinds.{name}.capabilities[]", cap)
                if cap == primary:
                    raise BridgeError(
                        f"delivery_kinds.{name}.capabilities: repeats auto_verify_capability {cap!r}",
                        error_code="invalid_project_request",
                    )
                if cap in seen_caps:
                    raise BridgeError(
                        f"delivery_kinds.{name}.capabilities: duplicate {cap!r}",
                        error_code="invalid_project_request",
                    )
                seen_caps.add(cap)
        if "dispatch_evidence_levels" in meta:
            levels = meta["dispatch_evidence_levels"]
            if not isinstance(levels, list) or not (1 <= len(levels) <= 16):
                raise BridgeError(
                    f"delivery_kinds.{name}.dispatch_evidence_levels: must contain 1..=16 entries",
                    error_code="invalid_project_request",
                )
            seen_levels: set[str] = set()
            for level in levels:
                _validate_protocol_id(f"delivery_kinds.{name}.dispatch_evidence_levels[]", level)
                if level in seen_levels:
                    raise BridgeError(
                        f"delivery_kinds.{name}.dispatch_evidence_levels: duplicate {level!r}",
                        error_code="invalid_project_request",
                    )
                seen_levels.add(level)
        if "require_spec_task_id_match" in meta and type(meta["require_spec_task_id_match"]) is not bool:
            raise BridgeError(
                f"delivery_kinds.{name}.require_spec_task_id_match: must be a boolean",
                error_code="invalid_project_request",
            )


def _validate_source_item(item: Any, field_name: str) -> tuple[str, int]:
    if not isinstance(item, dict) or set(item.keys()) != {"delivery_id", "version"}:
        raise BridgeError(
            f"{field_name} must be an object with exact keys delivery_id and version",
            error_code="invalid_project_request",
        )
    delivery_id = item["delivery_id"]
    version = item["version"]
    _validate_id(f"{field_name}.delivery_id", delivery_id)
    if type(version) is not int or version <= 0:
        raise BridgeError(f"{field_name}.version must be positive int", error_code="invalid_project_request")
    return delivery_id, version
