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
import sys as _sys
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

# A file-path import does not put this directory on sys.path. Import the
# configuration dataclass normally even for unregistered file-path imports.
_here = str(Path(__file__).resolve().parent)
_sys.path.insert(0, _here)
try:
    from _bridge_work import ProjectMixin as _ProjectMixin
    from _bridge_http import (
        LOOPBACK_HOSTS,
        MAX_ERROR_BYTES,
        MAX_RESPONSE_BYTES,
        ClientConfig as _ClientConfig,
        _HARDENED_OPENER,
        _NoRedirectHandler,
        _SECRET_TOKEN_RE,
        _build_hardened_opener,
        _redact_secrets,
        _validate_base_url,
        _validate_token,
    )
    from _bridge_validation import (
        ID_RE,
        MAX_DELIVERY_CONTENT_BYTES,
        MAX_DISPATCH_GUARD_TTL_SECS,
        MAX_KNOWLEDGE_CONTENT_BYTES,
        MAX_KNOWLEDGE_TAG_BYTES,
        MAX_KNOWLEDGE_TAGS,
        MAX_KNOWLEDGE_TITLE_BYTES,
        MAX_SOURCES,
        MIN_DISPATCH_GUARD_TTL_SECS,
        PROTOCOL_ID_RE,
        SHA256_RE,
        UUID_RE,
        BridgeError,
        _DELIVERY_KIND_KEYS,
        _MANIFEST_TOP_KEYS,
        _assert_no_nul_json,
        _label_ok,
        _sha256_hex,
        _validate_id,
        _validate_protocol_id,
        _validate_source_item,
        _validate_text,
        _validate_uuid,
        _zero_version,
        is_statement_false_note,
        validate_bench_manifest,
    )
finally:
    _sys.path.remove(_here)
    del _here, _sys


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


class PMBridgeClient(_ClientConfig, _ProjectMixin):
    """Thin client for ProofMesh `/api/v4/projects`."""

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
