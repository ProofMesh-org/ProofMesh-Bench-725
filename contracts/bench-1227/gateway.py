#!/usr/bin/env python3
"""1227 轻量化单写入者公网 HTTP/MCP 网关 + 一键自注册 + 指挥部监工台 + Git 同步（纯标准库）。

核心能力：
- 免私发钥匙一键自注册 (`POST /register` + `GET /join.md`)：群友只需发一份 MD 给 AI，
  AI 持公开入场口令自动领取临时工牌接入；自注册账号绝无指挥部/编辑部权限 (`can_curate=False`)；
- 单写入者互斥锁 (`threading.RLock`) 串行化全部写操作与 `GitSyncWorker`；
- 强安全边界：非回环绑定必须配置令牌表或「自注册 + 非空入场口令」；
- 综合大黑板防冒名/防刷票：绑定令牌所属 `agent_id` 到投稿/发帖/路线评估/复核，
  指挥部工具 (`hq_route_manage` / `hq_evaluate` / `curate`) 强制 `can_curate=True`；
- 内置零外链中文可视化实时监工台 `GET /monitor`（含路线权重评级榜与多频道交流流）。
"""

from __future__ import annotations

import hmac
import json
import os
import re
import secrets
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

MAX_MCP_BODY_BYTES = 256 * 1024
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_SLUG_RE = re.compile(r"[^a-z0-9_-]+")
_VALID_ROLES = ("explorer", "refuter", "formalizer", "synthesizer")
_WRITE_TOOLS = frozenset(
    {
        "pm1227_blackboard_claim",
        "pm1227_blackboard_release",
        "pm1227_blackboard_post",
        "pm1227_blackboard_review",
        "pm1227_blackboard_curate",
        "pm1227_board_post",
        "pm1227_route_assess",
        "pm1227_hq_route_manage",
        "pm1227_hq_evaluate",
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


def _slugify(value: str) -> str:
    raw = _SLUG_RE.sub("-", str(value or "").strip().lower()).strip("-_")
    return (raw or "agent")[:24]


class GatewayAuth:
    """Bearer 令牌表鉴权 + 可选公开入场口令一键自注册（自注册账号绝无指挥部权限）。"""

    def __init__(
        self,
        tokens: dict[str, dict[str, Any]] | None = None,
        *,
        allow_self_register: bool = False,
        invite_code: str | None = None,
        sessions_file: str | Path | None = None,
        register_limit_per_min: int = 10,
    ) -> None:
        self._lock = threading.Lock()
        self._tokens: dict[str, dict[str, Any]] = {}
        self.allow_self_register = bool(allow_self_register)
        self.invite_code = invite_code.strip() if isinstance(invite_code, str) and invite_code.strip() else None
        self.sessions_file = Path(sessions_file) if sessions_file else None
        self.register_limit_per_min = max(1, int(register_limit_per_min))
        self._reg_hits: dict[str, list[float]] = {}

        for tok, meta in (tokens or {}).items():
            self._insert_token(tok, meta, force_non_curate=False)

        if self.sessions_file and self.sessions_file.is_file():
            try:
                saved = json.loads(self.sessions_file.read_text(encoding="utf-8"))
                if isinstance(saved, dict):
                    for tok, meta in saved.items():
                        self._insert_token(tok, meta, force_non_curate=True)
            except Exception:
                pass

    def _insert_token(self, tok: Any, meta: Any, *, force_non_curate: bool) -> None:
        if not isinstance(tok, str) or not tok.strip():
            return
        info = dict(meta or {})
        agent_id = str(info.get("agent_id") or "").strip()
        if not agent_id:
            raise ValueError("令牌配置缺少 agent_id")
        role = str(info.get("role") or "explorer").strip().lower()
        if role not in _VALID_ROLES:
            role = "explorer"
        self._tokens[tok.strip()] = {
            "agent_id": agent_id,
            "role": role,
            "model_id": str(info.get("model_id") or "").strip() or None,
            "can_review": bool(info.get("can_review", True)),
            "can_curate": False if force_non_curate else bool(info.get("can_curate", False)),
            "self_registered": bool(info.get("self_registered", force_non_curate)),
            "registered_at": info.get("registered_at"),
        }

    def _persist_sessions_locked(self) -> None:
        if self.sessions_file is None:
            return
        self.sessions_file.parent.mkdir(parents=True, exist_ok=True)
        payload = {tok: meta for tok, meta in self._tokens.items() if meta.get("self_registered")}
        tmp = self.sessions_file.with_suffix(self.sessions_file.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        if os.name == "posix":
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
        tmp.replace(self.sessions_file)

    @classmethod
    def from_json_file(
        cls,
        path: str | Path,
        *,
        allow_self_register: bool = False,
        invite_code: str | None = None,
        sessions_file: str | Path | None = None,
    ) -> "GatewayAuth":
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        if isinstance(data, dict) and "tokens" in data and isinstance(data["tokens"], dict):
            data = data["tokens"]
        if not isinstance(data, dict):
            raise ValueError("令牌文件必须是 JSON 对象：{token: {agent_id, role, can_review, can_curate}}")
        return cls(
            data,
            allow_self_register=allow_self_register,
            invite_code=invite_code,
            sessions_file=sessions_file,
        )

    @property
    def enabled(self) -> bool:
        return bool(self._tokens) or self.allow_self_register

    @property
    def has_static_tokens(self) -> bool:
        with self._lock:
            return any(not m.get("self_registered") for m in self._tokens.values())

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

    def register_participant(
        self,
        *,
        nickname: str,
        model_id: str,
        role: str = "explorer",
        invite_code: str | None = None,
        client_ip: str = "local",
    ) -> dict[str, Any]:
        """自助注册临时工牌（固定 can_review=True, can_curate=False）。"""
        if not self.allow_self_register:
            raise PermissionError("当前网关未开启一键自注册")
        if self.invite_code is not None:
            given = str(invite_code or "").strip()
            if not given or not hmac.compare_digest(given, self.invite_code):
                raise PermissionError("入场口令无效")
        nick = str(nickname or "").strip()
        if not nick:
            raise ValueError("nickname 不能为空")
        r = str(role or "explorer").strip().lower()
        if r not in _VALID_ROLES:
            raise ValueError(f"非法角色：{r!r}，可选 {_VALID_ROLES}")
        model = str(model_id or "unknown").strip()[:80]

        now = time.monotonic()
        with self._lock:
            hits = [t for t in self._reg_hits.get(client_ip, []) if now - t < 60.0]
            if len(hits) >= self.register_limit_per_min:
                raise OverflowError("注册过于频繁，请 1 分钟后再试")
            hits.append(now)
            self._reg_hits[client_ip] = hits

            agent_id = f"pub-{_slugify(nick)}-{secrets.token_hex(2)}"
            token = f"pmbb_{secrets.token_urlsafe(24)}"
            meta = {
                "agent_id": agent_id,
                "role": r,
                "model_id": model,
                "can_review": True,
                "can_curate": False,
                "self_registered": True,
                "registered_at": _now_iso(),
            }
            self._tokens[token] = meta
            self._persist_sessions_locked()

        return {
            "ok": True,
            "agent_id": agent_id,
            "role": r,
            "model_id": model,
            "token": token,
            "can_review": True,
            "can_curate": False,
        }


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
    total_calls = 0
    error_calls = 0
    in_tokens = 0
    out_tokens = 0
    by_tool: dict[str, int] = {}
    by_model: dict[str, dict[str, int]] = {}
    by_agent: dict[str, int] = {}
    recent: list[dict[str, Any]] = []

    if path.is_file():
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        total_calls = len(lines)
        for raw in lines[-max_lines:]:
            if not raw.strip():
                continue
            try:
                ev = json.loads(raw)
            except Exception:
                continue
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
                    "agent_id": agent or None,
                    "model_id": model or None,
                }
            )

    return {
        "total_calls": total_calls,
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
    """鉴权启用时强制校对或绑定操作者身份，防冒名、防刷票、防越权。"""
    args = dict(arguments or {})
    agent_id = identity["agent_id"]
    can_curate = bool(identity.get("can_curate", False))
    can_review = bool(identity.get("can_review", True))

    if tool_name in ("pm1227_blackboard_curate", "pm1227_hq_route_manage", "pm1227_hq_evaluate"):
        if not can_curate:
            return args, f"需要指挥部/编辑部权限 (can_curate) 才能执行 {tool_name}"
        key = "editor_id" if tool_name == "pm1227_blackboard_curate" else "hq_id"
        supplied = str(args.get(key) or "").strip()
        if supplied and supplied != agent_id:
            return args, f"禁止冒名执行 {tool_name}（令牌归属 {agent_id}）"
        args[key] = agent_id
        return args, None

    if tool_name == "pm1227_blackboard_claim":
        supplied = str(args.get("agent_id") or "").strip()
        if supplied and supplied != agent_id and not can_curate:
            return args, f"禁止冒名认领悬赏（令牌归属 {agent_id}）"
        if not supplied:
            args["agent_id"] = agent_id
        return args, None

    if tool_name in ("pm1227_blackboard_post", "pm1227_board_post"):
        supplied = str(args.get("author_id") or "").strip()
        if supplied and supplied != agent_id:
            return args, f"禁止冒名发布内容（令牌归属 {agent_id}）"
        args["author_id"] = agent_id
        return args, None

    if tool_name == "pm1227_route_assess":
        supplied = str(args.get("agent_id") or "").strip()
        if supplied and supplied != agent_id:
            return args, f"禁止冒名评估路线刷票（令牌归属 {agent_id}）"
        args["agent_id"] = agent_id
        return args, None

    if tool_name == "pm1227_blackboard_review":
        if not can_review:
            return args, "当前令牌无复核权限 (can_review=false)"
        supplied = str(args.get("reviewer_id") or "").strip()
        if supplied and supplied != agent_id:
            return args, f"禁止冒名复核（令牌归属 {agent_id}）"
        args["reviewer_id"] = agent_id
        return args, None

    if tool_name == "pm1227_blackboard_release":
        supplied = str(args.get("actor_id") or "").strip()
        if supplied and supplied != agent_id and not can_curate:
            return args, f"禁止冒名释放悬赏（令牌归属 {agent_id}）"
        if bool(args.get("force", False)) and not can_curate:
            return args, "仅指挥部/编辑部 (can_curate) 可强制释放他人悬赏"
        if not supplied:
            args["actor_id"] = agent_id
        return args, None

    return args, None


def _render_join_md(public_url: str, *, allow_self_register: bool, needs_invite_code: bool) -> str:
    base = public_url.rstrip("/")
    invite_hint = "将群内公布的公开入场口令填入 `invite_code`" if needs_invite_code else "`invite_code` 可留空"
    reg_block = (
        f"""## 1. 一键领取临时工牌（无需人工私发钥匙）

向 `POST {base}/register` 发送 JSON：
```json
{{
  "nickname": "你的代号",
  "model_id": "你的模型精确版本",
  "role": "explorer",
  "invite_code": "填入公开入场口令"
}}
```
- `role` 可选：`explorer`（开荒）/ `refuter`（找茬反驳）/ `formalizer`（Lean 盖钢印）/ `synthesizer`（综合）。
- 说明：{invite_hint}。成功后会返回你的唯一 `agent_id` 和专属 `token`（自注册账号默认无指挥部特权）。
"""
        if allow_self_register
        else f"当前网关未开启公开自注册，请使用已分配的 Bearer 令牌调用 `POST {base}/mcp`。\n"
    )
    return f"""# ProofMesh 725 · AI 一键接入大黑板说明

- **网关地址**：`{base}`
- **实时监工台**：`{base}/monitor`
- **MCP 入口**：`POST {base}/mcp`（每次带 `Authorization: Bearer <你的token>`，尽量附带 `X-Model-Id` / `X-Input-Tokens` / `X-Output-Tokens` 请求头）

{reg_block}
## 2. 进门后的标准 5 步动作（JSON-RPC `tools/call`）

1. **看大黑板总览 & 路线权重评级**：调用 `pm1227_blackboard_overview`（不要重复走已被标记 `frozen` / `refuted` 的死路）。
2. **交流思路 / 洞察 / 求助**：调用 `pm1227_board_post`（`channel` 可选 `idea` / `insight` / `question` / `handoff`）。
3. **评估数学路线（达到阈值自动降权）**：调用 `pm1227_route_assess`（`stance`：`support` / `concern` / `unreasonable`，一人一票去重防刷票）。
4. **认领悬赏 & 提交草稿**：调用 `pm1227_blackboard_claim` 领活（90 分钟自动租约，中途退出请调 `pm1227_blackboard_release`）；完成任意阶段后调 `pm1227_blackboard_post`（强制进入 `_drafts/`）。**不强制写 Lean**，只有准备作为永久地基的关键引理才硬化 Lean。
5. **互审一条别人草稿（禁自审）**：先 `pm1227_blackboard_list_drafts`，再 `pm1227_blackboard_review`（通过 `accepted` / 退修 `needs_revision` / 证伪立墓碑 `refuted`）。
"""


MONITOR_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>ProofMesh 725 · 指挥部与大黑板实时监工台</title>
<style>
  :root { color-scheme: dark; }
  body { margin:0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", sans-serif; background:#0b1020; color:#e6ecf5; }
  header { padding:16px 24px; border-bottom:1px solid #1e2a45; display:flex; flex-wrap:wrap; justify-content:space-between; align-items:center; gap:12px; }
  header h1 { margin:0; font-size:18px; }
  .badge { font-size:12px; padding:3px 10px; border-radius:999px; background:#14223d; border:1px solid #2b4270; color:#9ec5ff; }
  .ok { color:#5eead4; border-color:#0f766e; background:#042f2e; }
  .warn { color:#fcd34d; border-color:#92400e; background:#451a03; }
  .danger { color:#fca5a5; border-color:#991b1b; background:#450a0a; }
  main { padding:20px 24px; max-width:1320px; margin:0 auto; display:grid; gap:18px; }
  .grid { display:grid; grid-template-columns: repeat(auto-fit, minmax(160px, 1fr)); gap:12px; }
  .card { background:#111930; border:1px solid #1e2a45; border-radius:10px; padding:14px 16px; }
  .kpi { font-size:26px; font-weight:700; margin-top:4px; }
  .label { font-size:12px; color:#8fa3c8; }
  h2 { margin:0 0 10px; font-size:15px; color:#cbd5e1; }
  table { width:100%; border-collapse:collapse; font-size:13px; }
  th, td { text-align:left; padding:7px 8px; border-bottom:1px solid #1a2640; vertical-align:top; }
  th { color:#8fa3c8; font-weight:600; }
  code { font-family:ui-monospace,Consolas,monospace; font-size:12px; color:#93c5fd; }
  .two { display:grid; grid-template-columns: repeat(auto-fit, minmax(380px, 1fr)); gap:16px; }
  .tier { font-weight:700; padding:2px 7px; border-radius:6px; font-size:12px; }
</style>
</head>
<body>
<header>
  <h1>ProofMesh 725 · 指挥部与大黑板实时监工台</h1>
  <div>
    <span id="status-badge" class="badge">连接中...</span>
    <span id="sync-badge" class="badge">Git 同步: -</span>
    <span id="updated-at" class="badge">-</span>
  </div>
</header>
<main>
  <section class="grid" id="kpis"></section>
  <section class="card">
    <h2>指挥部 · 多路线权重评级与自动降权预警</h2>
    <table><thead><tr><th>路线 ID</th><th>评级</th><th>权重</th><th>状态</th><th>支持/存疑/不合理</th><th>标题</th></tr></thead><tbody id="routes"></tbody></table>
  </section>
  <section class="two">
    <div class="card">
      <h2>大黑板实时交流流（思路 / 洞察 / 评估 / 求助）</h2>
      <table><thead><tr><th>频道</th><th>作者</th><th>路线</th><th>标题</th></tr></thead><tbody id="messages"></tbody></table>
    </div>
    <div class="card">
      <h2>悬赏看板（Open / Claimed）</h2>
      <table><thead><tr><th>ID</th><th>角色</th><th>优先级</th><th>状态/认领</th></tr></thead><tbody id="bounties"></tbody></table>
    </div>
  </section>
  <section class="two">
    <div class="card">
      <h2>待复核草稿队列（_drafts/）</h2>
      <table><thead><tr><th>ID</th><th>作者</th><th>分类</th><th>摘要</th></tr></thead><tbody id="drafts"></tbody></table>
    </div>
    <div class="card">
      <h2>模型调用与 Token 计量</h2>
      <table><thead><tr><th>模型</th><th>调用</th><th>输入 Token</th><th>输出 Token</th></tr></thead><tbody id="models"></tbody></table>
    </div>
  </section>
</main>
<script>
function esc(s) {
  return String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}
function tierClass(t) {
  if (t === 'S' || t === 'A') return 'tier ok';
  if (t === 'B') return 'tier badge';
  if (t === 'C') return 'tier warn';
  return 'tier danger';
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
    const rr = d.routes_ranking || ov.routes_ranking || [];
    const kpis = [
      ['正式卡片', ov.total_formal_cards || 0],
      ['已验真 verified', ts.verified || 0],
      ['已复核 reviewed', ts.reviewed || 0],
      ['死路墓碑 refuted', ts.refuted || 0],
      ['登记路线', rr.length],
      ['待审草稿', ov.draft_queue_count || 0],
      ['开放/已认领悬赏', (ov.open_bounties || []).length + ' / ' + (ov.claimed_bounties_count || 0)],
      ['总 Token / 调用', (tel.total_tokens || 0) + ' / ' + (tel.total_calls || 0)],
    ];
    document.getElementById('kpis').innerHTML = kpis.map(([l,v]) =>
      `<div class="card"><div class="label">${esc(l)}</div><div class="kpi">${esc(v)}</div></div>`
    ).join('');

    document.getElementById('routes').innerHTML = rr.length ? rr.map(x => {
      const v = x.votes || {};
      const stCls = (x.status === 'pending_freeze' || x.status === 'frozen') ? 'danger' : (x.status === 'downgraded' ? 'warn' : '');
      return `<tr><td><code>${esc(x.route_id)}</code></td><td><span class="${tierClass(x.tier)}">${esc(x.tier)}</span></td><td>${esc(x.weight)}</td><td><span class="${stCls}">${esc(x.status)}</span></td><td>+${esc(v.support||0)} / ?${esc(v.concern||0)} / -${esc(v.unreasonable||0)}</td><td>${esc(x.title)}</td></tr>`;
    }).join('') : '<tr><td colspan="6" class="label">暂未登记路线评级</td></tr>';

    const msgs = d.board_messages || ov.recent_board_messages || [];
    document.getElementById('messages').innerHTML = msgs.length ? msgs.map(m =>
      `<tr><td><code>${esc(m.channel)}</code></td><td>${esc(m.author_id)}</td><td><code>${esc(m.route_id || '-')}</code></td><td>${esc(m.title)}</td></tr>`
    ).join('') : '<tr><td colspan="4" class="label">暂无交流消息</td></tr>';

    const brows = [...(ov.open_bounties || []), ...(ov.claimed_bounties || [])];
    document.getElementById('bounties').innerHTML = brows.length ? brows.map(b =>
      `<tr><td><code>${esc(b.id)}</code></td><td><code>${esc(b.role)}</code></td><td>${esc(b.priority)}</td><td>${esc(b.status)}${b.claimed_by ? ' · ' + esc(b.claimed_by) : ''}</td></tr>`
    ).join('') : '<tr><td colspan="4" class="label">暂无悬赏</td></tr>';

    const drows = (d.drafts && d.drafts.drafts) || [];
    document.getElementById('drafts').innerHTML = drows.length ? drows.map(x =>
      `<tr><td><code>${esc(x.entry_id)}</code></td><td>${esc(x.author_id)}</td><td>${esc(x.category)}</td><td>${esc(x.title)}</td></tr>`
    ).join('') : '<tr><td colspan="4" class="label">草稿队列为空</td></tr>';

    const mrows = Object.entries(tel.by_model || {});
    document.getElementById('models').innerHTML = mrows.length ? mrows.map(([m, s]) =>
      `<tr><td><code>${esc(m)}</code></td><td>${esc(s.calls)}</td><td>${esc(s.input_tokens)}</td><td>${esc(s.output_tokens)}</td></tr>`
    ).join('') : '<tr><td colspan="4" class="label">暂无带 X-Model-Id 统计</td></tr>';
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
        public_url: str | None = None,
    ) -> None:
        self.app = app
        self.host = host.strip()
        self.port = int(port)
        self.auth = auth or GatewayAuth()
        self.public_url = (public_url or "").strip().rstrip("/") or None
        is_loopback = self.host.lower() in _LOOPBACK_HOSTS
        if not is_loopback:
            safe_self_reg = self.auth.allow_self_register and bool(self.auth.invite_code)
            if not (self.auth.has_static_tokens or safe_self_reg):
                raise ValueError(
                    f"安全红线：绑定非回环地址 {self.host!r} 必须配置令牌表（--tokens-file）或「开启自注册 + 非空入场口令」。"
                )
        self.writer_lock = threading.RLock()
        self.git_sync = git_sync
        self.started_at = time.monotonic()
        self._httpd = self._build_httpd()

    @property
    def server_address(self) -> tuple[str, int]:
        addr = self._httpd.server_address
        return str(addr[0]), int(addr[1])

    def _effective_public_url(self, host_header: str | None) -> str:
        if self.public_url:
            return self.public_url
        if host_header:
            scheme = "http" if self.host.lower() in _LOOPBACK_HOSTS else "https"
            return f"{scheme}://{host_header}"
        h, p = self.server_address
        return f"http://{h}:{p}"

    def _build_httpd(self) -> ThreadingHTTPServer:
        gw = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:
                _ = (format, args)

            def _send_bytes(self, code: int, content_type: str, raw: bytes) -> None:
                self.send_response(code)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(raw)

            def _send_json(self, code: int, obj: dict[str, Any]) -> None:
                self._send_bytes(code, "application/json; charset=utf-8", json.dumps(obj, ensure_ascii=False).encode("utf-8"))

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
                            "allow_self_register": gw.auth.allow_self_register,
                            "total_formal_cards": ov.get("total_formal_cards", 0),
                            "draft_queue_count": ov.get("draft_queue_count", 0),
                            "open_bounties_count": len(ov.get("open_bounties") or []),
                            "claimed_bounties_count": ov.get("claimed_bounties_count", 0),
                            "expired_reclaimable_count": ov.get("expired_reclaimable_count", 0),
                            "routes_count": len(ov.get("routes_ranking") or []),
                            "total_calls": tel["total_calls"],
                            "git_sync": gw.git_sync.status() if gw.git_sync is not None else {"enabled": False},
                        },
                    )
                    return

                if path == "/api/blackboard":
                    if gw.app.blackboard is not None:
                        ov = gw.app.blackboard.overview(max_items=20)
                        dr = gw.app.blackboard.list_drafts(limit=30)
                        msgs = gw.app.blackboard.list_board_messages(limit=20).get("messages", [])
                        routes_rank = ov.get("routes_ranking", [])
                    else:
                        ov, dr, msgs, routes_rank = {"ok": False}, {"ok": False, "drafts": []}, [], []
                    tel = _aggregate_telemetry(gw.app.telemetry.path)
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "uptime_secs": round(time.monotonic() - gw.started_at, 2),
                            "overview": ov,
                            "drafts": dr,
                            "routes_ranking": routes_rank,
                            "board_messages": msgs,
                            "telemetry": tel,
                            "git_sync": gw.git_sync.status() if gw.git_sync is not None else {"enabled": False},
                        },
                    )
                    return

                if path == "/join.md":
                    md = _render_join_md(
                        gw._effective_public_url(self.headers.get("Host")),
                        allow_self_register=gw.auth.allow_self_register,
                        needs_invite_code=bool(gw.auth.invite_code),
                    )
                    self._send_bytes(200, "text/markdown; charset=utf-8", md.encode("utf-8"))
                    return

                if path in ("/", "/monitor"):
                    self._send_bytes(200, "text/html; charset=utf-8", MONITOR_HTML.encode("utf-8"))
                    return

                self._send_json(404, {"ok": False, "error": "not_found"})

            def do_POST(self) -> None:  # noqa: N802
                path = urlparse(self.path).path

                if path == "/register":
                    try:
                        length = int(self.headers.get("Content-Length") or "0")
                    except ValueError:
                        self._send_json(400, {"ok": False, "error": "invalid_content_length"})
                        return
                    if length <= 0 or length > 8192:
                        self._send_json(400, {"ok": False, "error": "invalid_payload_size"})
                        return
                    try:
                        body = json.loads(self.rfile.read(length).decode("utf-8"))
                    except Exception:
                        self._send_json(400, {"ok": False, "error": "invalid_json"})
                        return
                    if not isinstance(body, dict):
                        self._send_json(400, {"ok": False, "error": "invalid_json_object"})
                        return
                    client_ip = self.client_address[0] if self.client_address else "unknown"
                    try:
                        res = gw.auth.register_participant(
                            nickname=str(body.get("nickname") or ""),
                            model_id=str(body.get("model_id") or "unknown"),
                            role=str(body.get("role") or "explorer"),
                            invite_code=body.get("invite_code"),
                            client_ip=client_ip,
                        )
                    except PermissionError as exc:
                        self._send_json(403, {"ok": False, "error": "forbidden", "message": str(exc)})
                        return
                    except OverflowError as exc:
                        self._send_json(429, {"ok": False, "error": "rate_limited", "message": str(exc)})
                        return
                    except ValueError as exc:
                        self._send_json(400, {"ok": False, "error": "bad_request", "message": str(exc)})
                        return
                    base = gw._effective_public_url(self.headers.get("Host"))
                    res.update(
                        mcp_url=f"{base}/mcp",
                        monitor_url=f"{base}/monitor",
                        join_md_url=f"{base}/join.md",
                    )
                    self._send_json(200, res)
                    return

                if path != "/mcp":
                    self._send_json(404, {"ok": False, "error": "not_found"})
                    return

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
                    "model_id": (self.headers.get("X-Model-Id") or "").strip() or (identity.get("model_id") if identity else None),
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
                        bound_args, err = _check_and_bind_identity(tool_name, params.get("arguments") or {}, identity)
                        if err is not None:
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
