#!/usr/bin/env python3
"""Zero-dependency ProofMesh v4 /api/v4/projects thin HTTP bridge.

Implements dry-run / sandbox / real submission workflow with durable local
pre-send outbox, strict idempotent replay (never rotates request_id on retry),
64 KiB payload cap, UTF-8 LF content_sha256 checks, and no self-review guard.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None

MAX_DELIVERY_CONTENT_BYTES = 65_536
MAX_RESPONSE_BYTES = 2 * 1024 * 1024  # 2 MiB
MAX_ERROR_BYTES = 4_096  # 4 KiB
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
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})
_SECRET_TOKEN_RE = re.compile(r"(?:pmt_|pm_web_|Bearer\s+)[A-Za-z0-9._+/=-]+")


class BridgeError(RuntimeError):
    """Structured client error for PM v4 bridge operations."""

    def __init__(self, message: str, status_code: int | None = None, error_code: str | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.error_code = error_code


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse all 3xx redirects so Bearer credentials are never forwarded."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        if fp is not None:
            try:
                fp.close()
            except Exception:
                pass
        raise BridgeError(
            f"HTTP {code} redirect forbidden to prevent credential leakage",
            status_code=code,
            error_code="redirect_forbidden",
        )

    def http_error_302(self, req, fp, code, msg, headers):  # type: ignore[override]
        if fp is not None:
            try:
                fp.close()
            except Exception:
                pass
        raise BridgeError(
            f"HTTP {code} redirect forbidden to prevent credential leakage",
            status_code=code,
            error_code="redirect_forbidden",
        )

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


def _build_hardened_opener() -> urllib.request.OpenerDirector:
    """Build an HTTP/HTTPS opener with ambient proxies and redirects disabled."""
    opener = urllib.request.OpenerDirector()
    opener.add_handler(urllib.request.ProxyHandler({}))
    opener.add_handler(urllib.request.HTTPHandler())
    opener.add_handler(urllib.request.HTTPSHandler())
    opener.add_handler(_NoRedirectHandler())
    opener.add_handler(urllib.request.HTTPErrorProcessor())
    opener.add_handler(urllib.request.HTTPDefaultErrorHandler())
    return opener


_HARDENED_OPENER = _build_hardened_opener()


def _redact_secrets(text: str, token: str | None = None) -> str:
    redacted = text
    if token:
        redacted = redacted.replace(token, "[REDACTED]")
    return _SECRET_TOKEN_RE.sub("[REDACTED]", redacted)


def _validate_base_url(base_url: str) -> str:
    if not isinstance(base_url, str) or not base_url:
        raise BridgeError("base_url must be a non-empty string", error_code="invalid_base_url")
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in base_url):
        raise BridgeError("base_url contains forbidden whitespace or control characters", error_code="invalid_base_url")
    parsed = urllib.parse.urlsplit(base_url)
    scheme = parsed.scheme.lower()
    if scheme not in ("https", "http"):
        raise BridgeError(
            f"unsupported base_url scheme {scheme!r}; only https:// or loopback http:// allowed",
            error_code="invalid_base_url",
        )
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise BridgeError("base_url must not contain userinfo credentials", error_code="invalid_base_url")
    if "?" in base_url or "#" in base_url or parsed.query or parsed.fragment:
        raise BridgeError("base_url must not contain query or fragment", error_code="invalid_base_url")
    try:
        _ = parsed.port
    except ValueError as exc:
        raise BridgeError(f"invalid port in base_url: {exc}", error_code="invalid_base_url") from exc
    host = (parsed.hostname or "").lower()
    if not host:
        raise BridgeError("base_url missing hostname", error_code="invalid_base_url")
    if scheme == "http" and host not in LOOPBACK_HOSTS:
        raise BridgeError(
            f"cleartext http:// forbidden for non-loopback host {host!r}; use https://",
            error_code="invalid_base_url",
        )
    return base_url


def _validate_token(token: str | None) -> None:
    if token is None:
        return
    if not isinstance(token, str) or not token:
        raise BridgeError("token must be a non-empty string", error_code="invalid_token")
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in token):
        raise BridgeError(
            "token must not contain CR, LF, whitespace, or control characters",
            error_code="invalid_token",
        )


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def is_statement_false_note(note: str) -> bool:
    """Match v4's literal, case-sensitive review_failure_class rule."""
    return note == "STATEMENT_FALSE" or note.startswith("STATEMENT_FALSE:")


@contextmanager
def file_lock(path: Path) -> Iterator[None]:
    """Lock a stable sibling inode, never the file being atomically replaced."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if fcntl is not None:
        fd = os.open(path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            # Closing releases flock. Unlinking here would split waiting writers
            # across the old inode and a newly created one.
            os.close(fd)
        return

    deadline = time.monotonic() + 60
    while True:
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            break
        except FileExistsError:
            if time.monotonic() >= deadline:
                raise TimeoutError(f"lock still held: {path.name}") from None
            time.sleep(0.025)
    try:
        yield
    finally:
        os.close(fd)
        path.unlink()


def sync_directory(path: Path) -> None:
    """Persist the renamed directory entry on systems with directory handles."""
    if hasattr(os, "O_DIRECTORY"):
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _atomic_write_json(path: Path, obj: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = (json.dumps(obj, indent=2, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8")
    fd, tmp = tempfile.mkstemp(prefix=".outbox-", suffix=".json", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(raw)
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


@dataclass
class PMBridgeClient:
    """Thin client for ProofMesh `/api/v4/projects`."""

    base_url: str
    token: str | None = field(default=None, repr=False)
    outbox_dir: Path | None = None
    timeout_secs: float = 15.0
    dry_run: bool = False

    def __post_init__(self) -> None:
        _validate_base_url(self.base_url)
        _validate_token(self.token)

    def _request(
        self,
        method: str,
        path: str,
        query: dict[str, str | int] | None = None,
        body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        _validate_base_url(self.base_url)
        _validate_token(self.token)
        url = self.base_url.rstrip("/") + "/api/v4/projects" + path
        if query:
            url += "?" + urllib.parse.urlencode(query)

        data: bytes | None = None
        headers = {"Accept": "application/json"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        if body is not None:
            data = json.dumps(body, ensure_ascii=False, allow_nan=False).encode("utf-8")
            headers["Content-Type"] = "application/json"

        if self.dry_run:
            return {
                "dry_run": True,
                "method": method,
                "url": url,
                "body": body,
                "body_sha256": _sha256_hex(data) if data is not None else None,
            }

        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with _HARDENED_OPENER.open(req, timeout=self.timeout_secs) as resp:
                status = getattr(resp, "status", None)
                if isinstance(status, int) and 300 <= status < 400:
                    raise BridgeError(
                        f"HTTP {status} redirect forbidden to prevent credential leakage",
                        status_code=status,
                        error_code="redirect_forbidden",
                    )
                raw_bytes = resp.read(MAX_RESPONSE_BYTES + 1)
                if len(raw_bytes) > MAX_RESPONSE_BYTES:
                    raise BridgeError(
                        f"response body exceeds {MAX_RESPONSE_BYTES} bytes limit on {method} {path}",
                        error_code="response_too_large",
                    )
                raw = raw_bytes.decode("utf-8")
                return json.loads(raw) if raw else {}
        except BridgeError:
            raise
        except urllib.error.HTTPError as exc:
            with exc:
                err_body = exc.read(MAX_ERROR_BYTES).decode("utf-8", errors="replace")
            err_code = None
            try:
                parsed = json.loads(err_body)
                if isinstance(parsed, dict):
                    err_code = parsed.get("error")
            except Exception:
                pass
            safe_body = _redact_secrets(err_body, self.token)
            raise BridgeError(
                f"HTTP {exc.code} on {method} {path}: {safe_body}",
                status_code=exc.code,
                error_code=err_code,
            ) from exc
        except (urllib.error.URLError, OSError) as exc:
            reason = _redact_secrets(str(getattr(exc, "reason", str(exc))), self.token)
            raise BridgeError(f"network error on {method} {path}: {reason}") from exc

    def list_projects(self, limit: int = 20, after: str | None = None) -> dict[str, Any]:
        q: dict[str, str | int] = {"limit": limit}
        if after is not None:
            q["after"] = after
        return self._request("GET", "", query=q)

    def get_project(self, project_id: str) -> dict[str, Any]:
        _validate_id("project_id", project_id)
        return self._request("GET", f"/{project_id}")

    def create_project(
        self,
        *,
        project_id: str,
        title: str,
        members: list[str] | None = None,
        visibility: str = "private",
    ) -> dict[str, Any]:
        """创建 ProofMesh v4 项目（POST /api/v4/projects）。"""
        _validate_id("project_id", project_id)
        _validate_text("title", title, 256)
        if visibility not in ("private", "public"):
            raise BridgeError(f"invalid visibility: {visibility!r}", error_code="invalid_project_request")
        member_list = list(members or [])
        if len(member_list) > 128:
            raise BridgeError("members exceeds 128 entries", error_code="invalid_project_request")
        for m in member_list:
            if not isinstance(m, str) or not m.strip() or "\x00" in m:
                raise BridgeError(f"invalid member_id: {m!r}", error_code="invalid_project_request")
        body: dict[str, Any] = {
            "project_id": project_id,
            "title": title,
            "visibility": visibility,
        }
        if members is not None:
            body["members"] = member_list
        return self._request("POST", "", body=body)

    def bind_bench(
        self,
        *,
        project_id: str,
        bench_id: str,
        expected_revision: int,
        enabled: bool,
        manifest: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """绑定、升级或启停研究台清单（PUT /api/v4/projects/{p}/benches/{b}）。"""
        _validate_id("project_id", project_id)
        _validate_protocol_id("bench_id", bench_id)
        if type(expected_revision) is not int or expected_revision < 0:
            raise BridgeError("expected_revision must be non-negative int", error_code="invalid_project_request")
        if type(enabled) is not bool:
            raise BridgeError("enabled must be bool", error_code="invalid_project_request")
        if manifest is None:
            if expected_revision == 0:
                raise BridgeError("manifest is required when expected_revision == 0", error_code="invalid_project_request")
        else:
            validate_bench_manifest(manifest, bench_id)
        body: dict[str, Any] = {
            "expected_revision": expected_revision,
            "enabled": enabled,
        }
        if manifest is not None:
            body["manifest"] = manifest
        return self._request("PUT", f"/{project_id}/benches/{bench_id}", body=body)

    def create_work(
        self,
        *,
        project_id: str,
        work_id: str,
        bench_id: str,
        manifest_version: str,
        kind: str,
        title: str,
        spec: dict[str, Any],
        source: dict[str, Any] | None = None,
        sources: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """创建科研工单（POST /api/v4/projects/{p}/work），支持单来源或最多 64 项多来源合并。"""
        _validate_id("project_id", project_id)
        _validate_id("work_id", work_id)
        _validate_protocol_id("bench_id", bench_id)
        _validate_protocol_id("manifest_version", manifest_version)
        _validate_protocol_id("kind", kind)
        _validate_text("title", title, 512)
        if not isinstance(spec, dict):
            raise BridgeError("spec must be a JSON object", error_code="invalid_project_request")
        _assert_no_nul_json(spec, "spec")
        if source is not None and sources:
            raise BridgeError("source and sources are mutually exclusive", error_code="invalid_project_request")
        seen_sources: set[tuple[str, int]] = set()
        if source is not None:
            pair = _validate_source_item(source, "source")
            seen_sources.add(pair)
        source_list = list(sources or [])
        if len(source_list) > MAX_SOURCES:
            raise BridgeError(f"sources exceeds {MAX_SOURCES} entries", error_code="invalid_project_request")
        for idx, item in enumerate(source_list):
            pair = _validate_source_item(item, f"sources[{idx}]")
            if pair in seen_sources:
                raise BridgeError(f"duplicate source entry {pair!r}", error_code="invalid_project_request")
            seen_sources.add(pair)
        body: dict[str, Any] = {
            "work_id": work_id,
            "bench_id": bench_id,
            "manifest_version": manifest_version,
            "kind": kind,
            "title": title,
            "spec": spec,
        }
        if source is not None:
            body["source"] = source
        elif sources is not None:
            body["sources"] = source_list
        return self._request("POST", f"/{project_id}/work", body=body)

    def list_work(
        self,
        project_id: str,
        claimable: bool = False,
        limit: int = 20,
        after: str | None = None,
    ) -> dict[str, Any]:
        _validate_id("project_id", project_id)
        q: dict[str, str | int] = {"limit": limit}
        if claimable:
            q["claimable"] = "true"
        if after is not None:
            q["after"] = after
        return self._request("GET", f"/{project_id}/work", query=q)

    def get_work(self, project_id: str, work_id: str) -> dict[str, Any]:
        _validate_id("project_id", project_id)
        _validate_id("work_id", work_id)
        return self._request("GET", f"/{project_id}/work/{work_id}")

    def claim_work(
        self,
        project_id: str,
        work_id: str,
        work_version: int,
        expected_epoch: int,
    ) -> dict[str, Any]:
        _validate_id("project_id", project_id)
        _validate_id("work_id", work_id)
        return self._request(
            "POST",
            f"/{project_id}/work/{work_id}/claim",
            body={"work_version": work_version, "expected_epoch": expected_epoch},
        )

    def _outbox_path(self, project_id: str, work_id: str, request_id: str) -> Path:
        if self.outbox_dir is None:
            raise BridgeError("outbox_dir must be configured for durable delivery")
        _validate_id("project_id", project_id)
        _validate_id("work_id", work_id)
        _validate_id("request_id", request_id)
        safe_key = f"{project_id}__{work_id}__{request_id}.json"
        base = self.outbox_dir.resolve()
        candidate = self.outbox_dir / safe_key
        if candidate.is_symlink():
            raise BridgeError(f"outbox path must not be a symlink: {safe_key}")
        resolved = candidate.resolve()
        if resolved.parent != base:
            raise BridgeError(f"outbox path escapes outbox_dir: {safe_key}")
        return candidate

    def load_outbox(self, project_id: str, work_id: str, request_id: str) -> dict[str, Any] | None:
        """Read a prior attempt without rotating its key or modifying the outbox."""
        if self.dry_run or self.outbox_dir is None:
            return None
        path = self._outbox_path(project_id, work_id, request_id)
        if not path.is_file():
            return None
        record = json.loads(path.read_text(encoding="utf-8"))
        if (
            not isinstance(record, dict)
            or not isinstance(record.get("payload"), dict)
            or (record.get("project_id"), record.get("work_id"), record.get("request_id"))
            != (project_id, work_id, request_id)
        ):
            raise BridgeError("invalid outbox record", error_code="invalid_record")
        return record

    def _outbox_lock(self, project_id: str, work_id: str, request_id: str):
        if self.dry_run or self.outbox_dir is None:
            return nullcontext()
        return file_lock(self._outbox_path(project_id, work_id, request_id).with_suffix(".lock"))

    def prepare_delivery(
        self,
        *,
        project_id: str,
        work_id: str,
        work_version: int,
        lease_epoch: int,
        request_id: str,
        kind: str,
        config_sha256: str | None = None,
        evidence_level: str,
        content_text: str | None = None,
        input_fingerprint: str | None = None,
        encode: Callable[[dict[str, Any] | None], tuple[str, str, str]] | None = None,
    ) -> dict[str, Any]:
        """Reserve a request key. Dynamic content is encoded under its file lock.

        The encoder may reuse the timestamp of the winning attempt. Its result
        must still compare equal to the entire original payload on every retry.
        """
        _validate_id("project_id", project_id)
        _validate_id("work_id", work_id)
        _validate_id("request_id", request_id)
        _validate_protocol_id("kind", kind)
        _validate_protocol_id("evidence_level", evidence_level)
        with self._outbox_lock(project_id, work_id, request_id):
            existing = self.load_outbox(project_id, work_id, request_id)
            if encode is not None:
                if config_sha256 is not None or content_text is not None or input_fingerprint is not None:
                    raise BridgeError("supply either encode or explicit content", error_code="invalid_record")
                content_text, config_sha256, input_fingerprint = encode(existing)
            if not isinstance(config_sha256, str) or not SHA256_RE.match(config_sha256):
                raise BridgeError(f"config_sha256 must be 64 lowercase hex chars: {config_sha256!r}")
            if not isinstance(content_text, str):
                raise BridgeError("missing delivery content", error_code="invalid_record")
            normalized = content_text.replace("\r\n", "\n")
            if not normalized.endswith("\n"):
                normalized += "\n"
            content_bytes = normalized.encode("utf-8")
            if len(content_bytes) > MAX_DELIVERY_CONTENT_BYTES:
                raise BridgeError(f"delivery content {len(content_bytes)} bytes exceeds {MAX_DELIVERY_CONTENT_BYTES}")
            content_sha256 = _sha256_hex(content_bytes)
            fp = input_fingerprint or f"sha256:{config_sha256}"

            record = {
                "schema_version": 1,
                "state": "prepared",
                "project_id": project_id,
                "work_id": work_id,
                "request_id": request_id,
                "expected_content_sha256": content_sha256,
                "payload": {
                    "work_version": work_version,
                    "lease_epoch": lease_epoch,
                    "request_id": request_id,
                    "kind": kind,
                    "input_fingerprint": fp,
                    "config_sha256": config_sha256,
                    "evidence_level": evidence_level,
                    "content": normalized,
                },
                "receipt": None,
            }

            if encode is not None:
                record["generated_content"] = True
            if self.outbox_dir is not None and not self.dry_run:
                if existing is not None:
                    if (
                        existing["payload"] != record["payload"]
                        or existing.get("expected_content_sha256") != content_sha256
                    ):
                        raise BridgeError(
                            f"local outbox conflict for request_id={request_id!r}; refuse to rotate key",
                            error_code="request_id_conflict",
                        )
                    return existing
                _atomic_write_json(self._outbox_path(project_id, work_id, request_id), record)
            return record

    def submit_delivery(self, record: dict[str, Any]) -> dict[str, Any]:
        """Submit or idempotently replay a prepared outbox record."""
        if not isinstance(record, dict):
            raise BridgeError("delivery record must be a dict", error_code="invalid_record")
        project_id = record.get("project_id")
        work_id = record.get("work_id")
        request_id = record.get("request_id")
        _validate_id("project_id", project_id)
        _validate_id("work_id", work_id)
        _validate_id("request_id", request_id)
        payload = record.get("payload")
        if not isinstance(payload, dict):
            raise BridgeError("delivery record missing dict payload", error_code="invalid_record")
        expected_sha = record.get("expected_content_sha256")
        if not isinstance(expected_sha, str) or not SHA256_RE.match(expected_sha):
            raise BridgeError(
                "delivery record missing valid expected_content_sha256",
                error_code="invalid_record",
            )
        resp = self._request("POST", f"/{project_id}/work/{work_id}/deliveries", body=payload)
        if not self.dry_run:
            got_sha = resp.get("content_sha256")
            if not isinstance(got_sha, str) or not got_sha or got_sha != expected_sha:
                raise BridgeError(
                    f"receipt content_sha256 mismatch: expected {expected_sha}, got {got_sha!r}",
                    error_code="receipt_mismatch",
                )
            updated = dict(record)
            updated["state"] = "submitted"
            updated["receipt"] = resp
            if self.outbox_dir is not None:
                with self._outbox_lock(project_id, work_id, request_id):
                    existing = self.load_outbox(project_id, work_id, request_id)
                    if existing is not None and existing["payload"] != payload:
                        raise BridgeError("outbox changed during submit", error_code="request_id_conflict")
                    _atomic_write_json(self._outbox_path(project_id, work_id, request_id), updated)
        return resp

    def list_deliveries(
        self,
        project_id: str,
        pending: bool = False,
        limit: int = 20,
        after: str | None = None,
    ) -> dict[str, Any]:
        _validate_id("project_id", project_id)
        q: dict[str, str | int] = {"limit": limit}
        if pending:
            q["pending"] = "true"
        if after is not None:
            q["after"] = after
        return self._request("GET", f"/{project_id}/deliveries", query=q)

    def get_delivery(self, project_id: str, delivery_id: str) -> dict[str, Any]:
        _validate_id("project_id", project_id)
        _validate_id("delivery_id", delivery_id)
        return self._request("GET", f"/{project_id}/deliveries/{delivery_id}")

    def review_delivery(
        self,
        *,
        project_id: str,
        delivery_id: str,
        version: int,
        decision: str,
        note: str,
        reviewer_id: str,
        author_id: str,
        statement_false: bool = False,
    ) -> dict[str, Any]:
        """非作者独立复核；statement_false=True 时自动补齐 `STATEMENT_FALSE:` 保留前缀。"""
        _validate_id("project_id", project_id)
        _validate_id("delivery_id", delivery_id)
        if type(statement_false) is not bool:
            raise BridgeError("statement_false must be boolean", error_code="invalid_project_request")
        if reviewer_id == author_id:
            raise BridgeError("self-review forbidden", error_code="self_review_forbidden")
        if decision not in ("accepted", "needs_revision"):
            raise BridgeError(f"invalid decision: {decision!r}")
        if type(version) is not int or version <= 0:
            raise BridgeError("version must be positive int", error_code="invalid_project_request")
        final_note = note
        if statement_false:
            if decision != "needs_revision":
                raise BridgeError(
                    "statement_false requires decision='needs_revision'",
                    error_code="invalid_project_request",
                )
            final_note = note.strip()
            if not is_statement_false_note(final_note):
                final_note = f"STATEMENT_FALSE: {final_note}" if final_note else "STATEMENT_FALSE"
        _validate_text("note", final_note, 4096)
        return self._request(
            "POST",
            f"/{project_id}/deliveries/{delivery_id}/review",
            body={"version": version, "decision": decision, "note": final_note},
        )

    def list_knowledge(
        self,
        project_id: str,
        *,
        kind: str | None = None,
        tag: str | None = None,
        q: str | None = None,
        limit: int = 20,
        after: str | None = None,
    ) -> dict[str, Any]:
        """检索 ProofMesh 项目通用知识条目（GET /api/v4/projects/{p}/knowledge）。"""
        _validate_id("project_id", project_id)
        if type(limit) is not int or not (1 <= limit <= 50):
            raise BridgeError("limit must be in 1..=50", error_code="invalid_project_query")
        query: dict[str, str | int] = {"limit": limit}
        if kind is not None:
            _validate_protocol_id("kind", kind)
            if len(kind) > 64:
                raise BridgeError("kind exceeds 64 chars", error_code="invalid_project_query")
            query["kind"] = kind
        if tag is not None:
            _validate_text("tag", tag, MAX_KNOWLEDGE_TAG_BYTES)
            query["tag"] = tag
        if q is not None:
            _validate_text("q", q, 512)
            query["q"] = q
        if after is not None:
            _validate_id("after", after)
            query["after"] = after
        return self._request("GET", f"/{project_id}/knowledge", query=query)

    def get_knowledge(self, project_id: str, entry_id: str) -> dict[str, Any]:
        """读取 ProofMesh 项目知识条目全文（GET /api/v4/projects/{p}/knowledge/{e}）。"""
        _validate_id("project_id", project_id)
        _validate_id("entry_id", entry_id)
        return self._request("GET", f"/{project_id}/knowledge/{entry_id}")

    def prepare_knowledge(
        self,
        *,
        project_id: str,
        entry_id: str,
        kind: str,
        title: str,
        content: str,
        tags: list[str] | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Validate exactly the body that will be submitted, without a request."""
        _validate_id("project_id", project_id)
        _validate_id("entry_id", entry_id)
        _validate_protocol_id("kind", kind)
        if len(kind) > 64:
            raise BridgeError("kind exceeds 64 chars", error_code="invalid_project_request")
        _validate_text("title", title, MAX_KNOWLEDGE_TITLE_BYTES)
        _validate_text("content", content, MAX_KNOWLEDGE_CONTENT_BYTES)
        if tags is not None and not isinstance(tags, list):
            raise BridgeError("tags must be an array", error_code="invalid_project_request")
        tag_list = list(tags or [])
        if len(tag_list) > MAX_KNOWLEDGE_TAGS:
            raise BridgeError(f"tags exceeds {MAX_KNOWLEDGE_TAGS} items", error_code="invalid_project_request")
        for t in tag_list:
            _validate_text("tag", t, MAX_KNOWLEDGE_TAG_BYTES)
        meta_obj = {} if metadata is None else metadata
        if not isinstance(meta_obj, dict):
            raise BridgeError("metadata must be a JSON object", error_code="invalid_project_request")
        _assert_no_nul_json(meta_obj, "metadata")
        body = {
            "entry_id": entry_id,
            "kind": kind,
            "title": title,
            "content": content,
            "tags": tag_list,
            "metadata": meta_obj,
        }
        if len(json.dumps(body, ensure_ascii=False, allow_nan=False).encode("utf-8")) > 128 * 1024:
            raise BridgeError("knowledge request exceeds 128 KiB", error_code="invalid_project_request")
        return body

    def record_knowledge(self, *, project_id: str, **entry: Any) -> dict[str, Any]:
        """写入 ProofMesh 项目通用知识条目（POST /api/v4/projects/{p}/knowledge）。"""
        body = self.prepare_knowledge(project_id=project_id, **entry)
        return self._request("POST", f"/{project_id}/knowledge", body=body)

    def acquire_dispatch_guard(
        self,
        *,
        project_id: str,
        work_id: str,
        guard_id: str,
        delivery_id: str,
        work_version: int,
        lease_epoch: int,
        manifest_version: str,
        bench_id: str,
        kind: str,
        content_sha256: str,
        evidence_level: str | None = None,
        ttl_secs: int | None = None,
    ) -> dict[str, Any]:
        """获取迁移 0031 派发守卫（POST /api/v4/projects/{p}/work/{w}/dispatch-guard）。"""
        _validate_id("project_id", project_id)
        _validate_id("work_id", work_id)
        _validate_uuid("guard_id", guard_id)
        _validate_id("delivery_id", delivery_id)
        if type(work_version) is not int or work_version <= 0:
            raise BridgeError("work_version must be positive int", error_code="invalid_project_request")
        if type(lease_epoch) is not int or lease_epoch <= 0:
            raise BridgeError("lease_epoch must be positive int", error_code="invalid_project_request")
        _validate_protocol_id("manifest_version", manifest_version)
        _validate_protocol_id("bench_id", bench_id)
        _validate_protocol_id("kind", kind)
        if not isinstance(content_sha256, str) or not SHA256_RE.match(content_sha256):
            raise BridgeError("content_sha256 must be 64 lowercase hex chars", error_code="invalid_project_request")
        body: dict[str, Any] = {
            "guard_id": guard_id,
            "delivery_id": delivery_id,
            "work_version": work_version,
            "lease_epoch": lease_epoch,
            "manifest_version": manifest_version,
            "bench_id": bench_id,
            "kind": kind,
            "content_sha256": content_sha256,
        }
        if evidence_level is not None:
            _validate_protocol_id("evidence_level", evidence_level)
            body["evidence_level"] = evidence_level
        if ttl_secs is not None:
            if type(ttl_secs) is not int or not (MIN_DISPATCH_GUARD_TTL_SECS <= ttl_secs <= MAX_DISPATCH_GUARD_TTL_SECS):
                raise BridgeError("ttl_secs out of range 60..=86400", error_code="invalid_project_request")
            body["ttl_secs"] = ttl_secs
        return self._request("POST", f"/{project_id}/work/{work_id}/dispatch-guard", body=body)

    def release_dispatch_guard(self, project_id: str, work_id: str, guard_id: str) -> dict[str, Any]:
        """释放迁移 0031 派发守卫（POST /api/v4/projects/{p}/work/{w}/dispatch-guard/release）。"""
        _validate_id("project_id", project_id)
        _validate_id("work_id", work_id)
        _validate_uuid("guard_id", guard_id)
        return self._request(
            "POST",
            f"/{project_id}/work/{work_id}/dispatch-guard/release",
            body={"guard_id": guard_id},
        )
