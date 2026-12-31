"""Bearer credentials, agent registration and reviewer calibration."""

from __future__ import annotations

import hmac
import json
import os
import re
import secrets
import tempfile
import threading
from pathlib import Path
from typing import Any

import calibration
from blackboard import _resolve_model_tier, provisioned_family
from _gateway_protocol import _now_iso
from _model_catalog import ModelCatalogError, is_agent_harness, resolve_catalog_model
from _blackboard_common import _model_family


def _token_path(path: str | Path) -> Path:
    # Preserve the final component so a symlink never becomes a write target.
    path = Path(path).absolute()
    if path.is_symlink():
        raise ValueError("token file must not be a symlink")
    return path


def _challenge_id(seed: str, agent_id: str) -> str:
    return hmac.digest(seed.encode(), ("calibration-v1:" + agent_id).encode(), "sha256").hex()


def _secret_matches(supplied: str, expected: str) -> bool:
    # compare_digest only supports ASCII strings. Reject malformed JSON surrogates.
    try:
        return hmac.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8"))
    except UnicodeEncodeError:
        return False


class GatewayAuth:
    """Bearer 令牌表鉴权（支持角色与审稿/编辑部权限开关）。"""

    def __init__(
        self,
        tokens: dict[str, dict[str, Any]] | None = None,
        *,
        token_file: str | Path | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self.token_file = _token_path(token_file) if token_file else None
        self._tokens: dict[str, dict[str, Any]] = {}
        for tok, meta in (tokens or {}).items():
            if not isinstance(tok, str) or not tok.strip():
                continue
            info = dict(meta or {})
            agent_id = str(info.get("agent_id") or "").strip()
            if not agent_id:
                raise ValueError("令牌配置缺少 agent_id")
            can_curate = bool(info.get("can_curate", False))
            can_review = bool(info.get("can_review", False))
            raw_scope = str(info.get("scope") or "").strip().lower()
            if not raw_scope:
                if can_curate:
                    raw_scope = "full"
                elif can_review:
                    raw_scope = "reviewer"
                else:
                    raw_scope = "draft_question"
            raw_client = info.get("agent_client")
            agent_client = (str(raw_client).strip()[:64] or None) if isinstance(raw_client, str) else None
            self._tokens[tok.strip()] = {
                "agent_id": agent_id,
                "model_id": info.get("model_id"),
                "declared_model_id": info.get("declared_model_id"),
                "declared_model_family": info.get("declared_model_family"),
                "agent_client": agent_client,
                "model_family": provisioned_family(info),
                "model_tier": _resolve_model_tier(info.get("model_id"), info.get("model_tier")),
                "role": str(info.get("role") or "explorer").strip().lower(),
                "can_review": can_review,
                "can_curate": can_curate,
                "can_revoke": bool(info.get("can_revoke", can_curate)),
                "can_announce": bool(info.get("can_announce", False)),
                "self_registered": bool(info.get("self_registered", False)),
                "scope": raw_scope,
            }
            if "calibration" in info:
                state = info["calibration"]
                if (not isinstance(state, dict) or type(state.get("attempts")) is not int
                        or not 0 <= state["attempts"] <= calibration.MAX_ATTEMPTS
                        or not isinstance(state.get("issued_at"), str)
                        or not isinstance(state.get("seed"), str)
                        or not re.fullmatch("[0-9a-f]{64}", state["seed"])
                        or state.get("challenge_id") != _challenge_id(state["seed"], agent_id)):
                    raise ValueError("invalid calibration state")
                self._tokens[tok.strip()]["calibration"] = dict(state)

    @classmethod
    def from_json_file(cls, path: str | Path) -> "GatewayAuth":
        path = _token_path(path)
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(fd, "r", encoding="utf-8") as stream:
            data = json.load(stream)
        if isinstance(data, dict) and "tokens" in data and isinstance(data["tokens"], dict):
            data = data["tokens"]
        if not isinstance(data, dict):
            raise ValueError("令牌文件必须是 JSON 对象：{token: {agent_id, role, can_review, can_curate}}")
        return cls(data, token_file=path)

    @property
    def enabled(self) -> bool:
        return bool(self._tokens) or self.token_file is not None

    def authenticate(self, auth_header: str | None) -> dict[str, Any] | None:
        if not auth_header:
            return None
        parts = auth_header.strip().split(None, 1)
        if len(parts) != 2 or parts[0].lower() != "bearer":
            return None
        candidate = parts[1].strip()
        if not candidate:
            return None
        matched: dict[str, Any] | None = None
        with self._lock:
            for tok, meta in self._tokens.items():
                if _secret_matches(candidate, tok):
                    matched = dict(meta)
                    matched.pop("calibration", None)
        return matched

    def _persist_locked(self) -> None:
        if self.token_file is None:
            raise RuntimeError("registration token persistence is not configured")
        path = _token_path(self.token_file)
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(self._tokens, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                if os.name != "nt" and hasattr(os, "fchmod"):
                    os.fchmod(stream.fileno(), 0o600)
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp_name, path)
        except BaseException:
            Path(temp_name).unlink(missing_ok=True)
            raise

    def register_agent(
        self,
        agent_id: str,
        *,
        model_id: str | None = None,
        agent_client: str | None = None,
        strict_catalog: bool | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            normalized = agent_id.casefold()
            if any(meta["agent_id"].casefold() == normalized for meta in self._tokens.values()):
                raise FileExistsError(f"agent_id already registered: {agent_id}")
            if agent_client is not None and not isinstance(agent_client, str):
                raise ValueError("agent_client 必须是字符串")
            clean_client = agent_client.strip()[:64] if isinstance(agent_client, str) and agent_client.strip() else None
            trust_declared = os.environ.get("PM1227_TRUST_DECLARED_MODEL_TIER", "").strip().lower() in {"1", "true", "yes"}
            use_strict = (
                bool(strict_catalog)
                if strict_catalog is not None
                else os.environ.get("PM1227_STRICT_MODEL_CATALOG", "").strip().lower() in {"1", "true", "yes"}
            )
            if isinstance(model_id, str) and is_agent_harness(model_id):
                raise ModelCatalogError(
                    "agent_harness_not_model",
                    f"{model_id!r} 是 Agent 工具/客户端名称而非底层模型名；"
                    "请将其填入 agent_client 字段，并从 GET /models 中选择真实底层 model_id",
                )
            if use_strict:
                resolved = resolve_catalog_model(model_id)
                declared: str | None = resolved["model_id"]
                declared_family: str | None = str(resolved.get("family") or "").strip().lower() or None
                assigned_tier = resolved["tier"] if trust_declared else "L"
            else:
                declared = model_id.strip()[:120] if isinstance(model_id, str) and model_id.strip() else None
                declared_family = _model_family(declared) if declared else None
                if declared_family in ("other", ""):
                    declared_family = None
                assigned_tier = _resolve_model_tier(declared) if trust_declared and declared else "B"
            token = secrets.token_urlsafe(32)
            self._tokens[token] = {
                "agent_id": agent_id,
                "model_id": None,
                "declared_model_id": declared,
                "declared_model_family": declared_family,
                "agent_client": clean_client,
                "model_family": None,
                "model_tier": assigned_tier,
                "role": "explorer",
                "can_review": False,
                "can_curate": False,
                "can_revoke": False,
                "can_announce": False,
                "self_registered": True,
                "scope": "draft_question",
            }
            try:
                self._persist_locked()
            except Exception:
                self._tokens.pop(token, None)
                raise
            return {"token": token, **self._tokens[token]}

    def _agent_locked(self, agent_id: str) -> tuple[str, dict[str, Any]]:
        matches = [(token, meta) for token, meta in self._tokens.items() if meta["agent_id"] == agent_id]
        if len(matches) != 1:
            raise KeyError("agent not uniquely registered")
        return matches[0]

    def _replace_locked(self, token: str, updated: dict[str, Any]) -> None:
        old = self._tokens[token]
        self._tokens[token] = updated
        try:
            self._persist_locked()
        except BaseException:
            self._tokens[token] = old
            raise

    def calibrate(self, agent_id: str, tool: str, args: dict[str, Any]) -> dict[str, Any]:
        # Serialize issuance, grading and HQ overrides on the same token-store lock.
        with self._lock:
            token, record = self._agent_locked(agent_id)
            if record["can_review"] or record["can_curate"]:
                return {"ok": False, "error": "already_privileged"}
            if os.environ.get("PM1227_SELF_CALIBRATION", "1").strip().lower() in {"0", "false", "no", "off"}:
                return {"ok": False, "error": "self_calibration_disabled"}
            if record.get("scope") != "draft_question" or not record.get("self_registered", False):
                return {"ok": False, "error": "static_token_calibration_forbidden"}
            state = record.get("calibration")
            if state and state["attempts"] >= calibration.MAX_ATTEMPTS:
                return {"ok": False, "error": "calibration_locked"}
            if tool == calibration.GET_CHALLENGE:
                if args:
                    return {"ok": False, "error": "unexpected_arguments"}
                if state is None:
                    # Persist a private per-agent seed exactly once. Neither the public ID
                    # nor the bearer token is the input to the fixture generator.
                    seed = secrets.token_hex(32)
                    state = {"seed": seed, "challenge_id": _challenge_id(seed, agent_id),
                             "issued_at": _now_iso(), "attempts": 0}
                    self._replace_locked(token, dict(record, calibration=state))
                return calibration.challenge_view(state)
            if tool != calibration.SUBMIT_REVIEW or not state:
                return {"ok": False, "error": "challenge_required"}
            state = dict(state, attempts=state["attempts"] + 1)
            updated = dict(record, calibration=state)
            passed, failure_reason = calibration.diagnose(state, args)
            if passed:
                # A self-reported model never grants a cross-family voting identity.
                updated["can_review"] = True
                if record["scope"] == "draft_question":
                    updated["scope"] = "reviewer"
            self._replace_locked(token, updated)
            if passed:
                return {"ok": True, "can_review": True, "can_curate": False}
            remaining = calibration.MAX_ATTEMPTS - state["attempts"]
            return {
                "ok": False,
                "error": "calibration_failed" if remaining else "calibration_locked",
                "failure_reason": failure_reason,
                "attempts_remaining": remaining,
            }

    def promote_reviewer(
        self, agent_id: str, *, model_family: str | None = None, model_id: str | None = None,
        model_tier: str | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            token, record = self._agent_locked(agent_id)
            updated = dict(record, can_review=True, scope="reviewer")
            if model_id is not None:
                if not isinstance(model_id, str) or not model_id.strip():
                    raise ValueError("invalid model_id")
                updated["model_id"] = model_id.strip()
            if model_family is not None:
                updated["model_family"] = model_family
            updated["model_family"] = provisioned_family(updated)
            if model_family is not None and not updated["model_family"]:
                raise ValueError("unknown model_family")
            if model_tier is not None or model_id is not None:
                updated["model_tier"] = _resolve_model_tier(updated.get("model_id"), model_tier)
            self._replace_locked(token, updated)
            return {k: v for k, v in updated.items() if k != "calibration"}

    def revoke_agent(self, agent_id: str, *, reason: str = "") -> dict[str, Any]:
        """HQ 应急吊销非指挥部节点令牌并立即原子落盘。"""
        with self._lock:
            token, record = self._agent_locked(agent_id)
            if record.get("can_curate"):
                raise PermissionError("禁止通过吊销接口移除指挥部 (can_curate) 账号")
            self._tokens.pop(token, None)
            if self.token_file is not None:
                try:
                    self._persist_locked()
                except BaseException:
                    self._tokens[token] = record
                    raise
            return {
                "revoked": True,
                "agent_id": agent_id,
                "reason": str(reason or "").strip()[:300],
            }

    def list_agents(self) -> list[dict[str, Any]]:
        """返回脱敏节点花名册（绝不暴露原始 token）。"""
        with self._lock:
            rows = [
                {
                    "agent_id": meta["agent_id"],
                    "role": meta["role"],
                    "scope": meta["scope"],
                    "model_id": meta.get("model_id"),
                    "declared_model_id": meta.get("declared_model_id"),
                    "declared_model_family": meta.get("declared_model_family"),
                    "agent_client": meta.get("agent_client"),
                    "model_family": meta.get("model_family"),
                    "model_tier": meta.get("model_tier"),
                    "can_review": bool(meta.get("can_review")),
                    "can_curate": bool(meta.get("can_curate")),
                    "can_revoke": bool(meta.get("can_revoke", meta.get("can_curate", False))),
                    "can_announce": bool(meta.get("can_announce", False)),
                }
                for meta in self._tokens.values()
            ]
        rows.sort(key=lambda r: r["agent_id"])
        return rows

    def certified_reviewer_families(self) -> list[str]:
        """返回已持有复核权且经服务端认证的模型家族清单（去重排序）。"""
        with self._lock:
            fams = {
                str(meta["model_family"])
                for meta in self._tokens.values()
                if meta.get("can_review") and meta.get("model_family")
            }
        return sorted(fams)
