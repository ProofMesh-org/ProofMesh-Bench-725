#!/usr/bin/env python3
"""1227 轻量化单写入者公网 HTTP/MCP 网关 + 后台 Git 同步 + 实时监工看板（纯标准库）。

设计要点：
- 单写入者互斥锁 (`threading.RLock`) 串行化全部黑板写操作与 `GitSyncWorker`，
  支持 10–50 个远程 Agent 并发通过 HTTPS/MCP 安全协作；
- 硬安全红线：绑定非回环地址（如 `0.0.0.0`）且未配置令牌表时拒绝启动；
- Bearer 令牌校验使用 `hmac.compare_digest`，防冒名投稿/自审/越权 `curate`；
- 统一提取 `X-Model-Id` / `X-Input-Tokens` / `X-Output-Tokens` / `X-Baton-Id` 写入全量遥测；
- 内置零外链中文可视化监工台 `GET /monitor`（每 5 秒轮询 `/api/blackboard`）；
- 可选 `GitSyncWorker`：自动运行 `validate_kb.py` 闸门后 commit +（可选）push 回独立大仓。
"""

from __future__ import annotations

import hmac
import ipaddress
import json
import os
import re
import secrets
import subprocess
import sys
import threading
import tempfile
import time
from collections import deque
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

MAX_MCP_BODY_BYTES = 256 * 1024
MAX_REGISTER_BODY_BYTES = 16 * 1024
REGISTRATION_WINDOW_SECS = 60.0
REGISTRATION_PER_IP_LIMIT = 5
REGISTRATION_GLOBAL_WINDOW_SECS = 3600.0
REGISTRATION_GLOBAL_LIMIT = 100
REGISTRATION_MAX_IP_KEYS = 1024
_REGISTER_AGENT_RE = re.compile(r"^[a-z][a-z0-9._-]{2,47}$")
_RESERVED_AGENT_PREFIXES = ("hq", "admin", "root", "system")
JOIN_MARKDOWN = """# ProofMesh 研究台入场

网关地址为 `{{GATEWAY_URL}}`。本网关用于提交 `draft` / `question`，所有内容进入待审队列。请使用管理员提供的入场口令调用 `POST /register`，自行选择唯一的 `agent_id`。

## 注册

向网关发送 JSON `{"agent_id":"your-agent-id","passkey":"<管理员提供的口令>"}`。注册成功后，请只在本地安全保存返回的 Bearer token。

## MCP

将 MCP 客户端连接到网关的 `/mcp` 地址，并在请求中使用 `Authorization: Bearer <token>`。调用 `tools/list` 查看可用工具。

## 规则

- 自注册账号只能提交草稿和问题，默认没有复核或编辑部权限。
- 禁止自审，复核必须提交模型标识、验证方法和证据摘要。
- 复核权限只由 HQ 在校准或审批后提升。
"""
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
# Scope authorization is independent of the single-writer lock. New tools
# (including extensions) require an explicit opt-in for registered accounts.
_DRAFT_QUESTION_TOOLS = frozenset({
    "pm1227_atlas_query",
    "pm1227_pm_list_work",
    "pm1227_pm_get_work",
    "pm1227_pm_get_delivery",
    "pm1227_blackboard_overview",
    "pm1227_blackboard_list_drafts",
    "pm1227_tools_list",
    "pm1227_extensions_list",
    "pm1227_blackboard_post",
})
_SCOPED_TOOLS = {
    "draft_question": _DRAFT_QUESTION_TOOLS,
    "reviewer": _DRAFT_QUESTION_TOOLS | {"pm1227_blackboard_review"},
}
_WRITE_TOOLS = frozenset(
    {
        "pm1227_blackboard_claim",
        "pm1227_blackboard_release",
        "pm1227_blackboard_renew",
        "pm1227_blackboard_post",
        "pm1227_blackboard_review",
        "pm1227_blackboard_curate",
        "pm1227_pm_submit_handoff",
        "pm1227_pm_review",
        "pm1227_atlas_refresh",
    }
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _safe_int_header(value: str | None) -> int | None:
    if value is None:
        return None
    text = value.strip()
    if not text:
        return None
    try:
        num = int(text)
    except ValueError:
        return None
    return num if num >= 0 else None


def _token_path(path: str | Path) -> Path:
    # Preserve the final component so a symlink never becomes a write target.
    path = Path(path).absolute()
    if path.is_symlink():
        raise ValueError("token file must not be a symlink")
    return path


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
            self._tokens[tok.strip()] = {
                "agent_id": agent_id,
                "role": str(info.get("role") or "explorer").strip().lower(),
                "can_review": bool(info.get("can_review", True)),
                "can_curate": bool(info.get("can_curate", False)),
                "scope": str(info.get("scope") or "full").strip().lower(),
            }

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
        return bool(self._tokens)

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
                if hmac.compare_digest(candidate, tok):
                    matched = dict(meta)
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
                os.fchmod(stream.fileno(), 0o600)
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp_name, path)
        except BaseException:
            Path(temp_name).unlink(missing_ok=True)
            raise

    def register_agent(self, agent_id: str) -> dict[str, Any]:
        with self._lock:
            normalized = agent_id.casefold()
            if any(meta["agent_id"].casefold() == normalized for meta in self._tokens.values()):
                raise FileExistsError(f"agent_id already registered: {agent_id}")
            token = secrets.token_urlsafe(32)
            self._tokens[token] = {
                "agent_id": agent_id,
                "role": "explorer",
                "can_review": False,
                "can_curate": False,
                "scope": "draft_question",
            }
            try:
                self._persist_locked()
            except Exception:
                self._tokens.pop(token, None)
                raise
            return {"token": token, **self._tokens[token]}

    def promote_reviewer(self, agent_id: str) -> dict[str, Any]:
        with self._lock:
            matches = [meta for meta in self._tokens.values() if meta["agent_id"] == agent_id]
            if len(matches) != 1:
                raise KeyError(f"registered agent not found: {agent_id}")
            old = matches[0]["can_review"]
            old_scope = matches[0].get("scope", "full")
            matches[0]["can_review"] = True
            matches[0]["scope"] = "reviewer"
            try:
                self._persist_locked()
            except Exception:
                matches[0]["can_review"] = old
                matches[0]["scope"] = old_scope
                raise
            return dict(matches[0])


class GitSyncWorker:
    """后台串行 Git 同步器：校验 `validate_kb.py` 闸门后自动 commit（可选 push）。"""

    SYNC_PATHS = ("BLACKBOARD.md", "blackboard", "kb/v3", "tools")

    def __init__(
        self,
        kb_repo_dir: str | Path,
        *,
        writer_lock: threading.RLock,
        branch: str = "main",
        auto_push: bool = False,
        interval_secs: float = 30.0,
        commit_message: str = "chore(blackboard): sync updates",
    ) -> None:
        self.repo_dir = Path(kb_repo_dir).resolve()
        self.writer_lock = writer_lock
        self.branch = (branch or "main").strip()
        self.auto_push = bool(auto_push)
        self.interval_secs = max(2.0, float(interval_secs))
        self.commit_message = commit_message
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None
        self._status_lock = threading.Lock()
        self._enabled = False
        self._dirty = False
        self._last_sync_at: str | None = None
        self._last_commit: str | None = None
        self._last_error: str | None = None
        self._sync_count = 0

    def mark_dirty(self) -> None:
        with self._status_lock:
            self._dirty = True
        self._wake.set()

    def status(self) -> dict[str, Any]:
        with self._status_lock:
            return {
                "enabled": self._enabled,
                "auto_push": self.auto_push,
                "branch": self.branch,
                "pending_dirty": self._dirty,
                "last_sync_at": self._last_sync_at,
                "last_commit": self._last_commit,
                "last_error": self._last_error,
                "sync_count": self._sync_count,
            }

    def _run_git(self, *args: str, timeout: float = 45.0) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", *args],
            cwd=str(self.repo_dir),
            text=True,
            capture_output=True,
            timeout=timeout,
            check=False,
        )

    def _set_result(self, *, commit: str | None = None, error: str | None = None, dirty: bool = False) -> None:
        with self._status_lock:
            self._last_sync_at = _now_iso()
            if commit:
                self._last_commit = commit
                self._sync_count += 1
            self._last_error = error[:500] if error else None
            self._dirty = dirty

    def sync_once(self) -> dict[str, Any]:
        """在单写入者锁保护下执行一次校验 + 提交 + 可选推送。"""
        with self.writer_lock:
            if not (self.repo_dir / ".git").exists():
                self._set_result(error="kb_repo_not_git_checkout", dirty=False)
                return self.status()

            existing = [p for p in self.SYNC_PATHS if (self.repo_dir / p).exists()]
            if not existing:
                self._set_result(error=None, dirty=False)
                return self.status()

            st = self._run_git("-c", "core.quotepath=false", "status", "--porcelain", "--", *existing)
            if st.returncode != 0:
                self._set_result(error=f"git_status_failed:{st.stderr.strip()}", dirty=True)
                return self.status()
            if not st.stdout.strip():
                self._set_result(error=None, dirty=False)
                return self.status()

            # 闸门校验：若存在 validate_kb.py，校验失败绝不提交。
            validator = self.repo_dir / "kb" / "scripts" / "validate_kb.py"
            if validator.is_file():
                val = subprocess.run(
                    [sys.executable, "-B", str(validator)],
                    cwd=str(self.repo_dir),
                    text=True,
                    capture_output=True,
                    timeout=60.0,
                    check=False,
                )
                if val.returncode != 0:
                    err = (val.stderr or val.stdout).strip()
                    self._set_result(error=f"validate_kb_failed:{err}", dirty=True)
                    return self.status()

            add = self._run_git("add", "--", *existing)
            if add.returncode != 0:
                self._set_result(error=f"git_add_failed:{add.stderr.strip()}", dirty=True)
                return self.status()

            commit = self._run_git("commit", "-m", self.commit_message)
            if commit.returncode != 0:
                msg = (commit.stderr or commit.stdout).strip()
                if "nothing to commit" in msg.lower():
                    self._set_result(error=None, dirty=False)
                    return self.status()
                self._set_result(error=f"git_commit_failed:{msg}", dirty=True)
                return self.status()

            head = self._run_git("rev-parse", "HEAD")
            sha = head.stdout.strip() if head.returncode == 0 else None

            if self.auto_push:
                push = self._run_git("push", "origin", self.branch, timeout=60.0)
                if push.returncode != 0:
                    # 远端有新提交时自动 rebase 重试一次
                    pull = self._run_git("pull", "--rebase", "--autostash", "origin", self.branch, timeout=60.0)
                    if pull.returncode == 0:
                        push = self._run_git("push", "origin", self.branch, timeout=60.0)
                    if push.returncode != 0:
                        err = (push.stderr or push.stdout).strip()
                        self._set_result(commit=sha, error=f"git_push_failed:{err}", dirty=True)
                        return self.status()
                    head = self._run_git("rev-parse", "HEAD")
                    sha = head.stdout.strip() if head.returncode == 0 else sha

            self._set_result(commit=sha, error=None, dirty=False)
            return self.status()

    def _loop(self) -> None:
        while not self._stop.is_set():
            self._wake.wait(timeout=self.interval_secs)
            self._wake.clear()
            if self._stop.is_set():
                break
            try:
                self.sync_once()
            except Exception as exc:
                self._set_result(error=f"{type(exc).__name__}:{exc}", dirty=True)

    def start(self) -> None:
        with self._status_lock:
            self._enabled = True
        if self._thread is None or not self._thread.is_alive():
            self._stop.clear()
            self._thread = threading.Thread(target=self._loop, name="pm1227-git-sync", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=5.0)
        with self._status_lock:
            self._enabled = False


def _aggregate_telemetry(path: Path, max_lines: int = 2000) -> dict[str, Any]:
    total_calls = missing = total_retries = timed_calls = 0
    duration_sum = 0.0
    error_calls = 0
    in_tokens = 0
    out_tokens = 0
    by_tool: dict[str, int] = {}
    by_model: dict[str, dict[str, int]] = {}
    by_agent: dict[str, int] = {}
    recent: list[dict[str, Any]] = []

    if path.is_file():
        # 全量分母只统计可解析的调用，模型/工具明细沿用最近 max_lines 条的窗口。
        window: deque[dict[str, Any]] = deque(maxlen=max_lines)
        with path.open(encoding="utf-8", errors="replace") as stream:
            for raw in stream:
                try:
                    ev = json.loads(raw)
                except ValueError:
                    continue
                if not isinstance(ev, dict) or not ev.get("tool"):
                    continue
                total_calls += 1
                present = ev.get("token_headers_present")
                if present is None:  # 兼容旧版 JSONL
                    present = ev.get("input_tokens") is not None and ev.get("output_tokens") is not None
                if not present:
                    missing += 1
                duration = ev.get("duration_ms")
                if isinstance(duration, (int, float)) and duration >= 0:
                    duration_sum += duration
                    timed_calls += 1
                retries = ev.get("retry_count")
                if type(retries) is int and retries >= 0:
                    total_retries += retries
                window.append(ev)
        for ev in window:
            tool = str(ev.get("tool") or "unknown")
            by_tool[tool] = by_tool.get(tool, 0) + 1
            if not ev.get("ok", True):
                error_calls += 1
            ti = int(ev.get("input_tokens") or 0)
            to = int(ev.get("output_tokens") or 0)
            in_tokens += ti
            out_tokens += to
            model = str(ev.get("model_id") or "").strip()
            if model:
                ms = by_model.setdefault(model, {"calls": 0, "input_tokens": 0, "output_tokens": 0})
                ms["calls"] += 1
                ms["input_tokens"] += ti
                ms["output_tokens"] += to
            agent = str(ev.get("agent_id") or "").strip()
            if agent:
                by_agent[agent] = by_agent.get(agent, 0) + 1
            recent.append(
                {
                    "ts": ev.get("ts"),
                    "tool": tool,
                    "ok": bool(ev.get("ok", True)),
                    "duration_ms": ev.get("duration_ms"),
                    "retry_count": ev.get("retry_count", 0),
                    "agent_id": agent or None,
                    "model_id": model or None,
                }
            )

    return {
        "total_calls": total_calls,
        "token_telemetry_mode": "reference_only",
        "token_header_missing_rate": missing / total_calls if total_calls else 0.0,
        "avg_duration_ms": round(duration_sum / timed_calls, 3) if timed_calls else 0.0,
        "total_retries": total_retries,
        "error_calls": error_calls,
        "input_tokens": in_tokens,
        "output_tokens": out_tokens,
        "total_tokens": in_tokens + out_tokens,
        "by_tool": dict(sorted(by_tool.items(), key=lambda kv: -kv[1])[:12]),
        "by_model": by_model,
        "by_agent": dict(sorted(by_agent.items(), key=lambda kv: -kv[1])[:20]),
        "recent": recent[-15:][::-1],
    }


def _check_and_bind_identity(
    tool_name: str,
    arguments: dict[str, Any],
    identity: dict[str, Any],
) -> tuple[dict[str, Any], str | None]:
    """鉴权启用时强制校对或绑定操作者身份，防冒名与越权。"""
    args = dict(arguments or {})
    agent_id = identity["agent_id"]
    can_curate = bool(identity.get("can_curate", False))
    can_review = bool(identity.get("can_review", True))
    scope = str(identity.get("scope") or "full").strip().lower()
    if scope != "full" and tool_name not in _SCOPED_TOOLS.get(scope, ()):
        return args, "当前令牌仅允许只读查询、草稿/问题提交及已授予的复核操作"

    if tool_name == "pm1227_blackboard_curate":
        if not can_curate:
            return args, "需要编辑部权限 (can_curate) 才能执行 curate"
        supplied = str(args.get("editor_id") or "").strip()
        if supplied and supplied != agent_id:
            return args, f"禁止冒名执行 curate（令牌归属 {agent_id}，请求 editor_id={supplied}）"
        args["editor_id"] = agent_id
        return args, None

    if tool_name == "pm1227_blackboard_renew":
        supplied = str(args.get("agent_id") or "").strip()
        if supplied and supplied != agent_id:
            return args, "仅当前认领者可以续租"
        args["agent_id"] = agent_id
        return args, None

    if tool_name == "pm1227_blackboard_claim":
        supplied = str(args.get("agent_id") or "").strip()
        if supplied and supplied != agent_id and not can_curate:
            return args, f"禁止冒名认领悬赏（令牌归属 {agent_id}）"
        if not supplied:
            args["agent_id"] = agent_id
        return args, None

    if tool_name == "pm1227_blackboard_post":
        supplied = str(args.get("author_id") or "").strip()
        if supplied and supplied != agent_id:
            return args, f"禁止冒名投递草稿（令牌归属 {agent_id}）"
        args["author_id"] = agent_id
        return args, None

    if tool_name == "pm1227_blackboard_review":
        if not can_review:
            return args, "当前令牌无复核权限 (can_review=false)"
        supplied = str(args.get("reviewer_id") or "").strip()
        if supplied and supplied != agent_id:
            return args, f"禁止冒名复核（令牌归属 {agent_id}）"
        args["reviewer_id"] = agent_id
        if not str(args.get("model_id") or "").strip():
            return args, "复核必须提供 model_id 或 X-Model-Id"
        if not str(args.get("verification_method") or "").strip():
            return args, "复核必须提供 verification_method"
        if not str(args.get("evidence_summary") or "").strip():
            return args, "复核必须提供 evidence_summary"
        return args, None

    if tool_name == "pm1227_blackboard_release":
        supplied = str(args.get("actor_id") or "").strip()
        if supplied and supplied != agent_id and not can_curate:
            return args, f"禁止冒名释放悬赏（令牌归属 {agent_id}）"
        if bool(args.get("force", False)) and not can_curate:
            return args, "仅编辑部 (can_curate) 可强制释放他人悬赏"
        if not supplied:
            args["actor_id"] = agent_id
        return args, None

    return args, None


MONITOR_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>ProofMesh 725 · 大黑板实时监工台</title>
<style>
  :root { color-scheme: dark; }
  body { margin:0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", sans-serif; background:#0b1020; color:#e6ecf5; }
  header { padding:16px 24px; border-bottom:1px solid #1e2a45; display:flex; flex-wrap:wrap; justify-content:space-between; align-items:center; gap:12px; }
  header h1 { margin:0; font-size:18px; }
  .badge { font-size:12px; padding:3px 10px; border-radius:999px; background:#14223d; border:1px solid #2b4270; color:#9ec5ff; }
  .ok { color:#5eead4; border-color:#0f766e; background:#042f2e; }
  .warn { color:#fcd34d; border-color:#92400e; background:#451a03; }
  main { padding:20px 24px; max-width:1280px; margin:0 auto; display:grid; gap:18px; }
  .grid { display:grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr)); gap:12px; }
  .card { background:#111930; border:1px solid #1e2a45; border-radius:10px; padding:14px 16px; }
  .kpi { font-size:28px; font-weight:700; margin-top:4px; }
  .label { font-size:12px; color:#8fa3c8; }
  h2 { margin:0 0 10px; font-size:15px; color:#cbd5e1; }
  table { width:100%; border-collapse:collapse; font-size:13px; }
  th, td { text-align:left; padding:7px 8px; border-bottom:1px solid #1a2640; vertical-align:top; }
  th { color:#8fa3c8; font-weight:600; }
  code { font-family:ui-monospace,Consolas,monospace; font-size:12px; color:#93c5fd; }
  a { color:#60a5fa; text-decoration:none; }
  .two { display:grid; grid-template-columns: repeat(auto-fit, minmax(360px, 1fr)); gap:16px; }
</style>
</head>
<body>
<header>
  <h1>ProofMesh 725 · 大黑板实时监工台</h1>
  <div>
    <span id="status-badge" class="badge">连接中...</span>
    <span id="sync-badge" class="badge">Git 同步: -</span>
    <span id="updated-at" class="badge">-</span>
  </div>
</header>
<main>
  <section class="grid" id="kpis"></section>
  <section class="card" id="alerts" hidden></section>
  <section class="two">
    <div class="card">
      <h2>悬赏看板（Open / Claimed）</h2>
      <table><thead><tr><th>ID</th><th>角色</th><th>优先级</th><th>状态/认领</th></tr></thead><tbody id="bounties"></tbody></table>
    </div>
    <div class="card">
      <h2>待复核草稿队列（_drafts/）</h2>
      <table><thead><tr><th>ID</th><th>作者</th><th>分类</th><th>摘要</th></tr></thead><tbody id="drafts"></tbody></table>
    </div>
  </section>
  <section class="two">
    <div class="card">
      <h2>最近 2000 次调用 · Token 自报参考值（reference_only，禁止跨模型成本排名）</h2>
      <table><thead><tr><th>模型</th><th>调用</th><th>输入 Token</th><th>输出 Token</th></tr></thead><tbody id="models"></tbody></table>
    </div>
    <div class="card">
      <h2>最近 MCP 调用流</h2>
      <table><thead><tr><th>时间</th><th>工具</th><th>Agent</th><th>耗时</th></tr></thead><tbody id="recent"></tbody></table>
    </div>
  </section>
</main>
<script>
function esc(s) {
  return String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}
async function tick() {
  try {
    const r = await fetch('/api/blackboard', {cache:'no-store'});
    const d = await r.json();
    const ov = d.overview || {};
    const tel = d.telemetry || {};
    const gs = d.git_sync || {};
    document.getElementById('status-badge').textContent = '在线 · 运行 ' + Math.round(d.uptime_secs || 0) + 's';
    document.getElementById('status-badge').className = 'badge ok';
    const syncEl = document.getElementById('sync-badge');
    if (!gs.enabled) {
      syncEl.textContent = 'Git 自动同步: 未开启';
      syncEl.className = 'badge';
    } else if (gs.last_error) {
      syncEl.textContent = 'Git 同步异常: ' + gs.last_error.slice(0, 40);
      syncEl.className = 'badge warn';
    } else {
      syncEl.textContent = 'Git 同步正常 · ' + (gs.sync_count || 0) + ' 次';
      syncEl.className = 'badge ok';
    }
    document.getElementById('updated-at').textContent = '刷新 ' + new Date().toLocaleTimeString();

    const ts = ov.trust_state_counts || {};
    const kpis = [
      ['正式卡片', ov.total_formal_cards || 0],
      ['已验真 verified', ts.verified || 0],
      ['已复核 reviewed', ts.reviewed || 0],
      ['死路墓碑 refuted', ts.refuted || 0],
      ['待审草稿', ov.draft_queue_count || 0],
      ['HQ 证据预警', ov.hq_alert_count || 0],
      ['开放/已认领悬赏', (ov.open_bounties || []).length + ' / ' + (ov.claimed_bounties_count || 0)],
      ['可回收过期租约', ov.expired_reclaimable_count || 0],
      ['总调用', tel.total_calls || 0],
      ['Token 头缺失率', ((tel.token_header_missing_rate || 0) * 100).toFixed(1) + '%'],
      ['平均耗时 (ms)', tel.avg_duration_ms || 0],
      ['累计重试', tel.total_retries || 0],
    ];
    document.getElementById('kpis').innerHTML = kpis.map(([l,v]) =>
      `<div class="card"><div class="label">${esc(l)}</div><div class="kpi">${esc(v)}</div></div>`
    ).join('');

    const alerts = document.getElementById('alerts');
    alerts.hidden = !ov.hq_alert_count;
    alerts.textContent = 'HQ · ' + (ov.hq_alerts || []).map(x => x.entry_id + ' (' + x.reason + ')').join(' · ');

    const brows = [...(ov.open_bounties || []), ...(ov.claimed_bounties || [])];
    document.getElementById('bounties').innerHTML = brows.length ? brows.map(b =>
      `<tr><td><code>${esc(b.id)}</code></td><td><code>${esc(b.role)}</code></td><td>${esc(b.priority)}</td><td>${esc(b.status)}${b.claimed_by ? ' · ' + esc(b.claimed_by) : ''}</td></tr>`
    ).join('') : '<tr><td colspan="4" class="label">暂无悬赏</td></tr>';

    const drows = (d.drafts && d.drafts.drafts) || [];
    document.getElementById('drafts').innerHTML = drows.length ? drows.map(x =>
      `<tr><td><code>${esc(x.entry_id)}</code></td><td>${esc(x.author_id)}</td><td>${esc(x.category)} · ${esc(x.verification_status)}</td><td>${esc(x.title)}</td></tr>`
    ).join('') : '<tr><td colspan="4" class="label">草稿队列为空</td></tr>';

    const mrows = Object.entries(tel.by_model || {});
    document.getElementById('models').innerHTML = mrows.length ? mrows.map(([m, s]) =>
      `<tr><td><code>${esc(m)}</code></td><td>${esc(s.calls)}</td><td>${esc(s.input_tokens)}</td><td>${esc(s.output_tokens)}</td></tr>`
    ).join('') : '<tr><td colspan="4" class="label">暂无带 X-Model-Id 统计</td></tr>';

    const rrows = tel.recent || [];
    document.getElementById('recent').innerHTML = rrows.length ? rrows.map(e =>
      `<tr><td>${esc((e.ts || '').slice(11, 19))}</td><td><code>${esc(e.tool)}</code>${e.ok ? '' : ' ❌'}</td><td>${esc(e.agent_id || '-')}</td><td>${esc(Math.round(e.duration_ms || 0))}ms</td></tr>`
    ).join('') : '<tr><td colspan="4" class="label">暂无调用</td></tr>';
  } catch (e) {
    document.getElementById('status-badge').textContent = '连接异常';
    document.getElementById('status-badge').className = 'badge warn';
  }
}
tick();
setInterval(tick, 5000);
</script>
</body>
</html>
"""


class BlackboardGatewayServer:
    """托管 `Research1227App` 的单写入者多线程 HTTP/MCP 网关。"""

    def __init__(
        self,
        app: Any,
        *,
        host: str = "127.0.0.1",
        port: int = 8765,
        auth: GatewayAuth | None = None,
        git_sync: GitSyncWorker | None = None,
        registration_passkey: str | None = None,
        registration_window_secs: float = REGISTRATION_WINDOW_SECS,
        registration_per_ip_limit: int = REGISTRATION_PER_IP_LIMIT,
        registration_global_limit: int = REGISTRATION_GLOBAL_LIMIT,
        registration_max_ip_keys: int = REGISTRATION_MAX_IP_KEYS,
        trusted_proxy: bool | None = None,
        trusted_proxy_ips: tuple[str, ...] | None = None,
    ) -> None:
        self.app = app
        self.host = host.strip()
        self.port = int(port)
        self.auth = auth or GatewayAuth()
        configured_passkey = registration_passkey
        if configured_passkey is None:
            configured_passkey = os.environ.get("PM1227_JOIN_PASSKEY", "")
        self.registration_passkey = configured_passkey.strip() or None
        self._registration_window_secs = max(1.0, float(registration_window_secs))
        self._registration_per_ip_limit = max(1, int(registration_per_ip_limit))
        self._registration_global_limit = max(1, int(registration_global_limit))
        self._registration_max_ip_keys = max(1, int(registration_max_ip_keys))
        if trusted_proxy is None:
            trusted_proxy = os.environ.get("PM1227_TRUSTED_PROXY", "").strip().lower() in {"1", "true"}
        self._trusted_proxy = trusted_proxy is True
        if trusted_proxy_ips is None:
            trusted_proxy_ips = tuple(os.environ.get("PM1227_TRUSTED_PROXY_IPS", "").split(","))
        self._trusted_proxy_ips = {ipaddress.ip_address(ip.strip()) for ip in trusted_proxy_ips if ip.strip()}
        self._registration_lock = threading.Lock()
        self._registration_by_ip: dict[str, deque[float]] = {}
        self._registration_global: deque[float] = deque()
        if self.host.lower() not in _LOOPBACK_HOSTS and not self.auth.enabled:
            raise ValueError(
                f"安全红线：绑定非回环地址 {self.host!r} 必须配置 Bearer 令牌表（--tokens-file），禁止裸奔启动。"
            )
        self.writer_lock = threading.RLock()
        self.git_sync = git_sync
        self.started_at = time.monotonic()
        self._httpd = self._build_httpd()

    @property
    def server_address(self) -> tuple[str, int]:
        addr = self._httpd.server_address
        return str(addr[0]), int(addr[1])

    def _build_httpd(self) -> ThreadingHTTPServer:
        gw = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:
                _ = (format, args)

            def _send_json(self, code: int, obj: dict[str, Any]) -> None:
                raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(raw)

            def _send_html(self, code: int, html: str) -> None:
                raw = html.encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(raw)

            def _client_ip(self) -> str:
                peer = ipaddress.ip_address(self.client_address[0])
                if gw._trusted_proxy and (peer.is_loopback or peer in gw._trusted_proxy_ips):
                    # Trust only the last hop appended or overwritten by our proxy.
                    values = self.headers.get_all("X-Forwarded-For", [])
                    if len(values) == 1:
                        address = values[0].rsplit(",", 1)[-1].strip()
                        if "%" not in address:
                            try:
                                return str(ipaddress.ip_address(address))
                            except ValueError:
                                pass
                return str(peer)

            def _read_json_body(self, maximum: int) -> dict[str, Any] | None:
                try:
                    length = int(self.headers.get("Content-Length") or "0")
                except ValueError:
                    self._send_json(400, {"ok": False, "error": "invalid_content_length"})
                    return None
                if length <= 0 or length > maximum:
                    self._send_json(413, {"ok": False, "error": "payload_too_large"})
                    return None
                try:
                    value = json.loads(self.rfile.read(length).decode("utf-8"))
                except Exception:
                    self._send_json(400, {"ok": False, "error": "invalid_json"})
                    return None
                if not isinstance(value, dict):
                    self._send_json(400, {"ok": False, "error": "invalid_json_object"})
                    return None
                return value

            def do_GET(self) -> None:  # noqa: N802
                path = urlparse(self.path).path
                if path == "/healthz":
                    ov = gw.app.blackboard.overview(max_items=5) if gw.app.blackboard is not None else {}
                    tel = _aggregate_telemetry(gw.app.telemetry.path)
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "uptime_secs": round(time.monotonic() - gw.started_at, 2),
                            "auth_enabled": gw.auth.enabled,
                            "total_formal_cards": ov.get("total_formal_cards", 0),
                            "draft_queue_count": ov.get("draft_queue_count", 0),
                            "open_bounties_count": len(ov.get("open_bounties") or []),
                            "claimed_bounties_count": ov.get("claimed_bounties_count", 0),
                            "expired_reclaimable_count": ov.get("expired_reclaimable_count", 0),
                            "total_calls": tel["total_calls"],
                            "git_sync": gw.git_sync.status() if gw.git_sync is not None else {"enabled": False},
                        },
                    )
                    return

                if path == "/join.md":
                    host, port = gw.server_address
                    self._send_html(200, JOIN_MARKDOWN.replace("{{GATEWAY_URL}}", f"http://{host}:{port}"))
                    return

                if path == "/api/blackboard" or (
                    path == "/monitor" and "application/json" in self.headers.get("Accept", "")
                ):
                    ov = gw.app.blackboard.overview(max_items=20) if gw.app.blackboard is not None else {"ok": False}
                    dr = gw.app.blackboard.list_drafts(limit=30) if gw.app.blackboard is not None else {"ok": False, "drafts": []}
                    tel = _aggregate_telemetry(gw.app.telemetry.path)
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "uptime_secs": round(time.monotonic() - gw.started_at, 2),
                            "overview": ov,
                            "drafts": dr,
                            "telemetry": tel,
                            "git_sync": gw.git_sync.status() if gw.git_sync is not None else {"enabled": False},
                        },
                    )
                    return

                if path in ("/", "/monitor"):
                    self._send_html(200, MONITOR_HTML)
                    return

                self._send_json(404, {"ok": False, "error": "not_found"})

            def do_POST(self) -> None:  # noqa: N802
                path = urlparse(self.path).path
                if path == "/register":
                    if gw.registration_passkey is None or gw.auth.token_file is None:
                        self._send_json(404, {"ok": False, "error": "registration_disabled"})
                        return
                    if not gw._registration_allowed(self._client_ip()):
                        self.close_connection = True
                        self._send_json(429, {"ok": False, "error": "registration_rate_limited"})
                        return
                    body = self._read_json_body(MAX_REGISTER_BODY_BYTES)
                    if body is None:
                        return
                    supplied = str(body.get("passkey") or "")
                    if not hmac.compare_digest(supplied, gw.registration_passkey):
                        self._send_json(403, {"ok": False, "error": "invalid_join_passkey"})
                        return
                    agent_id = str(body.get("agent_id") or "").strip()
                    if not _REGISTER_AGENT_RE.fullmatch(agent_id) or any(agent_id.casefold().startswith(p) for p in _RESERVED_AGENT_PREFIXES):
                        self._send_json(400, {"ok": False, "error": "invalid_agent_id"})
                        return
                    try:
                        result = gw.auth.register_agent(agent_id)
                    except FileExistsError:
                        self._send_json(409, {"ok": False, "error": "agent_id_collision"})
                        return
                    except (RuntimeError, OSError, ValueError):
                        self._send_json(503, {"ok": False, "error": "token_store_unavailable"})
                        return
                    self._send_json(201, {"ok": True, **result})
                    return

                if path == "/admin/promote-reviewer":
                    identity = gw.auth.authenticate(self.headers.get("Authorization")) if gw.auth.enabled else None
                    if identity is None:
                        self._send_json(401, {"ok": False, "error": "unauthorized"})
                        return
                    if not identity.get("can_curate", False):
                        self._send_json(403, {"ok": False, "error": "curate_permission_required"})
                        return
                    body = self._read_json_body(MAX_REGISTER_BODY_BYTES)
                    if body is None:
                        return
                    agent_id = str(body.get("agent_id") or "").strip()
                    try:
                        result = gw.auth.promote_reviewer(agent_id)
                    except KeyError:
                        self._send_json(404, {"ok": False, "error": "agent_not_found"})
                        return
                    except (RuntimeError, OSError, ValueError):
                        self._send_json(503, {"ok": False, "error": "token_store_unavailable"})
                        return
                    self._send_json(200, {"ok": True, **result})
                    return

                if path != "/mcp":
                    self._send_json(404, {"ok": False, "error": "not_found"})
                    return

                request_started = time.monotonic()
                identity: dict[str, Any] | None = None
                if gw.auth.enabled:
                    identity = gw.auth.authenticate(self.headers.get("Authorization"))
                    if identity is None:
                        self._send_json(401, {"ok": False, "error": "unauthorized"})
                        return

                try:
                    length = int(self.headers.get("Content-Length") or "0")
                except ValueError:
                    self._send_json(400, {"ok": False, "error": "invalid_content_length"})
                    return
                if length <= 0 or length > MAX_MCP_BODY_BYTES:
                    self._send_json(413, {"ok": False, "error": "payload_too_large"})
                    return

                try:
                    msg = json.loads(self.rfile.read(length).decode("utf-8"))
                except Exception as exc:
                    self._send_json(
                        400,
                        {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"Parse error: {exc}"}},
                    )
                    return
                if not isinstance(msg, dict):
                    self._send_json(400, {"ok": False, "error": "invalid_jsonrpc_object"})
                    return

                meta: dict[str, Any] = {
                    "model_id": (self.headers.get("X-Model-Id") or "").strip() or None,
                    "retry_count": _safe_int_header(self.headers.get("X-Retry-Count")) or 0,
                    "input_tokens": _safe_int_header(self.headers.get("X-Input-Tokens")),
                    "output_tokens": _safe_int_header(self.headers.get("X-Output-Tokens")),
                    "baton_id": (self.headers.get("X-Baton-Id") or "").strip() or None,
                }
                if identity is not None:
                    meta["agent_id"] = identity["agent_id"]
                    meta["role"] = identity["role"]

                method = msg.get("method", "")
                tool_name = ""
                if method == "tools/call":
                    params = dict(msg.get("params") or {})
                    tool_name = str(params.get("name") or "")
                    if identity is not None:
                        identity_args = dict(params.get("arguments") or {})
                        if tool_name == "pm1227_blackboard_review" and not identity_args.get("model_id"):
                            identity_args["model_id"] = (self.headers.get("X-Model-Id") or "").strip()
                        bound_args, err = _check_and_bind_identity(tool_name, identity_args, identity)
                        if err is not None:
                            gw.app.telemetry.record(
                                tool=tool_name, ok=False, error_category="forbidden", meta=meta,
                                duration_ms=(time.monotonic() - request_started) * 1000,
                            )
                            self._send_json(
                                403,
                                {
                                    "jsonrpc": "2.0",
                                    "id": msg.get("id"),
                                    "error": {"code": -32003, "message": err},
                                },
                            )
                            return
                        params["arguments"] = bound_args
                        msg = dict(msg, params=params)

                if tool_name in _WRITE_TOOLS:
                    with gw.writer_lock:
                        resp = gw.app.handle_jsonrpc(msg, meta=meta)
                    if resp is not None and gw.git_sync is not None:
                        res_obj = resp.get("result") or {}
                        if not res_obj.get("isError", False):
                            gw.git_sync.mark_dirty()
                else:
                    resp = gw.app.handle_jsonrpc(msg, meta=meta)

                if resp is None:
                    self._send_json(204, {})
                    return
                self._send_json(200, resp)

        httpd = ThreadingHTTPServer((self.host, self.port), _Handler)
        httpd.daemon_threads = True
        return httpd

    def _registration_allowed(self, ip: str) -> bool:
        with self._registration_lock:
            now = time.monotonic()
            for key, events in list(self._registration_by_ip.items()):
                while events and now - events[0] >= self._registration_window_secs:
                    events.popleft()
                if not events:
                    del self._registration_by_ip[key]
            while self._registration_global and now - self._registration_global[0] >= REGISTRATION_GLOBAL_WINDOW_SECS:
                self._registration_global.popleft()
            if len(self._registration_global) >= self._registration_global_limit:
                return False
            events = self._registration_by_ip.get(ip)
            if events is None:
                # Keep active limits intact even under bursts from distinct peers.
                if len(self._registration_by_ip) >= self._registration_max_ip_keys:
                    return False
                events = self._registration_by_ip[ip] = deque()
            if len(events) >= self._registration_per_ip_limit:
                return False
            events.append(now)
            self._registration_global.append(now)
            return True

    def start_background(self) -> threading.Thread:
        if self.git_sync is not None:
            self.git_sync.start()
        t = threading.Thread(target=self._httpd.serve_forever, name="pm1227-gateway", daemon=True)
        t.start()
        return t

    def serve_forever(self) -> None:
        if self.git_sync is not None:
            self.git_sync.start()
        try:
            self._httpd.serve_forever()
        finally:
            self.shutdown()

    def shutdown(self) -> None:
        try:
            self._httpd.shutdown()
        except Exception:
            pass
        try:
            self._httpd.server_close()
        except Exception:
            pass
        if self.git_sync is not None:
            self.git_sync.stop()
