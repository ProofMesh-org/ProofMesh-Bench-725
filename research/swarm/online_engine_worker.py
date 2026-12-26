#!/usr/bin/env python3
"""ProofMesh v4 联网引擎求解 Worker（#92）。

串联：
  先验求解 + 64 KiB 限额 + 本地 outbox 预检 -> claim_work
  -> 原子 outbox prepare_delivery
  -> 严格幂等 submit_delivery（重试绝不轮换 request_id；遇 409 request_id_conflict 立即停机）
  -> peer_review_delivery（强拒同人自审，复验 content_sha256，永不自动设 verification_status='verified'）

仅复用 `contracts/pm-bridge/client.py`，不改动跨仓契约，不打印或落盘任何 Token 明文。
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import re
import sys
import time
import urllib.parse
from pathlib import Path
from typing import Any, Callable

REPO_ROOT = Path(__file__).resolve().parents[2]
MAX_DELIVERY_BYTES = 65_536
MAX_OUTBOX_FILE_BYTES = 2 * 1024 * 1024
WORKER_SCHEMA = "pm725.online-engine-delivery/v1"
_SECRET_RE = re.compile(
    r"(?:pmt_|pm_web_|Bearer(?:\s+|%20))[A-Za-z0-9._+/=-]+|([?&](?:token|access_token|api_key)=)[^&\s]+",
    re.IGNORECASE,
)


def _load_bridge_module():
    mod_name = "_pm_bridge_client_v4"
    if mod_name in sys.modules:
        return sys.modules[mod_name]
    client_path = REPO_ROOT / "contracts" / "pm-bridge" / "client.py"
    spec = importlib.util.spec_from_file_location(mod_name, client_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load pm-bridge client from {client_path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


def redact_secrets(text: str, token: str | None = None) -> str:
    out = str(text)
    if token:
        out = out.replace(token, "[REDACTED]")
        out = out.replace(urllib.parse.quote(token, safe=""), "[REDACTED]")
    return _SECRET_RE.sub(lambda m: f"{m.group(1)}[REDACTED]" if m.group(1) else "[REDACTED]", out)


def _canonical_json_lf(obj: dict[str, Any]) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False) + "\n"


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _compute_config_sha256(
    *,
    project_id: str,
    work_id: str,
    kind: str,
    actor_id: str,
    work_spec: dict[str, Any],
) -> str:
    sem_doc = work_spec.get("semantic_doc")
    sem_sha = _sha256_bytes(_canonical_json_lf(sem_doc).encode("utf-8")) if isinstance(sem_doc, dict) else None
    fingerprint = {
        "project_id": project_id,
        "work_id": work_id,
        "kind": kind,
        "actor_id": actor_id,
        "goal": work_spec.get("goal"),
        "context": list(work_spec.get("context") or []),
        "masked_declarations": sorted(str(x) for x in (work_spec.get("masked_declarations") or [])),
        "slot_id": work_spec.get("slot_id"),
        "max_bridge_premises": int(work_spec.get("max_bridge_premises", 4)),
        "top_k": int(work_spec.get("top_k", 3)),
        "verify_with_lean": bool(work_spec.get("verify_with_lean", False)),
        "verify_bridge_self_proof": bool(work_spec.get("verify_bridge_self_proof", True)),
        "lean_mode": str(work_spec.get("lean_mode", "primitive")),
        "atlas_entries_sha256": work_spec.get("atlas_entries_sha256"),
        "allow_full_context": bool(work_spec.get("allow_full_context", False)),
        "semantic_doc_sha256": sem_sha,
    }
    return _sha256_bytes(
        json.dumps(fingerprint, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    )


class OnlineEngineWorker:
    """面向 ProofMesh `/api/v4/projects` 的 725 联网引擎求解与异人复核 Worker。"""

    def __init__(
        self,
        *,
        base_url: str,
        token: str | None,
        actor_id: str,
        outbox_dir: Path,
        timeout_secs: float = 15.0,
        dry_run: bool = False,
        solver_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    ) -> None:
        bridge = _load_bridge_module()
        self._bridge_mod = bridge
        self.BridgeError = bridge.BridgeError
        self.actor_id = actor_id
        self.token = token
        self.outbox_dir = Path(outbox_dir)
        self.client = bridge.PMBridgeClient(
            base_url=base_url,
            token=token,
            outbox_dir=self.outbox_dir,
            timeout_secs=timeout_secs,
            dry_run=dry_run,
        )
        self._solver_fn = solver_fn

    def _default_solve(self, work_spec: dict[str, Any]) -> dict[str, Any]:
        """默认求解器：调用 725 多前提发现引擎，可选串联 Lean 4.36 完整核验（默认开启桥接自证）。"""
        from research.amplifier import multi_premise_discovery as mpd

        t0 = time.perf_counter_ns()
        goal = str(work_spec.get("goal", "")).strip()
        facts = [str(f) for f in (work_spec.get("context") or [])]
        masked = [str(m) for m in (work_spec.get("masked_declarations") or [])]
        sem_doc = work_spec.get("semantic_doc")
        disc = mpd.discover_multi_premise_bridges(
            goal=goal,
            available_facts=facts,
            semantic_doc=sem_doc,
            masked_declarations=masked,
            slot_id=work_spec.get("slot_id"),
            max_bridge_premises=int(work_spec.get("max_bridge_premises", 4)),
            top_k=int(work_spec.get("top_k", 3)),
            allow_full_context=bool(work_spec.get("allow_full_context", False)),
        )
        top = disc["candidates"][0] if disc["candidates"] else None
        kernel_res: dict[str, Any] | None = None
        verify_self = bool(work_spec.get("verify_bridge_self_proof", True))
        if top is not None and work_spec.get("verify_with_lean"):
            from research.relation_evidence import free_statement as fs

            ctx_decls = work_spec.get("context_decls") or [
                {"name": f"h{i}", "type": f} for i, f in enumerate(facts)
            ]
            req = {
                "schema": fs.REQUEST_SCHEMA,
                "case_id": str(work_spec.get("work_id", top["candidate_id"])),
                "mode": str(work_spec.get("lean_mode", "primitive")),
                "var_binders": list(work_spec.get("var_binders") or []),
                "context": ctx_decls,
                "bridge": {"premises": top["premises"], "conclusion": top["conclusion"]},
                "goal": goal,
                "hidden_declarations": masked,
                "allow_full_context_bridge": bool(work_spec.get("allow_full_context", False)),
                "check_premises_from_context": True,
                "verify_bridge_self_proof": verify_self,
                "require_bridge_used": True,
                "proof_hints": dict(work_spec.get("proof_hints") or {}),
            }
            kernel_res = fs.verify_free_statement(req, lean_bin=work_spec.get("lean_bin"))

        duration_ms = max(1, (time.perf_counter_ns() - t0) // 1_000_000)
        return {
            "bridge": {"premises": top["premises"], "conclusion": top["conclusion"]} if top else None,
            "strategy": top["strategy"] if top else None,
            "candidates_count": len(disc["candidates"]),
            "trajectory_ok": disc["trajectory_ok"],
            "discovery_sha256": disc["discovery_sha256"],
            "kernel_verified": bool(kernel_res and kernel_res.get("kernel_verified")),
            "bridge_self_verified": bool(kernel_res and kernel_res.get("bridge_self_verified")),
            "kernel_verdict": kernel_res.get("verdict") if kernel_res else "not_run",
            "kernel_reason": kernel_res.get("reason") if kernel_res else "lean_not_requested",
            "axioms": kernel_res.get("axioms", []) if kernel_res else [],
            "atlas_entries_sha256": work_spec.get("atlas_entries_sha256"),
            "duration_ms": int(duration_ms),
        }

    def run_once(
        self,
        *,
        project_id: str,
        work_id: str,
        work_version: int,
        expected_epoch: int,
        request_id: str,
        kind: str,
        work_spec: dict[str, Any],
        evidence_level: str = "engine_candidate",
    ) -> dict[str, Any]:
        """先本地求解 + 校验 64 KiB + 校验 outbox 冲突（不白耗服务端租约），再认领 -> 落盘 -> 幂等投递。"""
        if self.outbox_dir.is_symlink():
            raise self.BridgeError("outbox_dir must not be a symlink", error_code="symlink_forbidden")

        solve_out = self._solver_fn(work_spec) if self._solver_fn else self._default_solve(work_spec)
        config_sha256 = _compute_config_sha256(
            project_id=project_id,
            work_id=work_id,
            kind=kind,
            actor_id=self.actor_id,
            work_spec=work_spec,
        )
        delivery_doc = {
            "schema": WORKER_SCHEMA,
            "project_id": project_id,
            "work_id": work_id,
            "author_id": self.actor_id,
            "request_id": request_id,
            "result": solve_out,
        }
        content_text = redact_secrets(_canonical_json_lf(delivery_doc), self.token)
        content_bytes = content_text.encode("utf-8")
        if len(content_bytes) > MAX_DELIVERY_BYTES:
            raise self.BridgeError(
                f"delivery content {len(content_bytes)} bytes exceeds {MAX_DELIVERY_BYTES} limit",
                error_code="payload_too_large",
            )

        # 本地 outbox 预检：若相同 request_id 已存在但内容/config_sha256 不同，在 claim_work 前即停机
        outbox_path = self.client._outbox_path(project_id, work_id, request_id)
        if outbox_path.is_file():
            existing = json.loads(outbox_path.read_text(encoding="utf-8"))
            ex_payload = existing.get("payload") or {}
            if ex_payload.get("content") != content_text or ex_payload.get("config_sha256") != config_sha256:
                raise self.BridgeError(
                    f"local outbox conflict for request_id={request_id!r}; refuse to rotate key",
                    error_code="request_id_conflict",
                )

        claim = self.client.claim_work(project_id, work_id, work_version, expected_epoch)
        lease_epoch = int(claim.get("lease_epoch", expected_epoch))
        new_work_version = int(claim.get("work_version", work_version))

        record = self.client.prepare_delivery(
            project_id=project_id,
            work_id=work_id,
            work_version=new_work_version,
            lease_epoch=lease_epoch,
            request_id=request_id,
            kind=kind,
            config_sha256=config_sha256,
            evidence_level=evidence_level,
            content_text=content_text,
        )
        receipt = self.client.submit_delivery(record)
        return {"claim": claim, "record": record, "receipt": receipt}

    def resume_outbox(self) -> list[dict[str, Any]]:
        """恢复重发本地 outbox 中尚未提交完成的记录（严禁轮换 request_id）。"""
        if self.outbox_dir.is_symlink():
            raise self.BridgeError("outbox_dir must not be a symlink", error_code="symlink_forbidden")
        if not self.outbox_dir.is_dir():
            return []
        results: list[dict[str, Any]] = []
        for path in sorted(self.outbox_dir.glob("*.json")):
            if path.is_symlink():
                raise self.BridgeError(f"outbox file must not be symlink: {path.name}", error_code="symlink_forbidden")
            if path.stat().st_size > MAX_OUTBOX_FILE_BYTES:
                raise self.BridgeError(f"outbox file exceeds limit: {path.name}", error_code="outbox_file_too_large")
            rec = json.loads(path.read_text(encoding="utf-8"))
            if rec.get("state") == "submitted":
                continue
            receipt = self.client.submit_delivery(rec)
            results.append({"file": path.name, "request_id": rec.get("request_id"), "receipt": receipt})
        return results

    def peer_review_delivery(
        self,
        *,
        project_id: str,
        delivery_id: str,
        decision: str,
        note: str,
        expected_content_sha256: str | None = None,
    ) -> dict[str, Any]:
        """异人复核交付物：强拒自审、复验摘要，永不自动设 `verification_status='verified'`。"""
        detail = self.client.get_delivery(project_id, delivery_id)
        author_id = detail.get("author_id")
        if not isinstance(author_id, str) or not author_id.strip():
            raise self.BridgeError("delivery missing author_id", error_code="missing_author")
        if author_id == self.actor_id:
            raise self.BridgeError("self-review forbidden", error_code="self_review_forbidden")

        raw_version = detail.get("version")
        if not isinstance(raw_version, int) or isinstance(raw_version, bool) or raw_version < 1:
            raise self.BridgeError(f"delivery missing valid integer version: {raw_version!r}", error_code="invalid_version")

        raw_content = detail.get("content")
        if not isinstance(raw_content, str):
            raise self.BridgeError("delivery missing string content", error_code="invalid_content")

        content = raw_content.replace("\r\n", "\n")
        actual_sha = _sha256_bytes(content.encode("utf-8"))
        if expected_content_sha256 is not None and actual_sha != expected_content_sha256:
            raise self.BridgeError(
                f"delivery content_sha256 mismatch: expected {expected_content_sha256}, got {actual_sha}",
                error_code="content_digest_mismatch",
            )
        if detail.get("content_sha256") and detail["content_sha256"] != actual_sha:
            raise self.BridgeError(
                f"server content_sha256 inconsistent: {detail['content_sha256']} != {actual_sha}",
                error_code="server_digest_mismatch",
            )

        safe_note = redact_secrets(note, self.token)
        return self.client.review_delivery(
            project_id=project_id,
            delivery_id=delivery_id,
            version=raw_version,
            decision=decision,
            note=safe_note,
            reviewer_id=self.actor_id,
            author_id=author_id,
        )
