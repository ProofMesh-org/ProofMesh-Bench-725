"""Project, work, knowledge and dispatch operations for the v4 bridge."""

from __future__ import annotations

import json
from typing import Any

from _bridge_validation import (
    MAX_DISPATCH_GUARD_TTL_SECS,
    MAX_KNOWLEDGE_CONTENT_BYTES,
    MAX_KNOWLEDGE_TAG_BYTES,
    MAX_KNOWLEDGE_TAGS,
    MAX_KNOWLEDGE_TITLE_BYTES,
    MAX_SOURCES,
    MIN_DISPATCH_GUARD_TTL_SECS,
    SHA256_RE,
    BridgeError,
    _assert_no_nul_json,
    _validate_id,
    _validate_protocol_id,
    _validate_source_item,
    _validate_text,
    _validate_uuid,
    validate_bench_manifest,
)


class ProjectMixin:
    """Project endpoints using the bridge client's request method."""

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
