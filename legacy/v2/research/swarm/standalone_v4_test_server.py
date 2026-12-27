#!/usr/bin/env python3
"""独立隔离的 ProofMesh v4 / MCP 双模盲测服务（纯 Python 标准库，零侵入正式服与 Staging）。

设计目标：
1. 100% 不触碰线上 `proofmesh.goldbach.tech` 与 Staging `proofmesh.dwknowledge.cloud`；
2. 零外部依赖（`sqlite3` + `http.server.ThreadingHTTPServer` + `secrets`），数据目录
   强制在 Git 工作树之外（防止运行态数据库、Token 或测试交付物误入仓库）；
3. 双模接入：
   - **MCP 协议**（推荐）：`mcp-stdio` 子命令（供 Codex / Claude Code / Antigravity / Cursor
     直接挂入 `mcpServers`）与 HTTP `POST /mcp`（Bearer Token 鉴权）；
   - **HTTP `/api/v4/projects` 契约**：兼容 `contracts/pm-bridge/client.py` 与
     `OnlineEngineWorker`。
4. 安全与防作弊硬门：
   - `init --seed-pack <pack.json>` 只接受公开可见包 `pm-blind/public-pack/v1`，
     强制校验 `pack_sha256`、`item_count`、无重复 `item_id`，遇到任何敏感键立即拒收；
   - `planner` / `reviewer` / `prover-arm-{a,b,c}` 三类角色严格分离；`claim`/`deliveries`
     强制限定 `role == 'prover'` 且与 `arm_id` 严格相等（缺失 `arm_id` 一律 fail-closed）；
   - 支持 `--blind-window` 盲窗门禁：`submitting` 阶段禁止 `reviewer` 偷看正文或提前退回，
     须由 `planner` 显式切到 `reviewing` 后再开放复核；
   - 另生成单角色独立令牌文件 `<data_dir>/tokens/<actor_id>.token`，避免把总表 `tokens.json`
     暴露给任何参测子代理；
   - 服务端显式 SQLite 事务 + `busy_timeout=5000` + `\r\n -> \n` 统一规范化摘要 +
     `claim_to_submit_ms` 服务端实测计时审计侧车；
   - 人工 `accepted` 后 `verification_status` 始终保持 `unverified`（绝不伪造 `verified`）。
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.parse
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Iterator

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

MAX_BODY_BYTES = 131_072  # 128 KiB JSON request body cap
MAX_CONTENT_BYTES = 65_536  # 64 KiB delivery content cap
DEFAULT_LEASE_TTL_SECS = 14400
SERVER_SCHEMA = "pm725.standalone-v4-test-server/v1"
TIMING_AUDIT_SCHEMA = "pm725.timing-audit/v1"
DISCOVERY_TELEMETRY_SCHEMA = "pm725.discovery-telemetry/v1"
MCP_SERVER_NAME = "pm725-blind-test-server"
MCP_SERVER_VERSION = "1.2.0"
MCP_DEFAULT_PROTOCOL = "2024-11-05"
ENGINE_TOOLS = frozenset(
    {
        "pm725_discover_bridges",
        "pm725_verify_free_statement",
        "pm725_atlas_query",
        "pm725_parity_probe",
        "pm725_record_obstacle_outcome",
    }
)
VALID_ERROR_CATEGORIES = frozenset({"none", "math_gap", "syntax_error", "env_error", "timeout"})


def _classify_verify_error(v_res: dict[str, Any]) -> str:
    """将 free_statement 核验结果严格归类为 5 种错误类别（不混淆数学缺口与环境/语法故障）。"""
    if v_res.get("kernel_verified") and v_res.get("verdict") == "supported":
        return "none"
    reason = str(v_res.get("reason") or "").lower()
    detail = str(v_res.get("stderr_tail") or v_res.get("detail") or "").lower()
    blob = f"{reason} {detail}"
    if "timeout" in blob or "timed out" in blob:
        return "timeout"
    if any(k in blob for k in ("lean_unavailable", "not_found", "no such file", "permissionerror", "oserror", "env_error", "internal_error")):
        return "env_error"
    if any(k in blob for k in ("parse", "syntax", "unexpected token", "unknown identifier", "type mismatch", "elaboration")):
        return "syntax_error"
    return "math_gap"
FORBIDDEN_SEED_KEYS = frozenset(
    {
        "answer", "answers", "answer_key", "salt", "salts", "order_seed",
        "proof_body", "criterion", "second_review", "sealed_bundle",
        "rationale", "locator", "source_locator", "decl_name", "hidden_declarations",
    }
)
ALLOWED_PACK_KEYS = frozenset(
    {"schema", "set_id", "split", "profile", "include_unqualified", "commitment_sha256", "item_count", "items", "pack_sha256"}
)
ALLOWED_PUBLIC_ITEM_KEYS = frozenset({"schema", "item_id", "license", "source_version", "task"})
ALLOWED_TASK_KEYS = frozenset({"question_id", "question", "goal", "context"})
VALID_PHASES = frozenset({"submitting", "reviewing", "frozen"})
VALID_STATUSES = frozenset({"answered", "refused", "timeout", "error"})
VALID_REASON_CODES = frozenset(
    {"missing_premise", "equivalence_bypass", "circular", "cross_version", "invalid_generalization", "other"}
)
ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}\Z")
SHA256_RE = re.compile(r"^[0-9a-f]{64}\Z")

BARE_PROP_NOTICE = (
    "作答格式硬性规范（以本说明为准，覆盖旧题面中“与上下文保持一致”的表述）："
    "1) bridge.premises 与 bridge.conclusion 一律只写去标签后的简洁裸命题"
    "（例如 context 写 `h_pos : 0 < d`，这里必须写 `0 < d`，严禁带 `theorem ... :`、"
    "`h_pos :` 或外层 `(h_pos : ...)`）；"
    "2) 缺失前提类负例也可能表现为条件削弱（不一定出现 `?` 占位符）；"
    "3) 提交前请先调用 `pm725_lint_response` 确保 0 error / 0 warning；"
    "4) `pm725_submit_response` 仅在格式完全合规时锁定工单，提交后不可撤回重刷；"
    "5) `tokens_used` 须填真实调用日志整数，无法精确归因请填 null（严禁填 0 或编造）。"
)


def _is_exact_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool)


def _is_nonneg_int(val: Any) -> bool:
    return _is_exact_int(val) and val >= 0


class ServerConfigError(ValueError):
    """配置或导入安全错误（fail-closed）。"""


def _reject_dup_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in pairs:
        if k in out:
            raise ValueError(f"duplicate JSON key: {k!r}")
        out[k] = v
    return out


def _reject_nonfinite(constant: str) -> Any:
    raise ValueError(f"non-finite JSON constant not allowed: {constant}")


def _loads_strict(raw: str) -> Any:
    return json.loads(raw, object_pairs_hook=_reject_dup_keys, parse_constant=_reject_nonfinite)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_text(text: str) -> str:
    return _sha256_bytes(text.encode("utf-8"))


def _canonical(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _now_ts() -> int:
    return int(time.time())


def _now_ms() -> int:
    return time.time_ns() // 1_000_000


def _is_inside_git_tree(path: Path) -> bool:
    cur = path.resolve()
    for d in (cur, *cur.parents):
        if (d / ".git").exists():
            return True
    try:
        proc = subprocess.run(
            ["git", "-C", str(cur if cur.is_dir() else cur.parent), "rev-parse", "--is-inside-work-tree"],
            capture_output=True, text=True, timeout=5,
        )
        return proc.returncode == 0 and proc.stdout.strip() == "true"
    except (OSError, subprocess.SubprocessError):
        return False


def assert_not_in_git_dir(data_dir: Path) -> None:
    if data_dir.is_symlink():
        raise ServerConfigError(f"data_dir must not be a symlink: {data_dir}")
    probe = data_dir.resolve()
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    if _is_inside_git_tree(probe):
        raise ServerConfigError(f"refusing to place standalone test server data inside a Git worktree: {data_dir}")


def _scan_forbidden_keys(obj: Any, path: str = "$") -> str | None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            if str(k).lower() in FORBIDDEN_SEED_KEYS:
                return f"{path}.{k}"
            hit = _scan_forbidden_keys(v, f"{path}.{k}")
            if hit:
                return hit
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            hit = _scan_forbidden_keys(v, f"{path}[{i}]")
            if hit:
                return hit
    return None


def _validate_id(name: str, val: Any) -> str:
    if not isinstance(val, str) or not ID_RE.match(val) or ".." in val:
        raise ServerConfigError(f"invalid {name}: {val!r}")
    return val


def _validate_seed_pack(pack_path: Path, *, require_pack_sha256: bool = True) -> dict[str, Any]:
    if pack_path.is_symlink() or not pack_path.is_file():
        raise ServerConfigError(f"seed pack not a regular file: {pack_path}")
    try:
        pack = _loads_strict(pack_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError, json.JSONDecodeError) as exc:
        raise ServerConfigError(f"invalid seed pack JSON: {exc}") from exc
    if not isinstance(pack, dict) or pack.get("schema") != "pm-blind/public-pack/v1":
        raise ServerConfigError(
            f"seed pack must have schema 'pm-blind/public-pack/v1', got {pack.get('schema') if isinstance(pack, dict) else type(pack).__name__!r}"
        )
    leak = _scan_forbidden_keys(pack)
    if leak is not None:
        raise ServerConfigError(f"refusing to seed pack containing forbidden key {leak} (possible sealed bundle leak)")
    extra_pack = set(pack) - ALLOWED_PACK_KEYS
    if extra_pack:
        raise ServerConfigError(f"seed pack contains unexpected keys: {sorted(extra_pack)}")
    pack_items = pack.get("items")
    if not isinstance(pack_items, list):
        raise ServerConfigError("seed pack items must be a list")
    if "item_count" in pack and (not _is_exact_int(pack["item_count"]) or pack["item_count"] != len(pack_items)):
        raise ServerConfigError(f"seed pack item_count mismatch: {pack.get('item_count')!r} != {len(pack_items)}")
    seen_ids: set[str] = set()
    for idx, it in enumerate(pack_items):
        if not isinstance(it, dict) or (set(it) - ALLOWED_PUBLIC_ITEM_KEYS):
            raise ServerConfigError(f"seed pack items[{idx}] contains unexpected keys")
        iid = _validate_id(f"items[{idx}].item_id", it.get("item_id"))
        if iid in seen_ids:
            raise ServerConfigError(f"seed pack contains duplicate item_id: {iid!r}")
        seen_ids.add(iid)
        task = it.get("task")
        if not isinstance(task, dict) or (set(task) - ALLOWED_TASK_KEYS):
            raise ServerConfigError(f"seed pack items[{idx}].task contains unexpected keys")
    if require_pack_sha256 or "pack_sha256" in pack:
        recorded_sha = pack.get("pack_sha256")
        if not isinstance(recorded_sha, str) or not SHA256_RE.match(recorded_sha):
            raise ServerConfigError("seed pack missing valid pack_sha256")
        expected_sha = _sha256_text(_canonical({k: v for k, v in pack.items() if k != "pack_sha256"}))
        if recorded_sha != expected_sha:
            raise ServerConfigError(f"seed pack pack_sha256 mismatch: {recorded_sha!r} != {expected_sha}")
    return pack


def _ensure_column(conn: sqlite3.Connection, table: str, column: str, decl: str) -> None:
    cols = {str(r[1]) for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    if column not in cols:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")


def _init_db(db_path: Path, *, readonly: bool = False) -> sqlite3.Connection:
    if readonly:
        if not db_path.is_file():
            raise ServerConfigError(f"database not found: {db_path}")
        uri = f"file:{urllib.parse.quote(str(db_path.resolve()), safe='/:')}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, check_same_thread=False, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), check_same_thread=False, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS users (
            user_id TEXT PRIMARY KEY,
            role TEXT NOT NULL,
            token_sha256 TEXT NOT NULL UNIQUE,
            arm_id TEXT
        );
        CREATE TABLE IF NOT EXISTS projects (
            project_id TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            owner_id TEXT NOT NULL,
            visibility TEXT NOT NULL DEFAULT 'private',
            members_json TEXT NOT NULL,
            phase TEXT NOT NULL DEFAULT 'submitting',
            blind_window INTEGER NOT NULL DEFAULT 0,
            created_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS benches (
            project_id TEXT NOT NULL,
            bench_id TEXT NOT NULL,
            revision INTEGER NOT NULL,
            enabled INTEGER NOT NULL,
            manifest_version TEXT NOT NULL,
            manifest_json TEXT NOT NULL,
            PRIMARY KEY (project_id, bench_id)
        );
        CREATE TABLE IF NOT EXISTS works (
            project_id TEXT NOT NULL,
            work_id TEXT NOT NULL,
            bench_id TEXT NOT NULL,
            manifest_version TEXT NOT NULL,
            kind TEXT NOT NULL,
            title TEXT NOT NULL,
            spec_json TEXT NOT NULL,
            source_json TEXT,
            status TEXT NOT NULL,
            work_version INTEGER NOT NULL,
            lease_epoch INTEGER NOT NULL,
            holder_id TEXT,
            lease_expires_at INTEGER,
            current_delivery_id TEXT,
            arm_id TEXT,
            item_id TEXT,
            claimed_at_ms INTEGER,
            submitted_at_ms INTEGER,
            claim_to_submit_ms INTEGER,
            created_by TEXT NOT NULL,
            created_at INTEGER NOT NULL,
            PRIMARY KEY (project_id, work_id)
        );
        CREATE TABLE IF NOT EXISTS deliveries (
            delivery_id TEXT PRIMARY KEY,
            project_id TEXT NOT NULL,
            work_id TEXT NOT NULL,
            work_version INTEGER NOT NULL,
            lease_epoch INTEGER NOT NULL,
            version INTEGER NOT NULL,
            request_id TEXT NOT NULL,
            kind TEXT NOT NULL,
            input_fingerprint TEXT NOT NULL,
            config_sha256 TEXT NOT NULL,
            evidence_level TEXT NOT NULL,
            content TEXT NOT NULL,
            content_sha256 TEXT NOT NULL,
            author_id TEXT NOT NULL,
            review_status TEXT NOT NULL,
            reviewer_id TEXT,
            review_note TEXT,
            verification_status TEXT NOT NULL DEFAULT 'unverified',
            created_at INTEGER NOT NULL,
            UNIQUE (project_id, work_id, author_id, request_id)
        );
        CREATE TABLE IF NOT EXISTS events (
            event_id INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id TEXT NOT NULL,
            work_id TEXT NOT NULL,
            kind TEXT NOT NULL,
            actor_id TEXT NOT NULL,
            detail_json TEXT NOT NULL,
            created_at INTEGER NOT NULL
        );
        """
    )
    # 兼容既有旧库增量迁移
    _ensure_column(conn, "projects", "phase", "TEXT NOT NULL DEFAULT 'submitting'")
    _ensure_column(conn, "projects", "blind_window", "INTEGER NOT NULL DEFAULT 0")
    _ensure_column(conn, "works", "claimed_at_ms", "INTEGER")
    _ensure_column(conn, "works", "submitted_at_ms", "INTEGER")
    _ensure_column(conn, "works", "claim_to_submit_ms", "INTEGER")
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_works_arm_item "
        "ON works (project_id, arm_id, item_id) "
        "WHERE arm_id IS NOT NULL AND item_id IS NOT NULL"
    )
    return conn


def init_server_state(
    *,
    data_dir: Path,
    project_id: str = "pm725-online-e1",
    seed_pack_path: Path | None = None,
    arms: tuple[str, ...] = ("arm_a", "arm_b", "arm_c"),
    allow_in_git: bool = False,
    force: bool = False,
    blind_window: bool = False,
) -> dict[str, Any]:
    """初始化仓外 SQLite 数据库、随机多角色 Token 文件（含单角色隔离文件）与可选公开盲包工单。"""
    if not allow_in_git:
        assert_not_in_git_dir(data_dir)
    _validate_id("project_id", project_id)
    if len(set(arms)) != len(arms):
        raise ServerConfigError(f"duplicate arm ids: {arms!r}")
    data_dir.mkdir(parents=True, exist_ok=True)
    db_path = data_dir / "state.sqlite3"
    tokens_path = data_dir / "tokens.json"
    single_tokens_dir = data_dir / "tokens"
    if not force and (db_path.exists() or tokens_path.exists()):
        raise ServerConfigError(f"data_dir already initialized (pass --force to overwrite): {data_dir}")

    pack = _validate_seed_pack(seed_pack_path) if seed_pack_path is not None else None

    roster = [
        ("planner-lead", "planner", None),
        ("reviewer-1", "reviewer", None),
        ("reviewer-2", "reviewer", None),
        ("prover-arm-a", "prover", "arm_a"),
        ("prover-arm-b", "prover", "arm_b"),
        ("prover-arm-c", "prover", "arm_c"),
    ]
    known_arms = {arm for _, role, arm in roster if role == "prover" and arm}
    for arm in arms:
        _validate_id("arm_id", arm)
        if arm not in known_arms:
            raise ServerConfigError(f"unknown arm_id {arm!r}; supported arms: {sorted(known_arms)}")

    conn = _init_db(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            token_records: dict[str, dict[str, Any]] = {}
            member_ids: list[str] = []
            for uid, role, arm_id in roster:
                member_ids.append(uid)
                raw_token = f"pmt_{uid}_{secrets.token_urlsafe(24)}"
                tok_hash = _sha256_text(raw_token)
                conn.execute(
                    "INSERT OR REPLACE INTO users (user_id, role, token_sha256, arm_id) VALUES (?, ?, ?, ?)",
                    (uid, role, tok_hash, arm_id),
                )
                token_records[uid] = {"role": role, "arm_id": arm_id, "token": raw_token}

            now = _now_ts()
            conn.execute(
                "INSERT OR REPLACE INTO projects "
                "(project_id, title, owner_id, visibility, members_json, phase, blind_window, created_at) "
                "VALUES (?, ?, ?, 'private', ?, 'submitting', ?, ?)",
                (
                    project_id,
                    f"ProofMesh-725 Standalone Test ({project_id})",
                    "planner-lead",
                    _canonical(member_ids),
                    1 if blind_window else 0,
                    now,
                ),
            )
            manifest = {
                "schema_version": 1,
                "bench_id": "parity-725",
                "version": "1.0.0",
                "display_name": "ProofMesh-Bench-725 Online Test",
                "work_kinds": {"blind_bridge": {"label": "Blind Bridge Item"}},
                "delivery_kinds": {"bridge_candidate": {"auto_accept_on_verify_pass": False}},
            }
            conn.execute(
                "INSERT OR REPLACE INTO benches (project_id, bench_id, revision, enabled, manifest_version, manifest_json) "
                "VALUES (?, 'parity-725', 1, 1, '1.0.0', ?)",
                (project_id, _canonical(manifest)),
            )

            seeded_works = 0
            if pack is not None:
                if force:
                    conn.execute("DELETE FROM works WHERE project_id = ?", (project_id,))
                    conn.execute("DELETE FROM deliveries WHERE project_id = ?", (project_id,))
                for arm in arms:
                    for item in pack.get("items") or []:
                        iid = item["item_id"]
                        wid = _validate_id("work_id", f"{arm}__{iid}")
                        spec = {
                            "item_id": iid,
                            "arm_id": arm,
                            "pack_sha256": pack.get("pack_sha256"),
                            "set_id": pack.get("set_id"),
                            "task": item["task"],
                            "license": item.get("license"),
                            "source_version": item.get("source_version"),
                        }
                        conn.execute(
                            "INSERT INTO works "
                            "(project_id, work_id, bench_id, manifest_version, kind, title, spec_json, source_json, "
                            "status, work_version, lease_epoch, holder_id, lease_expires_at, current_delivery_id, "
                            "arm_id, item_id, claimed_at_ms, submitted_at_ms, claim_to_submit_ms, created_by, created_at) "
                            "VALUES (?, ?, 'parity-725', '1.0.0', 'blind_bridge', ?, ?, NULL, 'OPEN', 1, 0, NULL, NULL, NULL, ?, ?, NULL, NULL, NULL, 'planner-lead', ?)",
                            (project_id, wid, f"[{arm}] {iid}", _canonical(spec), arm, iid, now),
                        )
                        seeded_works += 1
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()

    tokens_doc = {
        "schema": SERVER_SCHEMA,
        "project_id": project_id,
        "blind_window": bool(blind_window),
        "warning": "此文件含测试服 Bearer Token 明文，严禁提交 Git 或发到公开群；仅按角色私发。",
        "actors": token_records,
    }
    tokens_path.write_text(json.dumps(tokens_doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    single_tokens_dir.mkdir(parents=True, exist_ok=True)
    token_files: dict[str, str] = {}
    for uid, rec in token_records.items():
        tf = single_tokens_dir / f"{uid}.token"
        tf.write_text(rec["token"] + "\n", encoding="utf-8", newline="\n")
        token_files[uid] = str(tf)
        try:
            os.chmod(tf, 0o600)
        except OSError:
            pass
    try:
        os.chmod(tokens_path, 0o600)
    except OSError:
        pass

    return {
        "schema": SERVER_SCHEMA,
        "data_dir": str(data_dir),
        "db_path": str(db_path),
        "tokens_file": str(tokens_path),
        "single_token_files": token_files,
        "project_id": project_id,
        "blind_window": bool(blind_window),
        "actors": sorted(token_records.keys()),
        "seeded_works": seeded_works,
    }


def _normalize_delivery_content(content: str) -> str:
    return content.replace("\r\n", "\n")


class StandaloneV4App:
    """线程安全的 SQLite 版 `/api/v4/projects` + MCP 状态机。"""

    def __init__(self, db_path: Path, *, lease_ttl_secs: int = DEFAULT_LEASE_TTL_SECS) -> None:
        self.db_path = db_path
        self.lease_ttl_secs = max(5, int(lease_ttl_secs))
        self.lock = threading.Lock()
        self.conn = _init_db(db_path)

    def close(self) -> None:
        with self.lock:
            self.conn.close()

    @contextmanager
    def _tx(self) -> Iterator[None]:
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            yield
            self.conn.execute("COMMIT")
        except Exception:
            try:
                self.conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise

    def authenticate(self, auth_header: str) -> dict[str, Any] | None:
        if not auth_header.startswith("Bearer "):
            return None
        raw = auth_header[7:].strip()
        if not raw:
            return None
        return self.authenticate_raw_token(raw)

    def authenticate_raw_token(self, raw: str) -> dict[str, Any] | None:
        raw = raw.strip()
        if not raw:
            return None
        cand_hash = _sha256_text(raw)
        with self.lock:
            rows = self.conn.execute("SELECT user_id, role, token_sha256, arm_id FROM users").fetchall()
        for r in rows:
            if hmac.compare_digest(r["token_sha256"], cand_hash):
                return {"user_id": r["user_id"], "role": r["role"], "arm_id": r["arm_id"]}
        return None

    def _effective_status(self, row: sqlite3.Row, now: int) -> str:
        st = str(row["status"])
        if st == "LEASED" and row["lease_expires_at"] is not None and int(row["lease_expires_at"]) <= now:
            return "OPEN"
        return st

    def _get_project_checked(self, pid: str, actor: dict[str, Any]) -> tuple[sqlite3.Row | None, tuple[int, str] | None]:
        row = self.conn.execute("SELECT * FROM projects WHERE project_id = ?", (pid,)).fetchone()
        if row is None:
            return None, (404, "project_resource_not_found")
        members = set(json.loads(row["members_json"]))
        if actor["user_id"] not in members and row["visibility"] != "public":
            return None, (404, "project_resource_not_found")
        return row, None

    def _is_member(self, proj: sqlite3.Row, uid: str) -> bool:
        return uid in set(json.loads(proj["members_json"]))

    def _arm_visible_to_prover(self, actor: dict[str, Any], work_arm: Any) -> bool:
        if actor["role"] != "prover":
            return True
        actor_arm = actor.get("arm_id")
        if not actor_arm or not work_arm:
            return False
        return str(work_arm) == str(actor_arm)

    def _blind_window_blocks_reviewer(self, proj: sqlite3.Row, actor: dict[str, Any]) -> bool:
        return (
            bool(proj["blind_window"])
            and str(proj["phase"]) == "submitting"
            and actor["role"] == "reviewer"
        )

    def _add_event(self, pid: str, wid: str, kind: str, actor_id: str, detail: dict[str, Any]) -> None:
        self.conn.execute(
            "INSERT INTO events (project_id, work_id, kind, actor_id, detail_json, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (pid, wid, kind, actor_id, _canonical(detail), _now_ts()),
        )

    def handle_get_scoreboard(self, pid: str, actor: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        with self.lock:
            proj, err = self._get_project_checked(pid, actor)
            if err or proj is None:
                return err[0], {"error": err[1]}
            now = _now_ts()
            # 仅查询元数据列，绝不全表读取 content / spec_json
            w_rows = self.conn.execute(
                "SELECT work_id, arm_id, status, lease_expires_at FROM works WHERE project_id = ?",
                (pid,),
            ).fetchall()
            d_rows = self.conn.execute(
                "SELECT work_id, review_status, verification_status FROM deliveries WHERE project_id = ?",
                (pid,),
            ).fetchall()

        restrict_arm = actor.get("arm_id") if actor["role"] == "prover" else None
        if actor["role"] == "prover" and not restrict_arm:
            return 403, {"error": "arm_isolation_forbidden"}

        by_arm: dict[str, dict[str, Any]] = {}
        work_arm: dict[str, str] = {}
        total_works = 0
        for w in w_rows:
            arm = w["arm_id"] or "unassigned"
            work_arm[w["work_id"]] = arm
            if restrict_arm and arm != restrict_arm:
                continue
            total_works += 1
            st = self._effective_status(w, now)
            slot = by_arm.setdefault(arm, {"total": 0, "open": 0, "leased": 0, "submitted": 0, "accepted": 0, "deliveries": 0, "pending_reviews": 0, "verified": 0})
            slot["total"] += 1
            if st == "OPEN":
                slot["open"] += 1
            elif st == "LEASED":
                slot["leased"] += 1
            elif st == "SUBMITTED":
                slot["submitted"] += 1
            elif st == "ACCEPTED":
                slot["accepted"] += 1
        total_deliveries = 0
        for d in d_rows:
            arm = work_arm.get(d["work_id"], "unassigned")
            if restrict_arm and arm != restrict_arm:
                continue
            total_deliveries += 1
            slot = by_arm.setdefault(arm, {"total": 0, "open": 0, "leased": 0, "submitted": 0, "accepted": 0, "deliveries": 0, "pending_reviews": 0, "verified": 0})
            slot["deliveries"] += 1
            if d["review_status"] == "pending":
                slot["pending_reviews"] += 1
            if d["verification_status"] == "verified":
                slot["verified"] += 1
        return 200, {
            "schema": "pm725.standalone-v4-scoreboard/v1",
            "project_id": pid,
            "phase": proj["phase"],
            "blind_window": bool(proj["blind_window"]),
            "scoped_arm": restrict_arm,
            "total_works": total_works,
            "total_deliveries": total_deliveries,
            "by_arm": by_arm,
            "note": "脱敏进度榜：仅反映流转状态，不含盲题答案或评分结论。",
        }

    def handle_request(self, method: str, raw_path: str, actor: dict[str, Any] | None, body: dict[str, Any] | None) -> tuple[int, dict[str, Any]]:
        parsed = urllib.parse.urlsplit(raw_path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=False)

        if method in ("GET", "HEAD") and path == "/api/health":
            return 200, {"status": "ok", "service": "pm725-standalone-v4-test-server", "isolated": True, "mcp": True}

        if actor is None:
            return 401, {"error": "unauthorized"}

        if method == "GET" and path == "/api/v4/scoreboard":
            pid = (qs.get("project_id") or [""])[0]
            if not pid:
                return 400, {"error": "invalid_project_query"}
            return self.handle_get_scoreboard(pid, actor)

        if not path.startswith("/api/v4/projects"):
            return 404, {"error": "project_route_not_found"}

        rel = path[len("/api/v4/projects"):].strip("/")
        parts = rel.split("/") if rel else []

        is_collection = (method == "GET") and (len(parts) in (0, 2) and (not parts or parts[1] in ("work", "deliveries")))
        if not is_collection and parsed.query:
            return 400, {"error": "unexpected_query"}

        def page_params(allowed_flag: str | None = None) -> tuple[int, str | None, bool] | None:
            allowed = {"limit", "after"} | ({allowed_flag} if allowed_flag else set())
            if set(qs) - allowed:
                return None
            for v in qs.values():
                if len(v) != 1:
                    return None
            try:
                limit = int(qs["limit"][0]) if "limit" in qs else 20
            except ValueError:
                return None
            if not (1 <= limit <= 50):
                return None
            after = qs["after"][0] if "after" in qs else None
            flag = False
            if allowed_flag and allowed_flag in qs:
                fv = qs[allowed_flag][0]
                if fv not in ("true", "false"):
                    return None
                flag = fv == "true"
            return limit, after, flag

        with self.lock:
            now = _now_ts()

            # GET /api/v4/projects
            if method == "GET" and len(parts) == 0:
                pp = page_params()
                if pp is None:
                    return 400, {"error": "invalid_project_query"}
                limit, after, _ = pp
                rows = self.conn.execute("SELECT project_id, title, visibility, members_json, phase, blind_window FROM projects ORDER BY project_id ASC").fetchall()
                vis = [
                    r for r in rows
                    if (self._is_member(r, actor["user_id"]) or r["visibility"] == "public")
                    and (after is None or r["project_id"] > after)
                ]
                page = vis[:limit]
                return 200, {
                    "items": [
                        {
                            "project_id": r["project_id"],
                            "title": r["title"],
                            "visibility": r["visibility"],
                            "phase": r["phase"],
                            "blind_window": bool(r["blind_window"]),
                        }
                        for r in page
                    ],
                    "next_after": page[-1]["project_id"] if len(vis) > limit else None,
                }

            # POST /api/v4/projects（禁止覆写既有项目）
            if method == "POST" and len(parts) == 0:
                if actor["role"] not in ("planner", "admin"):
                    return 403, {"error": "planner_required"}
                pid = (body or {}).get("project_id", "")
                title = (body or {}).get("title", "")
                if not isinstance(pid, str) or not ID_RE.match(pid) or ".." in pid or not isinstance(title, str) or not title.strip():
                    return 400, {"error": "invalid_project_request"}
                members = list({actor["user_id"], *(str(x) for x in ((body or {}).get("members") or []))})
                vis = (body or {}).get("visibility", "private")
                if vis not in ("private", "public"):
                    return 400, {"error": "invalid_project_request"}
                bw = bool((body or {}).get("blind_window", False))
                try:
                    self.conn.execute(
                        "INSERT INTO projects (project_id, title, owner_id, visibility, members_json, phase, blind_window, created_at) "
                        "VALUES (?, ?, ?, ?, ?, 'submitting', ?, ?)",
                        (pid, title.strip(), actor["user_id"], vis, _canonical(members), 1 if bw else 0, now),
                    )
                except sqlite3.IntegrityError:
                    return 409, {"error": "project_already_exists"}
                return 200, {"project_id": pid, "owner_id": actor["user_id"], "visibility": vis, "phase": "submitting", "blind_window": bw}

            pid = parts[0]
            proj, err = self._get_project_checked(pid, actor)
            if err or proj is None:
                return err[0], {"error": err[1]}

            # POST /api/v4/projects/{p}/phase
            if method == "POST" and len(parts) == 2 and parts[1] == "phase":
                if actor["role"] not in ("planner", "admin") or not self._is_member(proj, actor["user_id"]):
                    return 403, {"error": "planner_required"}
                phase = (body or {}).get("phase")
                if phase not in VALID_PHASES:
                    return 400, {"error": "invalid_project_phase"}
                self.conn.execute("UPDATE projects SET phase = ? WHERE project_id = ?", (phase, pid))
                return 200, {"project_id": pid, "phase": phase, "blind_window": bool(proj["blind_window"])}

            # GET /api/v4/projects/{p}
            if method == "GET" and len(parts) == 1:
                benches = self.conn.execute("SELECT * FROM benches WHERE project_id = ? ORDER BY bench_id ASC", (pid,)).fetchall()
                return 200, {
                    "project_id": proj["project_id"],
                    "title": proj["title"],
                    "owner_id": proj["owner_id"],
                    "visibility": proj["visibility"],
                    "phase": proj["phase"],
                    "blind_window": bool(proj["blind_window"]),
                    "benches": [
                        {
                            "bench_id": b["bench_id"],
                            "revision": b["revision"],
                            "enabled": bool(b["enabled"]),
                            "manifest_version": b["manifest_version"],
                            "manifest": json.loads(b["manifest_json"]),
                        }
                        for b in benches
                    ],
                }

            # PUT /api/v4/projects/{p}/benches/{b}
            if method == "PUT" and len(parts) == 3 and parts[1] == "benches":
                if proj["owner_id"] != actor["user_id"] or actor["role"] not in ("planner", "admin"):
                    return 403, {"error": "project_owner_required"}
                bid = parts[2]
                if not ID_RE.match(bid) or ".." in bid:
                    return 400, {"error": "invalid_project_request"}
                b = body or {}
                exp_rev = b.get("expected_revision")
                if not _is_exact_int(exp_rev):
                    return 400, {"error": "invalid_project_request"}
                enabled = bool(b.get("enabled", True))
                existing = self.conn.execute("SELECT * FROM benches WHERE project_id = ? AND bench_id = ?", (pid, bid)).fetchone()
                cur_rev = existing["revision"] if existing else 0
                if exp_rev != cur_rev:
                    return 409, {"error": "binding_revision_changed"}
                manifest = b.get("manifest") if b.get("manifest") is not None else (json.loads(existing["manifest_json"]) if existing else None)
                if not isinstance(manifest, dict):
                    return 400, {"error": "invalid_project_request"}
                mver = str(manifest.get("version", "1.0.0"))
                self.conn.execute(
                    "INSERT OR REPLACE INTO benches (project_id, bench_id, revision, enabled, manifest_version, manifest_json) VALUES (?, ?, ?, ?, ?, ?)",
                    (pid, bid, cur_rev + 1, 1 if enabled else 0, mver, _canonical(manifest)),
                )
                return 200, {"project_id": pid, "bench_id": bid, "revision": cur_rev + 1, "enabled": enabled, "manifest_version": mver}

            # GET /api/v4/projects/{p}/work
            if method == "GET" and len(parts) == 2 and parts[1] == "work":
                pp = page_params("claimable")
                if pp is None:
                    return 400, {"error": "invalid_project_query"}
                limit, after, claimable_only = pp
                rows = self.conn.execute(
                    "SELECT project_id, work_id, bench_id, manifest_version, kind, title, status, "
                    "work_version, lease_epoch, lease_expires_at, arm_id, item_id "
                    "FROM works WHERE project_id = ? ORDER BY work_id ASC",
                    (pid,),
                ).fetchall()
                out_items = []
                for w in rows:
                    if after is not None and w["work_id"] <= after:
                        continue
                    if not self._arm_visible_to_prover(actor, w["arm_id"]):
                        continue
                    st = self._effective_status(w, now)
                    if claimable_only and st != "OPEN":
                        continue
                    out_items.append(
                        {
                            "project_id": pid,
                            "work_id": w["work_id"],
                            "bench_id": w["bench_id"],
                            "manifest_version": w["manifest_version"],
                            "kind": w["kind"],
                            "title": w["title"],
                            "status": st,
                            "work_version": w["work_version"],
                            "lease_epoch": w["lease_epoch"],
                            "arm_id": w["arm_id"],
                            "item_id": w["item_id"],
                        }
                    )
                page = out_items[:limit]
                return 200, {"items": page, "next_after": page[-1]["work_id"] if len(out_items) > limit else None}

            # POST /api/v4/projects/{p}/work
            if method == "POST" and len(parts) == 2 and parts[1] == "work":
                if not self._is_member(proj, actor["user_id"]) or actor["role"] not in ("planner", "admin"):
                    return 403, {"error": "planner_required"}
                b = body or {}
                wid = str(b.get("work_id", ""))
                if not ID_RE.match(wid) or ".." in wid:
                    return 400, {"error": "invalid_project_request"}
                spec = b.get("spec")
                if not isinstance(spec, dict):
                    return 400, {"error": "invalid_project_request"}
                if _scan_forbidden_keys(spec) is not None:
                    return 400, {"error": "forbidden_spec_key"}
                arm_id = spec.get("arm_id")
                item_id = spec.get("item_id")
                if proj["blind_window"] and (not isinstance(arm_id, str) or not arm_id or not isinstance(item_id, str) or not item_id):
                    return 400, {"error": "arm_and_item_required"}
                bid = str(b.get("bench_id", "parity-725"))
                mver = str(b.get("manifest_version", "1.0.0"))
                kind = str(b.get("kind", "blind_bridge"))
                title = str(b.get("title", wid))
                try:
                    self.conn.execute(
                        "INSERT INTO works (project_id, work_id, bench_id, manifest_version, kind, title, spec_json, source_json, status, work_version, lease_epoch, arm_id, item_id, created_by, created_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'OPEN', 1, 0, ?, ?, ?, ?)",
                        (pid, wid, bid, mver, kind, title, _canonical(spec), _canonical(b["source"]) if b.get("source") else None, arm_id, item_id, actor["user_id"], now),
                    )
                except sqlite3.IntegrityError:
                    return 409, {"error": "work_id_conflict"}
                return 200, {"project_id": pid, "work_id": wid, "bench_id": bid, "manifest_version": mver, "source": b.get("source")}

            # GET /api/v4/projects/{p}/work/{w}
            if method == "GET" and len(parts) == 3 and parts[1] == "work":
                wid = parts[2]
                w = self.conn.execute("SELECT * FROM works WHERE project_id = ? AND work_id = ?", (pid, wid)).fetchone()
                if w is None or not self._arm_visible_to_prover(actor, w["arm_id"]):
                    return 404, {"error": "project_resource_not_found"}
                ev_rows = self.conn.execute(
                    "SELECT event_id, kind, actor_id, detail_json, created_at FROM events WHERE project_id = ? AND work_id = ? ORDER BY event_id DESC LIMIT 64",
                    (pid, wid),
                ).fetchall()
                ev_rows = list(reversed(ev_rows))
                return 200, {
                    "project_id": pid,
                    "work_id": wid,
                    "bench_id": w["bench_id"],
                    "manifest_version": w["manifest_version"],
                    "kind": w["kind"],
                    "title": w["title"],
                    "spec": json.loads(w["spec_json"]),
                    "status": self._effective_status(w, now),
                    "work_version": w["work_version"],
                    "lease_epoch": w["lease_epoch"],
                    "holder_id": w["holder_id"] if self._effective_status(w, now) == "LEASED" else None,
                    "current_delivery_id": w["current_delivery_id"],
                    "claimed_at_ms": w["claimed_at_ms"],
                    "claim_to_submit_ms": w["claim_to_submit_ms"],
                    "verification_status": "unverified",
                    "events": [{"event_id": e["event_id"], "kind": e["kind"], "actor_id": e["actor_id"], "detail": json.loads(e["detail_json"]), "created_at": e["created_at"]} for e in ev_rows],
                }

            # POST /api/v4/projects/{p}/work/{w}/claim
            if method == "POST" and len(parts) == 4 and parts[1] == "work" and parts[3] == "claim":
                if not self._is_member(proj, actor["user_id"]):
                    return 403, {"error": "named_member_required"}
                if actor["role"] != "prover":
                    return 403, {"error": "prover_required"}
                wid = parts[2]
                w = self.conn.execute("SELECT * FROM works WHERE project_id = ? AND work_id = ?", (pid, wid)).fetchone()
                if w is None or not self._arm_visible_to_prover(actor, w["arm_id"]):
                    return 404, {"error": "project_resource_not_found"}
                b = body or {}
                st = self._effective_status(w, now)
                if st != "OPEN":
                    return 409, {"error": "work_not_claimable"}
                if (
                    not _is_exact_int(b.get("work_version"))
                    or not _is_exact_int(b.get("expected_epoch"))
                    or b.get("work_version") != w["work_version"]
                    or b.get("expected_epoch") != w["lease_epoch"]
                ):
                    return 409, {"error": "stale_work_or_lease"}
                new_epoch = int(w["lease_epoch"]) + 1
                exp_at = now + self.lease_ttl_secs
                claimed_ms = _now_ms()
                with self._tx():
                    self.conn.execute(
                        "UPDATE works SET status = 'LEASED', lease_epoch = ?, holder_id = ?, lease_expires_at = ?, "
                        "claimed_at_ms = COALESCE(claimed_at_ms, ?) WHERE project_id = ? AND work_id = ?",
                        (new_epoch, actor["user_id"], exp_at, claimed_ms, pid, wid),
                    )
                    self._add_event(pid, wid, "claim", actor["user_id"], {"lease_epoch": new_epoch, "expires_at": exp_at})
                return 200, {
                    "project_id": pid,
                    "work_id": wid,
                    "bench_id": w["bench_id"],
                    "manifest_version": w["manifest_version"],
                    "work_version": w["work_version"],
                    "holder_id": actor["user_id"],
                    "lease_epoch": new_epoch,
                    "expires_at": exp_at,
                    "claimed_at_ms": claimed_ms,
                }

            # POST /api/v4/projects/{p}/work/{w}/deliveries
            if method == "POST" and len(parts) == 4 and parts[1] == "work" and parts[3] == "deliveries":
                if not self._is_member(proj, actor["user_id"]):
                    return 403, {"error": "named_member_required"}
                if actor["role"] != "prover":
                    return 403, {"error": "prover_required"}
                wid = parts[2]
                b = body or {}
                req_id = b.get("request_id", "")
                content = b.get("content")
                cfg_sha = b.get("config_sha256", "")
                kind = b.get("kind", "")
                input_fp = b.get("input_fingerprint", "")
                ev_level = b.get("evidence_level", "engine_candidate")
                if (
                    not isinstance(req_id, str)
                    or not ID_RE.match(req_id)
                    or ".." in req_id
                    or not isinstance(content, str)
                    or not isinstance(cfg_sha, str)
                    or not SHA256_RE.match(cfg_sha)
                    or not isinstance(kind, str)
                    or not isinstance(input_fp, str)
                    or not isinstance(ev_level, str)
                ):
                    return 400, {"error": "invalid_project_request"}
                norm_content = _normalize_delivery_content(content)
                c_bytes = norm_content.encode("utf-8")
                if len(c_bytes) > MAX_CONTENT_BYTES:
                    return 413, {"error": "project_body_too_large"}
                c_sha = _sha256_bytes(c_bytes)

                # 先查严格幂等重放
                prev = self.conn.execute(
                    "SELECT * FROM deliveries WHERE project_id = ? AND work_id = ? AND author_id = ? AND request_id = ?",
                    (pid, wid, actor["user_id"], req_id),
                ).fetchone()
                if prev is not None:
                    if (
                        prev["content_sha256"] != c_sha
                        or prev["config_sha256"] != cfg_sha
                        or prev["kind"] != kind
                        or prev["input_fingerprint"] != input_fp
                        or prev["evidence_level"] != ev_level
                        or prev["work_version"] != b.get("work_version")
                        or prev["lease_epoch"] != b.get("lease_epoch")
                    ):
                        return 409, {"error": "request_id_conflict"}
                    return 200, {
                        "project_id": pid,
                        "work_id": wid,
                        "work_version": prev["work_version"],
                        "lease_epoch": prev["lease_epoch"],
                        "request_id": prev["request_id"],
                        "author_id": prev["author_id"],
                        "delivery_id": prev["delivery_id"],
                        "version": prev["version"],
                        "content_sha256": prev["content_sha256"],
                        "verification_status": prev["verification_status"],
                        "idempotent_replay": True,
                    }

                w = self.conn.execute("SELECT * FROM works WHERE project_id = ? AND work_id = ?", (pid, wid)).fetchone()
                if w is None or not self._arm_visible_to_prover(actor, w["arm_id"]):
                    return 404, {"error": "project_resource_not_found"}
                st = self._effective_status(w, now)
                if (
                    st != "LEASED"
                    or w["holder_id"] != actor["user_id"]
                    or not _is_exact_int(b.get("work_version"))
                    or not _is_exact_int(b.get("lease_epoch"))
                    or b.get("work_version") != w["work_version"]
                    or b.get("lease_epoch") != w["lease_epoch"]
                ):
                    return 409, {"error": "stale_work_or_lease"}

                did = f"del-{secrets.token_hex(6)}"
                ver = int(w["work_version"])
                submitted_ms = _now_ms()
                claimed_ms = int(w["claimed_at_ms"]) if w["claimed_at_ms"] is not None else submitted_ms
                elapsed_ms = max(0, submitted_ms - claimed_ms)
                with self._tx():
                    self.conn.execute(
                        "INSERT INTO deliveries (delivery_id, project_id, work_id, work_version, lease_epoch, version, request_id, kind, input_fingerprint, config_sha256, evidence_level, content, content_sha256, author_id, review_status, verification_status, created_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', 'unverified', ?)",
                        (did, pid, wid, ver, int(w["lease_epoch"]), ver, req_id, kind, input_fp, cfg_sha, ev_level, norm_content, c_sha, actor["user_id"], now),
                    )
                    self.conn.execute(
                        "UPDATE works SET status = 'SUBMITTED', holder_id = NULL, lease_expires_at = NULL, "
                        "current_delivery_id = ?, submitted_at_ms = ?, claim_to_submit_ms = ? "
                        "WHERE project_id = ? AND work_id = ?",
                        (did, submitted_ms, elapsed_ms, pid, wid),
                    )
                    self._add_event(pid, wid, "delivery", actor["user_id"], {"delivery_id": did, "content_sha256": c_sha, "claim_to_submit_ms": elapsed_ms})
                return 200, {
                    "project_id": pid,
                    "work_id": wid,
                    "bench_id": w["bench_id"],
                    "manifest_version": w["manifest_version"],
                    "work_version": ver,
                    "lease_epoch": int(w["lease_epoch"]),
                    "request_id": req_id,
                    "author_id": actor["user_id"],
                    "delivery_id": did,
                    "version": ver,
                    "content_sha256": c_sha,
                    "claim_to_submit_ms": elapsed_ms,
                    "verification_status": "unverified",
                }

            # GET /api/v4/projects/{p}/deliveries
            if method == "GET" and len(parts) == 2 and parts[1] == "deliveries":
                if self._blind_window_blocks_reviewer(proj, actor):
                    return 403, {"error": "blind_window_active"}
                pp = page_params("pending")
                if pp is None:
                    return 400, {"error": "invalid_project_query"}
                limit, after, pending_only = pp
                w_cur = {
                    r["work_id"]: (r["current_delivery_id"], r["status"])
                    for r in self.conn.execute("SELECT work_id, current_delivery_id, status FROM works WHERE project_id = ?", (pid,)).fetchall()
                }
                rows = self.conn.execute(
                    "SELECT delivery_id, project_id, work_id, version, author_id, evidence_level, "
                    "content_sha256, review_status, verification_status "
                    "FROM deliveries WHERE project_id = ? ORDER BY delivery_id ASC",
                    (pid,),
                ).fetchall()
                out_items = []
                for d in rows:
                    if after is not None and d["delivery_id"] <= after:
                        continue
                    if actor["role"] == "prover" and d["author_id"] != actor["user_id"]:
                        continue
                    cur_did, wst = w_cur.get(d["work_id"], (None, ""))
                    is_current = cur_did == d["delivery_id"]
                    if pending_only and not (is_current and wst == "SUBMITTED" and d["review_status"] == "pending"):
                        continue
                    out_items.append(
                        {
                            "delivery_id": d["delivery_id"],
                            "project_id": pid,
                            "work_id": d["work_id"],
                            "version": d["version"],
                            "author_id": d["author_id"],
                            "evidence_level": d["evidence_level"],
                            "content_sha256": d["content_sha256"],
                            "review_status": d["review_status"],
                            "verification_status": d["verification_status"],
                            "is_current": is_current,
                        }
                    )
                page = out_items[:limit]
                return 200, {"items": page, "next_after": page[-1]["delivery_id"] if len(out_items) > limit else None}

            # GET /api/v4/projects/{p}/deliveries/{d}
            if method == "GET" and len(parts) == 3 and parts[1] == "deliveries":
                if self._blind_window_blocks_reviewer(proj, actor):
                    return 403, {"error": "blind_window_active"}
                did = parts[2]
                d = self.conn.execute("SELECT * FROM deliveries WHERE project_id = ? AND delivery_id = ?", (pid, did)).fetchone()
                if d is None:
                    return 404, {"error": "project_resource_not_found"}
                if actor["role"] == "prover" and d["author_id"] != actor["user_id"]:
                    return 404, {"error": "project_resource_not_found"}
                return 200, {
                    "delivery_id": d["delivery_id"],
                    "project_id": pid,
                    "work_id": d["work_id"],
                    "version": d["version"],
                    "author_id": d["author_id"],
                    "input_fingerprint": d["input_fingerprint"],
                    "config_sha256": d["config_sha256"],
                    "evidence_level": d["evidence_level"],
                    "content": d["content"],
                    "content_sha256": d["content_sha256"],
                    "review_status": d["review_status"],
                    "reviewer_id": d["reviewer_id"],
                    "review_note": d["review_note"],
                    "verification_status": d["verification_status"],
                }

            # POST /api/v4/projects/{p}/deliveries/{d}/review
            if method == "POST" and len(parts) == 4 and parts[1] == "deliveries" and parts[3] == "review":
                if not self._is_member(proj, actor["user_id"]) or actor["role"] not in ("planner", "reviewer", "admin"):
                    return 403, {"error": "reviewer_required"}
                if self._blind_window_blocks_reviewer(proj, actor):
                    return 403, {"error": "blind_window_active"}
                did = parts[2]
                d = self.conn.execute("SELECT * FROM deliveries WHERE project_id = ? AND delivery_id = ?", (pid, did)).fetchone()
                if d is None:
                    return 404, {"error": "project_resource_not_found"}
                if d["author_id"] == actor["user_id"]:
                    return 403, {"error": "self_review_forbidden"}
                b = body or {}
                decision = b.get("decision")
                note = str(b.get("note", ""))
                if decision not in ("accepted", "needs_revision") or not _is_exact_int(b.get("version")) or b.get("version") != d["version"]:
                    return 409, {"error": "delivery_version_changed"}
                if d["review_status"] != "pending":
                    if d["review_status"] == decision and d["reviewer_id"] == actor["user_id"] and d["review_note"] == note:
                        return 200, {
                            "delivery_id": did,
                            "version": d["version"],
                            "review_status": d["review_status"],
                            "reviewer_id": d["reviewer_id"],
                            "verification_status": d["verification_status"],
                            "idempotent_replay": True,
                        }
                    return 409, {"error": "delivery_already_reviewed"}

                with self._tx():
                    self.conn.execute(
                        "UPDATE deliveries SET review_status = ?, reviewer_id = ?, review_note = ? WHERE delivery_id = ?",
                        (decision, actor["user_id"], note, did),
                    )
                    if decision == "accepted":
                        self.conn.execute(
                            "UPDATE works SET status = 'ACCEPTED' WHERE project_id = ? AND work_id = ?",
                            (pid, d["work_id"]),
                        )
                    else:
                        self.conn.execute(
                            "UPDATE works SET status = 'OPEN', work_version = work_version + 1 WHERE project_id = ? AND work_id = ?",
                            (pid, d["work_id"]),
                        )
                    self._add_event(pid, d["work_id"], "review", actor["user_id"], {"delivery_id": did, "decision": decision})
                return 200, {
                    "delivery_id": did,
                    "version": d["version"],
                    "review_status": decision,
                    "reviewer_id": actor["user_id"],
                    "verification_status": d["verification_status"],
                }

            return 404, {"error": "project_route_not_found"}


# ---------------------------------------------------------------------------
# 导出与计时审计侧车
# ---------------------------------------------------------------------------

def _sanitize_nonneg_int(val: Any) -> int | None:
    return val if _is_nonneg_int(val) else None


def _parse_delivery_payload_to_response(
    *,
    item_id: str,
    delivery_id: str,
    raw_content: str,
    fallback_model_id: str,
    server_elapsed_ms: int | None,
) -> tuple[dict[str, Any], int | None]:
    """兼容 OnlineEngineWorker 包装与直接提交的 `pm-blind/response/v1`。"""
    try:
        doc = _loads_strict(raw_content)
    except (ValueError, json.JSONDecodeError):
        return (
            {
                "schema": "pm-blind/response/v1",
                "item_id": item_id,
                "status": "error",
                "verdict": None,
                "bridge": None,
                "reason_code": None,
                "explanation": f"invalid JSON delivery content ({delivery_id})",
                "usage": {"model_id": fallback_model_id, "tokens_used": None, "tokens_estimated": None, "duration_ms": server_elapsed_ms},
            },
            None,
        )
    if not isinstance(doc, dict):
        return (
            {
                "schema": "pm-blind/response/v1",
                "item_id": item_id,
                "status": "error",
                "verdict": None,
                "bridge": None,
                "reason_code": None,
                "explanation": f"delivery content must be a JSON object ({delivery_id})",
                "usage": {"model_id": fallback_model_id, "tokens_used": None, "tokens_estimated": None, "duration_ms": server_elapsed_ms},
            },
            None,
        )

    # 形态 1：直接提交的标准 pm-blind/response/v1
    if doc.get("schema") == "pm-blind/response/v1":
        src = doc
    # 形态 2：OnlineEngineWorker 包装（{"result": {...}}）
    elif isinstance(doc.get("result"), dict):
        src = doc["result"]
    else:
        src = doc

    status = src.get("status")
    if status not in VALID_STATUSES:
        status = "answered"

    usage_in = src.get("usage") if isinstance(src.get("usage"), dict) else {}
    model_id = str(usage_in.get("model_id") or src.get("model_id") or fallback_model_id).strip() or fallback_model_id
    tokens_used = _sanitize_nonneg_int(usage_in.get("tokens_used"))
    tokens_est = _sanitize_nonneg_int(usage_in.get("tokens_estimated"))
    client_duration_ms = _sanitize_nonneg_int(usage_in.get("duration_ms"))
    if client_duration_ms is None:
        client_duration_ms = _sanitize_nonneg_int(src.get("duration_ms"))
    eff_duration_ms = client_duration_ms if client_duration_ms is not None else server_elapsed_ms

    usage_obj = {
        "model_id": model_id,
        "tokens_used": tokens_used,
        "tokens_estimated": tokens_est,
        "duration_ms": eff_duration_ms,
    }
    explanation = str(src.get("explanation") or f"exported from standalone v4 server ({delivery_id})")

    if status != "answered":
        return (
            {
                "schema": "pm-blind/response/v1",
                "item_id": item_id,
                "status": status,
                "verdict": None,
                "bridge": None,
                "reason_code": None,
                "explanation": explanation,
                "usage": usage_obj,
            },
            client_duration_ms,
        )

    bridge = src.get("bridge")
    verdict = src.get("verdict")
    if verdict not in ("derivable", "not_derivable"):
        if isinstance(bridge, dict) and bridge.get("premises") and bridge.get("conclusion"):
            verdict = "derivable"
        else:
            # 不猜测缺失 verdict，直接标记为 error 以防污染计分
            return (
                {
                    "schema": "pm-blind/response/v1",
                    "item_id": item_id,
                    "status": "error",
                    "verdict": None,
                    "bridge": None,
                    "reason_code": None,
                    "explanation": f"missing or invalid verdict in delivery ({delivery_id})",
                    "usage": usage_obj,
                },
                client_duration_ms,
            )

    if verdict == "derivable":
        norm_bridge = (
            {"premises": bridge.get("premises"), "conclusion": bridge.get("conclusion")}
            if isinstance(bridge, dict)
            else None
        )
        return (
            {
                "schema": "pm-blind/response/v1",
                "item_id": item_id,
                "status": "answered",
                "verdict": "derivable",
                "bridge": norm_bridge,
                "reason_code": None,
                "explanation": explanation,
                "usage": usage_obj,
            },
            client_duration_ms,
        )

    rc = src.get("reason_code")
    if rc not in VALID_REASON_CODES:
        rc = "other"
    return (
        {
            "schema": "pm-blind/response/v1",
            "item_id": item_id,
            "status": "answered",
            "verdict": "not_derivable",
            "bridge": None,
            "reason_code": rc,
            "explanation": explanation,
            "usage": usage_obj,
        },
        client_duration_ms,
    )


def export_arm_responses(
    *,
    db_path: Path,
    project_id: str,
    arm_id: str,
    run_id: str,
    system_id: str,
    out_path: Path,
    model_id: str = "unspecified-model",
    allow_in_git: bool = False,
) -> dict[str, Any]:
    """将指定臂的最新有效交付物导出为 `pm-blind/responses/v1` 及计时审计侧车文件。"""
    if not allow_in_git:
        assert_not_in_git_dir(out_path)
    conn = _init_db(db_path, readonly=True)
    try:
        arm_users = {
            r["user_id"]
            for r in conn.execute("SELECT user_id FROM users WHERE role = 'prover' AND arm_id = ?", (arm_id,)).fetchall()
        }
        rows = conn.execute(
            """
            SELECT w.item_id, w.status AS work_status, w.current_delivery_id,
                   w.claimed_at_ms, w.submitted_at_ms, w.claim_to_submit_ms,
                   d.content, d.author_id, d.review_status
            FROM works w
            LEFT JOIN deliveries d ON w.current_delivery_id = d.delivery_id
            WHERE w.project_id = ? AND w.arm_id = ?
            ORDER BY w.item_id ASC
            """,
            (project_id, arm_id),
        ).fetchall()
    finally:
        conn.close()

    responses: list[dict[str, Any]] = []
    timing_rows: list[dict[str, Any]] = []
    for r in rows:
        iid = r["item_id"]
        if not iid:
            continue
        srv_ms = int(r["claim_to_submit_ms"]) if r["claim_to_submit_ms"] is not None else None
        # 排除：未提交、被 needs_revision 退回后未重交的旧交付、或异常跨作者交付
        if (
            r["content"] is None
            or r["work_status"] not in ("SUBMITTED", "ACCEPTED")
            or r["review_status"] == "needs_revision"
            or (arm_users and r["author_id"] not in arm_users)
        ):
            reason = "needs_revision_unresubmitted" if r["review_status"] == "needs_revision" else "not_submitted"
            responses.append(
                {
                    "schema": "pm-blind/response/v1",
                    "item_id": iid,
                    "status": "timeout",
                    "verdict": None,
                    "bridge": None,
                    "reason_code": None,
                    "explanation": f"未在截止前提交有效交付物 ({reason})",
                    "usage": {"model_id": model_id, "tokens_used": None, "tokens_estimated": None, "duration_ms": srv_ms},
                }
            )
            timing_rows.append({"item_id": iid, "delivery_id": r["current_delivery_id"], "status": "timeout", "client_duration_ms": None, "server_claim_to_submit_ms": srv_ms})
            continue

        resp_obj, client_ms = _parse_delivery_payload_to_response(
            item_id=iid,
            delivery_id=str(r["current_delivery_id"]),
            raw_content=str(r["content"]),
            fallback_model_id=model_id,
            server_elapsed_ms=srv_ms,
        )
        responses.append(resp_obj)
        timing_rows.append(
            {
                "item_id": iid,
                "delivery_id": r["current_delivery_id"],
                "status": resp_obj["status"],
                "client_duration_ms": client_ms,
                "server_claim_to_submit_ms": srv_ms,
                "tokens_used": resp_obj["usage"]["tokens_used"],
            }
        )

    out_doc = {
        "schema": "pm-blind/responses/v1",
        "run_id": run_id,
        "system_id": system_id,
        "responses": responses,
    }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(out_doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")

    audit_path = out_path.with_name(out_path.stem + ".timing_audit.json")
    audit_doc = {
        "schema": TIMING_AUDIT_SCHEMA,
        "project_id": project_id,
        "arm_id": arm_id,
        "run_id": run_id,
        "system_id": system_id,
        "note": "对比客户端自报 duration_ms 与服务端 claim_to_submit_ms，仅供反作弊复核；tokens_used 仍须以调用方真实日志为准。",
        "items": timing_rows,
    }
    audit_path.write_text(json.dumps(audit_doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")

    telemetry_path = out_path.with_name(out_path.stem + ".discovery_telemetry.json")
    telemetry_doc = export_discovery_telemetry(db_path=db_path, project_id=project_id, arm_id=arm_id)
    telemetry_path.write_text(json.dumps(telemetry_doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")

    return {
        "out_path": str(out_path),
        "timing_audit_path": str(audit_path),
        "discovery_telemetry_path": str(telemetry_path),
        "arm_id": arm_id,
        "count": len(responses),
    }


def export_discovery_telemetry(*, db_path: Path, project_id: str, arm_id: str) -> dict[str, Any]:
    """从 SQLite events 表汇总指定臂的 Arm C 数学发现引擎调用遥测与障碍归因链（零泄题）。"""
    conn = sqlite3.connect(str(db_path), timeout=5.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=5000")
    try:
        rows = conn.execute(
            """
            SELECT e.work_id, e.actor_id, e.kind, e.detail_json, e.created_at
            FROM events e
            WHERE e.project_id = ? AND e.kind IN ('engine_tool', 'obstacle_outcome')
            ORDER BY e.event_id ASC
            """,
            (project_id,),
        ).fetchall()
    finally:
        conn.close()

    by_tool: dict[str, dict[str, int]] = {}
    by_error_category: dict[str, int] = {k: 0 for k in sorted(VALID_ERROR_CATEGORIES)}
    obstacles: dict[str, dict[str, Any]] = {}
    calls: list[dict[str, Any]] = []
    total_ms = 0
    fs_verified = 0
    fs_self_verified = 0
    parity_ok = 0
    for r in rows:
        try:
            det = json.loads(r["detail_json"])
        except Exception:
            continue
        if not isinstance(det, dict) or det.get("arm_id") != arm_id:
            continue
        if r["kind"] == "obstacle_outcome":
            oid = str(det.get("obstacle_id") or "").strip()
            if oid:
                ob = obstacles.setdefault(
                    oid,
                    {"obstacle_id": oid, "item_id": str(det.get("item_id") or ""), "tool_calls": [], "candidates": [], "verifications": [], "outcome": None},
                )
                ob["outcome"] = {
                    "goal_version": str(det.get("goal_version") or ""),
                    "failure_category": str(det.get("failure_category") or "none"),
                    "gap_summary": str(det.get("gap_summary") or ""),
                    "candidate_id": str(det.get("candidate_id") or ""),
                    "verification_status": str(det.get("verification_status") or ""),
                    "reused_in_proof": bool(det.get("reused_in_proof")),
                    "proof_ref": str(det.get("proof_ref") or ""),
                    "remaining_gap": str(det.get("remaining_gap") or ""),
                    "recorded_at": int(r["created_at"]),
                }
            continue
        tname = str(det.get("tool") or "unknown")
        ok = bool(det.get("ok"))
        dur = int(det.get("duration_ms") or 0)
        err_cat = str(det.get("error_category") or ("none" if ok else "math_gap"))
        if err_cat not in by_error_category:
            by_error_category[err_cat] = 0
        by_error_category[err_cat] += 1
        total_ms += max(0, dur)
        slot = by_tool.setdefault(tname, {"calls": 0, "ok": 0, "errors": 0, "duration_ms": 0})
        slot["calls"] += 1
        slot["duration_ms"] += max(0, dur)
        if ok:
            slot["ok"] += 1
        else:
            slot["errors"] += 1
        if tname == "pm725_verify_free_statement":
            if det.get("kernel_verified"):
                fs_verified += 1
            if det.get("bridge_self_verified"):
                fs_self_verified += 1
        if tname == "pm725_parity_probe" and ok:
            parity_ok += 1
        call_entry: dict[str, Any] = {
            "tool": tname,
            "tool_version": str(det.get("tool_version") or ""),
            "item_id": str(det.get("item_id") or ""),
            "obstacle_id": str(det.get("obstacle_id") or ""),
            "candidate_id": str(det.get("candidate_id") or ""),
            "ok": ok,
            "error_category": err_cat,
            "duration_ms": dur,
            "created_at": int(r["created_at"]),
        }
        calls.append(call_entry)
        oid = call_entry["obstacle_id"]
        if oid:
            ob = obstacles.setdefault(
                oid,
                {"obstacle_id": oid, "item_id": call_entry["item_id"], "tool_calls": [], "candidates": [], "verifications": [], "outcome": None},
            )
            ob["tool_calls"].append({"tool": tname, "ok": ok, "error_category": err_cat, "candidate_id": call_entry["candidate_id"], "created_at": call_entry["created_at"]})
            if call_entry["candidate_id"] and call_entry["candidate_id"] not in ob["candidates"]:
                ob["candidates"].append(call_entry["candidate_id"])
            if tname == "pm725_verify_free_statement":
                ob["verifications"].append({
                    "candidate_id": call_entry["candidate_id"],
                    "kernel_verified": bool(det.get("kernel_verified")),
                    "error_category": err_cat,
                    "created_at": call_entry["created_at"],
                })

    return {
        "schema": DISCOVERY_TELEMETRY_SCHEMA,
        "project_id": project_id,
        "arm_id": arm_id,
        "telemetry_status": "empty_zero_calls" if not calls else "active_calls",
        "total_calls": len(calls),
        "total_duration_ms": total_ms,
        "free_statement_kernel_verified": fs_verified,
        "free_statement_bridge_self_verified": fs_self_verified,
        "parity_probe_ok_calls": parity_ok,
        "by_tool": by_tool,
        "by_error_category": by_error_category,
        "obstacles": obstacles,
        "calls": calls[-100:],
    }


def _record_engine_event(
    app: StandaloneV4App,
    actor: dict[str, Any],
    *,
    project_id: str,
    tool: str,
    item_id: str,
    ok: bool,
    duration_ms: int,
    extra: dict[str, Any] | None = None,
) -> None:
    detail: dict[str, Any] = {
        "arm_id": actor.get("arm_id"),
        "tool": tool,
        "item_id": item_id,
        "ok": bool(ok),
        "duration_ms": int(max(0, duration_ms)),
    }
    if extra:
        for k, v in extra.items():
            if isinstance(v, (bool, int, float)) or (isinstance(v, str) and len(v) <= 64):
                detail[k] = v
    wid = f"{actor.get('arm_id')}__{item_id}" if item_id and actor.get("arm_id") else str(actor.get("arm_id") or "engine")
    with app._tx():
        app._add_event(project_id, wid, "engine_tool", str(actor["user_id"]), detail)


def _strip_top_level_prop(raw: str) -> str:
    s = str(raw).strip()
    depth = 0
    for idx, ch in enumerate(s):
        if ch in ("(", "{", "["):
            depth += 1
        elif ch in (")", "}", "]"):
            depth = max(0, depth - 1)
        elif ch == ":" and depth == 0:
            if idx + 1 < len(s) and s[idx + 1] == "=":
                continue
            left, right = s[:idx].strip(), s[idx + 1 :].strip()
            if left and right and right not in ("Nat", "Int", "Rat", "Real", "Prop", "Type", "Bool"):
                return right
            break
    return s


def _default_tool_cfg(
    *,
    kb_root: Path | None = None,
    pm_atlas_bin: Path | None = None,
    pm_parity_bin: Path | None = None,
    pm_math_core_bin: Path | None = None,
    lean_bin: Path | None = None,
) -> dict[str, Path | None]:
    def _env_path(key: str) -> Path | None:
        v = os.environ.get(key, "").strip()
        return Path(v) if v else None

    return {
        "kb_root": kb_root or _env_path("PM_KB_ROOT"),
        "pm_atlas_bin": pm_atlas_bin or _env_path("PM_ATLAS_BIN"),
        "pm_parity_bin": pm_parity_bin or _env_path("PM_PARITY_LAB_BIN"),
        "pm_math_core_bin": pm_math_core_bin or _env_path("PM_MATH_CORE_BIN"),
        "lean_bin": lean_bin or _env_path("PM_LEAN_BIN"),
    }


def _ensure_atlas_cache(
    *,
    data_dir: Path,
    kb_root: Path,
    pm_atlas_bin: Path,
    slot_id: str = "v4.36.0_mathlib-fc4f59e5",
) -> tuple[Path, Path, Path]:
    cache_dir = data_dir / "atlas_cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    atlas_path = cache_dir / "kb_atlas.json"
    sem_path = cache_dir / "kb_semantic.json"
    graph_path = cache_dir / "graph.json"
    if not atlas_path.is_file() or not sem_path.is_file():
        proc = subprocess.run(
            [
                str(pm_atlas_bin),
                "index",
                "--root",
                f"{slot_id}={kb_root}",
                "--out",
                str(atlas_path),
                "--semantic-out",
                str(sem_path),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )
        if proc.returncode != 0 or not atlas_path.is_file() or not sem_path.is_file():
            raise RuntimeError(f"pm-atlas index failed (rc={proc.returncode}): {(proc.stderr or proc.stdout)[:300]}")
    if not graph_path.is_file():
        env = dict(os.environ)
        env["PM_ATLAS_BIN"] = str(pm_atlas_bin)
        pg = subprocess.run(
            [
                sys.executable,
                "-m",
                "research.amplifier.cli",
                "atlas-to-graph",
                "--atlas",
                str(atlas_path),
                "--out",
                str(graph_path),
            ],
            cwd=str(REPO_ROOT),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )
        if pg.returncode != 0:
            # 图谱构建失败不阻断 atlas_query，留空占位
            pass
    return atlas_path, sem_path, graph_path


# ---------------------------------------------------------------------------
# MCP 协议层（支持 stdio 与 HTTP POST /mcp）
# ---------------------------------------------------------------------------

def _lint_single_response(response_obj: dict[str, Any], pack_doc: dict[str, Any] | None) -> dict[str, Any]:
    from benchmarks.blind.blindlib.validate import validate_instance
    from benchmarks.blind.tools import bridge_lint

    schema_errs = validate_instance(response_obj, "response.schema.json")
    iid = str(response_obj.get("item_id") or "")
    syn_pack = pack_doc if isinstance(pack_doc, dict) else {"items": [{"item_id": iid, "task": {"question_id": "bridge-v1", "question": "", "goal": "", "context": []}}]}
    lint_doc = {"schema": "pm-blind/responses/v1", "run_id": "mcp-lint", "system_id": "mcp-lint", "responses": [response_obj]}
    lint = bridge_lint.lint_responses(syn_pack, lint_doc)
    # 过滤掉仅因单题预检而产生的其余题目 missing_item_response 警告
    warnings = [w for w in lint["warnings"] if w.get("code") != "missing_item_response"]
    errors = list(lint["errors"])
    for se in schema_errs:
        errors.append({"item_id": iid or "*", "field": "schema", "code": "schema_validation_error", "message": se})
    return {
        "ok": not errors,
        "strict_ok": not errors and not warnings,
        "errors": errors,
        "warnings": warnings,
    }


def _mcp_tools_spec() -> list[dict[str, Any]]:
    return [
        {
            "name": "pm725_list_items",
            "description": "列出当前身份所属臂的全部盲题工单（状态/版本号/是否已提交，严格隔离他臂）。",
            "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        },
        {
            "name": "pm725_claim_item",
            "description": "认领指定 item_id 的盲题工单，启动服务端毫秒级计时并返回公开题面 task 与裸命题格式规范。",
            "inputSchema": {
                "type": "object",
                "required": ["item_id"],
                "properties": {"item_id": {"type": "string", "minLength": 1}},
                "additionalProperties": False,
            },
        },
        {
            "name": "pm725_lint_response",
            "description": "提交前无副作用预检单题 pm-blind/response/v1 JSON（校验 schema 与裸命题剥离规则，不锁定工单）。",
            "inputSchema": {
                "type": "object",
                "required": ["response"],
                "properties": {
                    "response": {"type": "object"},
                    "strict": {"type": "boolean", "default": True},
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "pm725_submit_response",
            "description": "校验并一次性锁定提交单题作答（先做 schema + bridge_lint 预检：格式不合规则拒收且不锁单；合规后原子写入 SUBMITTED 不可撤回）。",
            "inputSchema": {
                "type": "object",
                "required": ["item_id", "response"],
                "properties": {
                    "item_id": {"type": "string", "minLength": 1},
                    "response": {"type": "object"},
                    "request_id": {"type": "string"},
                    "strict": {"type": "boolean", "default": True},
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "pm725_get_arm_status",
            "description": "查看当前臂的脱敏进度与未提交题号列表（不暴露其他臂状态）。",
            "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        },
        {
            "name": "pm725_export_and_freeze_arm",
            "description": "一键导出本臂标准 responses.json + timing_audit.json + discovery_telemetry.json；若服务端挂载了公开 pack.json 则同步执行 freeze 生成 frozen.json 与 SHA-256。",
            "inputSchema": {
                "type": "object",
                "required": ["run_id", "system_id"],
                "properties": {
                    "run_id": {"type": "string", "minLength": 1},
                    "system_id": {"type": "string", "minLength": 1},
                    "model_id": {"type": "string"},
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "pm725_discover_bridges",
            "description": "【仅 Arm C】调用 725 多前提语义桥接发现引擎（长链多跳闭包 BFS、合取子桥分解、未触发蕴含门与单侧界结构诊断）。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "item_id": {"type": "string"},
                    "goal": {"type": "string"},
                    "available_facts": {"type": "array", "items": {"type": "string"}},
                    "max_bridge_premises": {"type": "integer", "minimum": 1, "maximum": 16, "default": 12},
                    "top_k": {"type": "integer", "minimum": 1, "maximum": 10, "default": 5},
                    "use_semantic_index": {"type": "boolean", "default": True},
                    "obstacle_id": {"type": "string"},
                    "candidate_id": {"type": "string"},
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "pm725_verify_free_statement",
            "description": "【仅 Arm C】调用 Lean 4.36 自由陈述四重内核核验器（验证类型良构、前提支撑、实质消费 h_bridge 无绕过、公理纯净）。",
            "inputSchema": {
                "type": "object",
                "required": ["case_id", "context", "bridge", "goal"],
                "properties": {
                    "case_id": {"type": "string", "minLength": 1},
                    "var_binders": {"type": "array", "items": {"type": "object"}},
                    "context": {"type": "array", "items": {"type": "object"}},
                    "bridge": {"type": "object"},
                    "goal": {"type": "string", "minLength": 1},
                    "proof_hints": {"type": "object"},
                    "verify_bridge_self_proof": {"type": "boolean", "default": True},
                    "check_minimality": {"type": "boolean", "default": True},
                    "check_premises_from_context": {"type": "boolean", "default": True},
                    "require_bridge_used": {"type": "boolean", "default": True},
                    "timeout_secs": {"type": "integer", "minimum": 5, "maximum": 60, "default": 45},
                    "obstacle_id": {"type": "string"},
                    "candidate_id": {"type": "string"},
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "pm725_atlas_query",
            "description": "【仅 Arm C】在受限脱敏 kb_root 沙箱内缓存索引并执行 pm-atlas query + 图谱邻接查询（严格区分 kb_empty/query_failed/zero_direct_hits/direct_hit）。",
            "inputSchema": {
                "type": "object",
                "required": ["query"],
                "properties": {
                    "query": {"type": "string", "minLength": 1},
                    "item_id": {"type": "string"},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 20, "default": 8},
                    "obstacle_id": {"type": "string"},
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "pm725_parity_probe",
            "description": "【仅 Arm C】调用 pm-parity-lab / pm-math-core 数值探针（白名单子命令，n<=200000，timeout<=60s）。",
            "inputSchema": {
                "type": "object",
                "required": ["engine", "mode"],
                "properties": {
                    "engine": {"type": "string", "enum": ["pm-parity-lab", "pm-math-core"]},
                    "mode": {"type": "string"},
                    "item_id": {"type": "string"},
                    "n": {"type": "integer", "minimum": 10, "maximum": 200000, "default": 200},
                    "u": {"type": "integer", "minimum": 2, "maximum": 1000, "default": 10},
                    "v": {"type": "integer", "minimum": 2, "maximum": 1000, "default": 10},
                    "timeout_secs": {"type": "integer", "minimum": 5, "maximum": 60, "default": 30},
                    "obstacle_id": {"type": "string"},
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "pm725_record_obstacle_outcome",
            "description": "【仅 Arm C】记录结构化障碍归因闭环事实（不收集思维过程）：障碍编号、失败分类、候选与验证状态、是否回用原证明与剩余缺口。",
            "inputSchema": {
                "type": "object",
                "required": ["obstacle_id", "item_id", "failure_category", "reused_in_proof"],
                "properties": {
                    "obstacle_id": {"type": "string", "minLength": 1},
                    "item_id": {"type": "string", "minLength": 1},
                    "goal_version": {"type": "string"},
                    "failure_category": {"type": "string", "enum": ["none", "math_gap", "syntax_error", "env_error", "timeout"]},
                    "gap_summary": {"type": "string"},
                    "candidate_id": {"type": "string"},
                    "verification_status": {"type": "string"},
                    "reused_in_proof": {"type": "boolean"},
                    "proof_ref": {"type": "string"},
                    "remaining_gap": {"type": "string"},
                },
                "additionalProperties": False,
            },
        },
    ]


def _mcp_text_result(payload: Any, *, is_error: bool = False) -> dict[str, Any]:
    return {
        "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}],
        "isError": is_error,
    }


def _mcp_call_tool(
    app: StandaloneV4App,
    actor: dict[str, Any],
    *,
    project_id: str,
    name: str,
    arguments: dict[str, Any],
    pack_doc: dict[str, Any] | None = None,
    export_dir: Path | None = None,
    tool_cfg: dict[str, Path | None] | None = None,
) -> dict[str, Any]:
    if not isinstance(arguments, dict):
        return _mcp_text_result({"error": "invalid_arguments"}, is_error=True)

    # 协议层硬门：4 个 725 数学发现引擎工具仅允许 arm_c 调用
    if name in ENGINE_TOOLS:
        if actor.get("role") != "prover" or actor.get("arm_id") != "arm_c":
            return _mcp_text_result(
                {
                    "error": "arm_tool_forbidden",
                    "tool": name,
                    "actor_arm": actor.get("arm_id"),
                    "allowed_arm": "arm_c",
                    "message": "三臂隔离红线：725 数学发现引擎工具仅允许 Arm C 调用。",
                },
                is_error=True,
            )
        cfg = tool_cfg or _default_tool_cfg()
        t0 = time.perf_counter_ns()
        item_id = str(arguments.get("item_id") or arguments.get("case_id") or "").strip()
        obstacle_id = str(arguments.get("obstacle_id") or "").strip()[:64]
        candidate_id = str(arguments.get("candidate_id") or "").strip()[:64]

        if name == "pm725_record_obstacle_outcome":
            if not obstacle_id or not item_id:
                return _mcp_text_result({"error": "missing_obstacle_or_item_id"}, is_error=True)
            fail_cat = str(arguments.get("failure_category") or "none")
            if fail_cat not in VALID_ERROR_CATEGORIES:
                return _mcp_text_result({"error": "invalid_failure_category", "allowed": sorted(VALID_ERROR_CATEGORIES)}, is_error=True)
            detail = {
                "arm_id": actor.get("arm_id"),
                "obstacle_id": obstacle_id,
                "item_id": item_id,
                "goal_version": str(arguments.get("goal_version") or "")[:64],
                "failure_category": fail_cat,
                "gap_summary": str(arguments.get("gap_summary") or "")[:300],
                "candidate_id": candidate_id,
                "verification_status": str(arguments.get("verification_status") or "")[:64],
                "reused_in_proof": bool(arguments.get("reused_in_proof")),
                "proof_ref": str(arguments.get("proof_ref") or "")[:120],
                "remaining_gap": str(arguments.get("remaining_gap") or "")[:300],
            }
            wid = f"{actor.get('arm_id')}__{item_id}"
            with app._tx():
                app._add_event(project_id, wid, "obstacle_outcome", str(actor["user_id"]), detail)
            return _mcp_text_result({"ok": True, "recorded": detail})

        if name == "pm725_discover_bridges":
            from research.amplifier import multi_premise_discovery as mpd

            goal_s = str(arguments.get("goal") or "").strip()
            facts_in = arguments.get("available_facts")
            if item_id and (not goal_s or not facts_in):
                if pack_doc is not None:
                    for it in pack_doc.get("items") or []:
                        if it.get("item_id") == item_id:
                            task = it.get("task") or {}
                            if not goal_s:
                                goal_s = _strip_top_level_prop(str(task.get("goal") or ""))
                            if not facts_in:
                                facts_in = [_strip_top_level_prop(str(c)) for c in (task.get("context") or [])]
                            break
            if not goal_s or not isinstance(facts_in, list) or not facts_in:
                dur = max(1, (time.perf_counter_ns() - t0) // 1_000_000)
                _record_engine_event(app, actor, project_id=project_id, tool=name, item_id=item_id, ok=False, duration_ms=dur)
                return _mcp_text_result({"error": "missing_goal_or_facts"}, is_error=True)

            sem_doc = None
            if arguments.get("use_semantic_index", True):
                sem_path = app.db_path.parent / "atlas_cache" / "kb_semantic.json"
                if sem_path.is_file():
                    try:
                        sem_doc = json.loads(sem_path.read_text(encoding="utf-8"))
                    except Exception:
                        sem_doc = None
                elif cfg.get("kb_root") and cfg.get("pm_atlas_bin") and cfg["kb_root"].is_dir() and cfg["pm_atlas_bin"].is_file():
                    try:
                        _, sp, _ = _ensure_atlas_cache(
                            data_dir=app.db_path.parent,
                            kb_root=cfg["kb_root"],
                            pm_atlas_bin=cfg["pm_atlas_bin"],
                        )
                        sem_doc = json.loads(sp.read_text(encoding="utf-8"))
                    except Exception:
                        sem_doc = None

            max_p = max(1, min(16, int(arguments.get("max_bridge_premises", 12))))
            top_k = max(1, min(10, int(arguments.get("top_k", 5))))
            res = mpd.discover_multi_premise_bridges(
                goal=goal_s,
                available_facts=[str(x) for x in facts_in],
                semantic_doc=sem_doc,
                slot_id="v4.36.0_mathlib-fc4f59e5",
                max_bridge_premises=max_p,
                top_k=top_k,
            )
            dur = max(1, (time.perf_counter_ns() - t0) // 1_000_000)
            top_cid = candidate_id or (str(res["candidates"][0]["candidate_id"]) if res.get("candidates") else "")
            t_ok = bool(res.get("trajectory_ok"))
            _record_engine_event(
                app, actor, project_id=project_id, tool=name, item_id=item_id, ok=t_ok, duration_ms=dur,
                extra={
                    "tool_version": str(res.get("tool_version") or "multi-premise-discovery/v1.2"),
                    "obstacle_id": obstacle_id,
                    "candidate_id": top_cid,
                    "error_category": "none" if t_ok else "math_gap",
                    "candidates": len(res.get("candidates") or []),
                    "sub_bridges": len(res.get("sub_bridges") or []),
                },
            )
            if obstacle_id:
                res["obstacle_id"] = obstacle_id
            return _mcp_text_result(res, is_error=not t_ok)

        if name == "pm725_verify_free_statement":
            from research.relation_evidence import free_statement as fs

            req = {
                "schema": fs.REQUEST_SCHEMA,
                "case_id": str(arguments.get("case_id") or item_id or "mcp-case"),
                "mode": "primitive",
                "var_binders": list(arguments.get("var_binders") or []),
                "context": list(arguments.get("context") or []),
                "bridge": dict(arguments.get("bridge") or {}),
                "goal": str(arguments.get("goal") or ""),
                "proof_hints": dict(arguments.get("proof_hints") or {}),
                "check_premises_from_context": bool(arguments.get("check_premises_from_context", True)),
                "check_minimality": bool(arguments.get("check_minimality", True)),
                "verify_bridge_self_proof": bool(arguments.get("verify_bridge_self_proof", True)),
                "require_bridge_used": bool(arguments.get("require_bridge_used", True)),
                "timeout_secs": max(5, min(60, int(arguments.get("timeout_secs", 45)))),
            }
            v_res = fs.verify_free_statement(req, lean_bin=cfg.get("lean_bin"), repo_root=REPO_ROOT)
            dur = max(1, (time.perf_counter_ns() - t0) // 1_000_000)
            k_ok = bool(v_res.get("kernel_verified"))
            s_ok = bool(v_res.get("bridge_self_verified"))
            err_cat = _classify_verify_error(v_res)
            v_res["tool_version"] = "pm725-verify-free-statement/v2"
            v_res["error_category"] = err_cat
            if obstacle_id:
                v_res["obstacle_id"] = obstacle_id
            if candidate_id:
                v_res["candidate_id"] = candidate_id
            _record_engine_event(
                app, actor, project_id=project_id, tool=name, item_id=req["case_id"], ok=k_ok, duration_ms=dur,
                extra={
                    "tool_version": "pm725-verify-free-statement/v2",
                    "obstacle_id": obstacle_id,
                    "candidate_id": candidate_id,
                    "error_category": err_cat,
                    "kernel_verified": k_ok,
                    "bridge_self_verified": s_ok,
                    "reason": str(v_res.get("reason") or ""),
                },
            )
            return _mcp_text_result(v_res, is_error=not k_ok)

        if name == "pm725_atlas_query":
            kb_root = cfg.get("kb_root")
            atlas_bin = cfg.get("pm_atlas_bin")
            query = str(arguments.get("query") or "").strip()
            limit = max(1, min(20, int(arguments.get("limit", 8))))
            if not kb_root or not kb_root.is_dir() or not atlas_bin or not atlas_bin.is_file():
                dur = max(1, (time.perf_counter_ns() - t0) // 1_000_000)
                _record_engine_event(
                    app, actor, project_id=project_id, tool=name, item_id=item_id, ok=False, duration_ms=dur,
                    extra={"tool_version": "pm725-atlas-query/v2", "obstacle_id": obstacle_id, "error_category": "env_error", "retrieval_status": "query_failed"},
                )
                return _mcp_text_result(
                    {"ok": False, "error": "atlas_or_kb_root_not_configured", "retrieval_status": "query_failed", "hits": [], "direct_hit_count": 0, "fallback_recommendations": []},
                    is_error=True,
                )
            if not query:
                return _mcp_text_result({"ok": False, "error": "empty_query", "retrieval_status": "query_failed", "hits": [], "direct_hit_count": 0, "fallback_recommendations": []}, is_error=True)
            atlas_path, _, graph_path = _ensure_atlas_cache(
                data_dir=app.db_path.parent,
                kb_root=kb_root,
                pm_atlas_bin=atlas_bin,
            )
            indexed_entries_count = 0
            try:
                adoc = json.loads(atlas_path.read_text(encoding="utf-8"))
                indexed_entries_count = len(adoc.get("entries") or [])
            except Exception:
                indexed_entries_count = 0
            pq = subprocess.run(
                [str(atlas_bin), "query", "--atlas", str(atlas_path), "--query", query, "--limit", str(limit)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
            )
            hits: list[Any] = []
            if pq.returncode == 0 and pq.stdout.strip():
                try:
                    qd = json.loads(pq.stdout)
                    if isinstance(qd, dict):
                        for k in ("entries", "results", "hits", "items"):
                            if isinstance(qd.get(k), list):
                                hits = qd[k]
                                break
                    elif isinstance(qd, list):
                        hits = qd
                except json.JSONDecodeError:
                    hits = []
            if pq.returncode != 0:
                retrieval_status = "query_failed"
                err_cat = "env_error"
            elif indexed_entries_count == 0:
                retrieval_status = "kb_empty"
                err_cat = "none"
            elif not hits:
                retrieval_status = "zero_direct_hits"
                err_cat = "none"
            else:
                retrieval_status = "direct_hit"
                err_cat = "none"
            neighbors: dict[str, list[str]] = {}
            if graph_path.is_file() and hits:
                try:
                    gdoc = json.loads(graph_path.read_text(encoding="utf-8"))
                    adj: dict[str, set[str]] = {}
                    for e in gdoc.get("edges") or []:
                        if isinstance(e, dict):
                            s = e.get("from") or e.get("src") or e.get("source")
                            t = e.get("to") or e.get("dst") or e.get("target")
                            if isinstance(s, str) and isinstance(t, str):
                                adj.setdefault(s, set()).add(t)
                                adj.setdefault(t, set()).add(s)
                    for h in hits:
                        if isinstance(h, dict):
                            qn = h.get("qualified_name") or h.get("decl_name") or h.get("id")
                            if isinstance(qn, str) and qn in adj:
                                neighbors[qn] = sorted(adj[qn])[:8]
                except Exception:
                    pass
            dur = max(1, (time.perf_counter_ns() - t0) // 1_000_000)
            ok = pq.returncode == 0
            _record_engine_event(
                app, actor, project_id=project_id, tool=name, item_id=item_id, ok=ok, duration_ms=dur,
                extra={
                    "tool_version": "pm725-atlas-query/v2",
                    "obstacle_id": obstacle_id,
                    "error_category": err_cat,
                    "retrieval_status": retrieval_status,
                    "hits": len(hits),
                },
            )
            return _mcp_text_result(
                {
                    "ok": ok,
                    "tool_version": "pm725-atlas-query/v2",
                    "parameters": {"query": query, "limit": limit},
                    "retrieval_status": retrieval_status,
                    "indexed_entries_count": indexed_entries_count,
                    "direct_hit_count": len(hits),
                    "query": query,
                    "hits": hits,
                    "fallback_recommendations": [],
                    "graph_neighbors": neighbors,
                    "duration_ms": dur,
                    **({"obstacle_id": obstacle_id} if obstacle_id else {}),
                },
                is_error=not ok,
            )

        if name == "pm725_parity_probe":
            import tempfile as _tf

            engine = str(arguments.get("engine") or "")
            mode = str(arguments.get("mode") or "")
            n_val = max(10, min(200_000, int(arguments.get("n", 200))))
            t_sec = max(5, min(60, int(arguments.get("timeout_secs", 30))))
            cmd: list[str]
            if engine == "pm-parity-lab":
                bin_p = cfg.get("pm_parity_bin")
                if not bin_p or not bin_p.is_file():
                    return _mcp_text_result({"error": "pm_parity_lab_not_configured"}, is_error=True)
                if mode == "bench":
                    cmd = [str(bin_p), "bench", "--n", str(n_val), "--max-n", str(n_val), "--timeout-secs", str(t_sec)]
                    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=t_sec + 5)
                    raw_out = proc.stdout.strip()
                elif mode == "run-anti-cheat":
                    with _tf.TemporaryDirectory(prefix="pm725-ac-") as td:
                        cmd = [str(bin_p), "run-anti-cheat", "--out-dir", td]
                        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=t_sec + 5)
                        raw_out = proc.stdout.strip()
                else:
                    return _mcp_text_result({"error": "unsupported_mode", "allowed": ["bench", "run-anti-cheat"]}, is_error=True)
            elif engine == "pm-math-core":
                bin_m = cfg.get("pm_math_core_bin")
                if not bin_m or not bin_m.is_file():
                    return _mcp_text_result({"error": "pm_math_core_not_configured"}, is_error=True)
                if mode in ("parity-spectrum", "minor-arc-energy"):
                    cmd = [str(bin_m), mode, "--n", str(n_val)]
                elif mode == "vaughan-check":
                    u_val = max(2, min(1000, int(arguments.get("u", 10))))
                    v_val = max(2, min(1000, int(arguments.get("v", 10))))
                    cmd = [str(bin_m), mode, "--n", str(n_val), "--u", str(u_val), "--v", str(v_val)]
                else:
                    return _mcp_text_result({"error": "unsupported_mode", "allowed": ["parity-spectrum", "vaughan-check", "minor-arc-energy"]}, is_error=True)
                proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=t_sec + 5)
                raw_out = proc.stdout.strip()
            else:
                return _mcp_text_result({"error": "unsupported_engine"}, is_error=True)

            dur = max(1, (time.perf_counter_ns() - t0) // 1_000_000)
            ok = proc.returncode == 0
            parsed_out: Any
            try:
                parsed_out = json.loads(raw_out) if raw_out else {}
            except json.JSONDecodeError:
                parsed_out = {"raw_tail": raw_out[-1000:]}
            out_sha = _sha256_text(raw_out)
            _record_engine_event(
                app, actor, project_id=project_id, tool=name, item_id=item_id, ok=ok, duration_ms=dur,
                extra={
                    "tool_version": "pm725-parity-probe/v2",
                    "obstacle_id": obstacle_id,
                    "error_category": "none" if ok else "env_error",
                    "engine": engine,
                    "mode": mode,
                    "n": n_val,
                },
            )
            return _mcp_text_result(
                {
                    "ok": ok,
                    "tool_version": "pm725-parity-probe/v2",
                    "engine": engine,
                    "mode": mode,
                    "exit_code": proc.returncode,
                    "output_sha256": out_sha,
                    "duration_ms": dur,
                    "result": parsed_out,
                    "stderr_tail": (proc.stderr or "")[-400:],
                    **({"obstacle_id": obstacle_id} if obstacle_id else {}),
                },
                is_error=not ok,
            )

    if name == "pm725_list_items":
        st, data = app.handle_request("GET", f"/api/v4/projects/{project_id}/work?limit=50", actor, None)
        if st != 200:
            return _mcp_text_result({"http_status": st, **data}, is_error=True)
        return _mcp_text_result({"project_id": project_id, "arm_id": actor.get("arm_id"), "items": data["items"], "format_notice": BARE_PROP_NOTICE})

    if name == "pm725_get_arm_status":
        st, sb = app.handle_get_scoreboard(project_id, actor)
        if st != 200:
            return _mcp_text_result({"http_status": st, **sb}, is_error=True)
        st_w, wdata = app.handle_request("GET", f"/api/v4/projects/{project_id}/work?limit=50", actor, None)
        pending = [w["item_id"] for w in (wdata.get("items") or []) if w["status"] in ("OPEN", "LEASED")] if st_w == 200 else []
        return _mcp_text_result({**sb, "pending_item_ids": pending})

    if name == "pm725_claim_item":
        if actor["role"] != "prover" or not actor.get("arm_id"):
            return _mcp_text_result({"error": "prover_required"}, is_error=True)
        iid = str(arguments.get("item_id") or "").strip()
        if not iid:
            return _mcp_text_result({"error": "missing_item_id"}, is_error=True)
        wid = f"{actor['arm_id']}__{iid}"
        st_w, w = app.handle_request("GET", f"/api/v4/projects/{project_id}/work/{wid}", actor, None)
        if st_w != 200:
            return _mcp_text_result({"http_status": st_w, **w}, is_error=True)
        if w["status"] == "OPEN":
            st_c, claimed = app.handle_request(
                "POST",
                f"/api/v4/projects/{project_id}/work/{wid}/claim",
                actor,
                {"work_version": w["work_version"], "expected_epoch": w["lease_epoch"]},
            )
            if st_c != 200:
                return _mcp_text_result({"http_status": st_c, **claimed}, is_error=True)
            st_w, w = app.handle_request("GET", f"/api/v4/projects/{project_id}/work/{wid}", actor, None)
        return _mcp_text_result(
            {
                "project_id": project_id,
                "work_id": wid,
                "item_id": iid,
                "arm_id": actor["arm_id"],
                "status": w["status"],
                "work_version": w["work_version"],
                "lease_epoch": w["lease_epoch"],
                "claimed_at_ms": w.get("claimed_at_ms"),
                "task": w["spec"]["task"],
                "format_notice": BARE_PROP_NOTICE,
            }
        )

    if name == "pm725_lint_response":
        resp_obj = arguments.get("response")
        if not isinstance(resp_obj, dict):
            return _mcp_text_result({"error": "response_must_be_object"}, is_error=True)
        strict = bool(arguments.get("strict", True))
        report = _lint_single_response(resp_obj, pack_doc)
        passed = report["strict_ok"] if strict else report["ok"]
        return _mcp_text_result(report, is_error=not passed)

    if name == "pm725_submit_response":
        if actor["role"] != "prover" or not actor.get("arm_id"):
            return _mcp_text_result({"error": "prover_required"}, is_error=True)
        iid = str(arguments.get("item_id") or "").strip()
        resp_obj = arguments.get("response")
        strict = bool(arguments.get("strict", True))
        if not iid or not isinstance(resp_obj, dict):
            return _mcp_text_result({"error": "invalid_submit_arguments"}, is_error=True)
        if resp_obj.get("item_id") != iid:
            return _mcp_text_result({"error": "item_id_mismatch", "expected": iid, "got": resp_obj.get("item_id")}, is_error=True)

        wid = f"{actor['arm_id']}__{iid}"
        st_w, w = app.handle_request("GET", f"/api/v4/projects/{project_id}/work/{wid}", actor, None)
        if st_w != 200:
            return _mcp_text_result({"http_status": st_w, **w}, is_error=True)

        # 若客户端未填 duration_ms，先用服务端 claim -> submit 实测毫秒数填充，再做 strict 预检
        resp_to_store = json.loads(_canonical(resp_obj))
        now_ms = _now_ms()
        claimed_ms = int(w["claimed_at_ms"]) if w.get("claimed_at_ms") is not None else now_ms
        srv_elapsed = max(0, now_ms - claimed_ms)
        if isinstance(resp_to_store.get("usage"), dict) and resp_to_store["usage"].get("duration_ms") is None:
            resp_to_store["usage"]["duration_ms"] = srv_elapsed

        # 预检先于锁单：格式错误绝不消耗工单机会
        lint = _lint_single_response(resp_to_store, pack_doc)
        if (strict and not lint["strict_ok"]) or (not lint["ok"]):
            return _mcp_text_result(
                {"error": "lint_failed_work_not_locked", "lint": lint, "hint": "请修复格式/剥离标签后重新调用 pm725_submit_response"},
                is_error=True,
            )

        if w["status"] == "OPEN":
            st_c, c_res = app.handle_request(
                "POST",
                f"/api/v4/projects/{project_id}/work/{wid}/claim",
                actor,
                {"work_version": w["work_version"], "expected_epoch": w["lease_epoch"]},
            )
            if st_c != 200:
                return _mcp_text_result({"http_status": st_c, **c_res}, is_error=True)
            work_ver = c_res["work_version"]
            epoch = c_res["lease_epoch"]
        elif w["status"] == "LEASED" and w.get("holder_id") == actor["user_id"]:
            work_ver = w["work_version"]
            epoch = w["lease_epoch"]
        else:
            return _mcp_text_result({"error": "work_already_locked_or_unavailable", "status": w["status"]}, is_error=True)

        content_str = json.dumps(resp_to_store, ensure_ascii=False, indent=2) + "\n"
        cfg_sha = _sha256_text(content_str)
        req_id = str(arguments.get("request_id") or f"mcp-{actor['arm_id']}-{iid}-v{work_ver}-e{epoch}")
        st_d, receipt = app.handle_request(
            "POST",
            f"/api/v4/projects/{project_id}/work/{wid}/deliveries",
            actor,
            {
                "work_version": work_ver,
                "lease_epoch": epoch,
                "request_id": req_id,
                "kind": "bridge_candidate",
                "input_fingerprint": f"sha256:{cfg_sha}",
                "config_sha256": cfg_sha,
                "evidence_level": "mcp_blind_response",
                "content": content_str,
            },
        )
        if st_d != 200:
            return _mcp_text_result({"http_status": st_d, **receipt}, is_error=True)
        return _mcp_text_result({"ok": True, "locked": True, "item_id": iid, "receipt": receipt})

    if name == "pm725_export_and_freeze_arm":
        if actor["role"] != "prover" or not actor.get("arm_id"):
            return _mcp_text_result({"error": "prover_required"}, is_error=True)
        if export_dir is None:
            return _mcp_text_result({"error": "export_dir_not_configured"}, is_error=True)
        run_id = _validate_id("run_id", arguments.get("run_id"))
        system_id = _validate_id("system_id", arguments.get("system_id"))
        model_id = str(arguments.get("model_id") or "unspecified-model")
        arm_dir = export_dir / str(actor["arm_id"])
        out_resp = arm_dir / "responses.json"
        exp = export_arm_responses(
            db_path=app.db_path,
            project_id=project_id,
            arm_id=str(actor["arm_id"]),
            run_id=run_id,
            system_id=system_id,
            out_path=out_resp,
            model_id=model_id,
            allow_in_git=False,
        )
        result: dict[str, Any] = {**exp}
        if pack_doc is not None:
            from benchmarks.blind.blindlib.canonical import digest_obj
            from benchmarks.blind.blindlib.freeze import freeze_responses

            resp_doc = _loads_strict(out_resp.read_text(encoding="utf-8"))
            frozen = freeze_responses(resp_doc, pack_doc)
            frozen_path = arm_dir / "frozen.json"
            frozen_path.write_text(json.dumps(frozen, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
            result.update(
                {
                    "frozen_path": str(frozen_path),
                    "responses_sha256": frozen["responses_sha256"],
                    "frozen_sha256": digest_obj(frozen),
                    "frozen_file_sha256": _sha256_bytes(frozen_path.read_bytes()),
                    "pack_sha256": frozen["pack_sha256"],
                    "response_count": frozen["response_count"],
                }
            )
        return _mcp_text_result(result)

    return _mcp_text_result({"error": f"unknown_tool: {name}"}, is_error=True)


def handle_mcp_rpc(
    app: StandaloneV4App,
    actor: dict[str, Any],
    msg: dict[str, Any],
    *,
    project_id: str,
    pack_doc: dict[str, Any] | None = None,
    export_dir: Path | None = None,
    tool_cfg: dict[str, Path | None] | None = None,
) -> dict[str, Any] | None:
    """处理单条 JSON-RPC 2.0 MCP 消息；通知（无 id）返回 None。"""
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or not isinstance(msg.get("method"), str):
        return {"jsonrpc": "2.0", "id": msg.get("id") if isinstance(msg, dict) else None, "error": {"code": -32600, "message": "Invalid Request"}}
    rid = msg.get("id")
    method = msg["method"]
    params = msg.get("params") if isinstance(msg.get("params"), dict) else {}

    if "id" not in msg:
        return None
    if method == "initialize":
        proto = str(params.get("protocolVersion") or MCP_DEFAULT_PROTOCOL)
        return {
            "jsonrpc": "2.0",
            "id": rid,
            "result": {
                "protocolVersion": proto,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": MCP_SERVER_NAME, "version": MCP_SERVER_VERSION},
            },
        }
    if method == "ping":
        return {"jsonrpc": "2.0", "id": rid, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": rid, "result": {"tools": _mcp_tools_spec()}}
    if method == "tools/call":
        tname = str(params.get("name") or "")
        targs = params.get("arguments") or {}
        try:
            res = _mcp_call_tool(
                app,
                actor,
                project_id=project_id,
                name=tname,
                arguments=targs,
                pack_doc=pack_doc,
                export_dir=export_dir,
                tool_cfg=tool_cfg,
            )
            return {"jsonrpc": "2.0", "id": rid, "result": res}
        except Exception as exc:  # noqa: BLE001
            return {"jsonrpc": "2.0", "id": rid, "result": _mcp_text_result({"error": "tool_internal_error", "type": type(exc).__name__}, is_error=True)}
    return {"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": f"Method not found: {method}"}}


def _read_stdio_message(stdin_buf: Any) -> tuple[dict[str, Any] | None, str]:
    """自动识别行分隔 JSON-RPC 与 LSP `Content-Length:` 帧格式。"""
    while True:
        line = stdin_buf.readline()
        if not line:
            return None, "line"
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.lower().startswith(b"content-length:"):
            length = int(stripped.split(b":", 1)[1].strip())
            while True:
                hdr = stdin_buf.readline()
                if not hdr or hdr in (b"\r\n", b"\n"):
                    break
            body = stdin_buf.read(length)
            if not body:
                return None, "framed"
            return _loads_strict(body.decode("utf-8")), "framed"
        return _loads_strict(stripped.decode("utf-8")), "line"


def _write_stdio_message(stdout_buf: Any, obj: dict[str, Any], mode: str) -> None:
    raw = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if mode == "framed":
        stdout_buf.write(f"Content-Length: {len(raw)}\r\n\r\n".encode("ascii") + raw)
    else:
        stdout_buf.write(raw + b"\n")
    stdout_buf.flush()


def run_mcp_stdio(
    *,
    data_dir: Path,
    project_id: str,
    raw_token: str,
    pack_path: Path | None = None,
    export_dir: Path | None = None,
    allow_in_git: bool = False,
    lease_ttl_secs: int = DEFAULT_LEASE_TTL_SECS,
    tool_cfg: dict[str, Path | None] | None = None,
) -> int:
    if not allow_in_git:
        assert_not_in_git_dir(data_dir)
        if export_dir is not None:
            assert_not_in_git_dir(export_dir)
    pack_doc = _validate_seed_pack(pack_path) if pack_path is not None else None
    app = StandaloneV4App(data_dir / "state.sqlite3", lease_ttl_secs=lease_ttl_secs)
    try:
        actor = app.authenticate_raw_token(raw_token)
        if actor is None:
            print("MCP auth failed: invalid token", file=sys.stderr)
            return 2
        eff_export = export_dir or (data_dir / "export")
        eff_cfg = tool_cfg or _default_tool_cfg()
        stdin_buf = sys.stdin.buffer
        stdout_buf = sys.stdout.buffer
        while True:
            try:
                msg, mode = _read_stdio_message(stdin_buf)
            except (ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                _write_stdio_message(stdout_buf, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": str(exc)}}, "line")
                continue
            if msg is None:
                break
            resp = handle_mcp_rpc(
                app,
                actor,
                msg,
                project_id=project_id,
                pack_doc=pack_doc,
                export_dir=eff_export,
                tool_cfg=eff_cfg,
            )
            if resp is not None:
                _write_stdio_message(stdout_buf, resp, mode)
    finally:
        app.close()
    return 0


def make_http_server(
    app: StandaloneV4App,
    *,
    host: str = "127.0.0.1",
    port: int = 18787,
    project_id: str = "pm725-online-e1",
    pack_doc: dict[str, Any] | None = None,
    export_dir: Path | None = None,
) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        timeout = 30

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _reply(self, status: int, payload: dict[str, Any], *, head_only: bool = False) -> None:
            raw = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
            try:
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Vary", "Authorization, Cookie")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                if not head_only:
                    self.wfile.write(raw)
            except (BrokenPipeError, ConnectionResetError, OSError):
                return

        def _read_json_body(self) -> tuple[dict[str, Any] | None, tuple[int, dict[str, Any]] | None]:
            te = self.headers.get("Transfer-Encoding", "").strip()
            if te:
                return None, (400, {"error": "unsupported_transfer_encoding"})
            cl_vals = self.headers.get_all("Content-Length") or []
            if len(cl_vals) > 1:
                return None, (400, {"error": "invalid_project_request"})
            cl_raw = cl_vals[0] if cl_vals else "0"
            try:
                cl = int(cl_raw)
            except ValueError:
                return None, (400, {"error": "invalid_project_request"})
            if cl < 0:
                return None, (400, {"error": "invalid_project_request"})
            if cl > MAX_BODY_BYTES:
                return None, (413, {"error": "project_body_too_large"})
            raw_body = self.rfile.read(cl) if cl > 0 else b"{}"
            try:
                body = _loads_strict(raw_body.decode("utf-8"))
            except (UnicodeDecodeError, ValueError, json.JSONDecodeError):
                return None, (400, {"error": "invalid_project_json"})
            if not isinstance(body, dict):
                return None, (400, {"error": "invalid_project_json"})
            return body, None

        def _dispatch(self, method: str) -> None:
            try:
                auth = self.headers.get("Authorization", "")
                actor = app.authenticate(auth) if auth else None
                parsed = urllib.parse.urlsplit(self.path)

                if method == "POST" and parsed.path == "/mcp":
                    if actor is None:
                        self._reply(401, {"error": "unauthorized"})
                        return
                    body, err = self._read_json_body()
                    if err is not None:
                        self._reply(err[0], err[1])
                        return
                    rpc_resp = handle_mcp_rpc(
                        app,
                        actor,
                        body or {},
                        project_id=project_id,
                        pack_doc=pack_doc,
                        export_dir=export_dir,
                    )
                    if rpc_resp is None:
                        self.send_response(202)
                        self.send_header("Cache-Control", "no-store")
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    self._reply(200, rpc_resp)
                    return

                body = None
                if method in ("POST", "PUT"):
                    body, err = self._read_json_body()
                    if err is not None:
                        self._reply(err[0], err[1])
                        return
                status, payload = app.handle_request(method, self.path, actor, body)
                self._reply(status, payload, head_only=(method == "HEAD"))
            except (BrokenPipeError, ConnectionResetError):
                return
            except Exception:  # noqa: BLE001
                self._reply(500, {"error": "internal_error"})

        def do_GET(self) -> None:  # noqa: N802
            self._dispatch("GET")

        def do_HEAD(self) -> None:  # noqa: N802
            self._dispatch("HEAD")

        def do_OPTIONS(self) -> None:  # noqa: N802
            try:
                self.send_response(204)
                self.send_header("Allow", "GET, HEAD, POST, PUT, OPTIONS")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", "0")
                self.end_headers()
            except (BrokenPipeError, ConnectionResetError, OSError):
                return

        def do_POST(self) -> None:  # noqa: N802
            self._dispatch("POST")

        def do_PUT(self) -> None:  # noqa: N802
            self._dispatch("PUT")

    srv = ThreadingHTTPServer((host, port), Handler)
    srv.daemon_threads = True
    return srv


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="独立隔离的 ProofMesh v4 / MCP 双模盲测服务（零侵入正式服与 Staging）")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_init = sub.add_parser("init", help="在仓外目录初始化 SQLite 库、多角色 Token 文件与可选公开盲包工单")
    p_init.add_argument("--data-dir", required=True, type=Path)
    p_init.add_argument("--project-id", default="pm725-online-e1")
    p_init.add_argument("--seed-pack", type=Path)
    p_init.add_argument("--arms", default="arm_a,arm_b,arm_c")
    p_init.add_argument("--blind-window", action="store_true", help="启用盲窗门禁：submitting 阶段禁止 reviewer 查阅交付正文或提前退回")
    p_init.add_argument("--force", action="store_true", help="显式允许覆盖已初始化的数据目录")

    p_srv = sub.add_parser("serve", help="启动独立多线程 HTTP v4 + POST /mcp 测试服务")
    p_srv.add_argument("--data-dir", required=True, type=Path)
    p_srv.add_argument("--project-id", default="pm725-online-e1")
    p_srv.add_argument("--pack", type=Path, help="可选：挂载公开 pack.json 供 MCP 预检与冻结使用")
    p_srv.add_argument("--export-dir", type=Path, help="可选：MCP 导出目录（必须在 Git 外）")
    p_srv.add_argument("--host", default="127.0.0.1")
    p_srv.add_argument("--port", type=int, default=18787)
    p_srv.add_argument("--lease-ttl-secs", type=int, default=DEFAULT_LEASE_TTL_SECS)

    p_mcp = sub.add_parser("mcp-stdio", help="以标准 MCP stdio 模式启动（直挂 Codex/Claude Code/Antigravity/Cursor）")
    p_mcp.add_argument("--data-dir", required=True, type=Path)
    p_mcp.add_argument("--project-id", default="pm725-online-e1")
    p_mcp.add_argument("--token-file", type=Path, help="单角色隔离 Token 文件路径（优先于环境变量）")
    p_mcp.add_argument("--pack", type=Path, help="可选：挂载公开 pack.json 供预检与冻结使用")
    p_mcp.add_argument("--export-dir", type=Path, help="可选：导出目录（必须在 Git 外）")
    p_mcp.add_argument("--lease-ttl-secs", type=int, default=DEFAULT_LEASE_TTL_SECS)
    p_mcp.add_argument("--kb-root", type=Path, help="可选：Arm C 脱敏 KB 根目录（默认读取 PM_KB_ROOT）")
    p_mcp.add_argument("--pm-atlas-bin", type=Path, help="可选：pm-atlas 可执行文件（默认读取 PM_ATLAS_BIN）")
    p_mcp.add_argument("--pm-parity-bin", type=Path, help="可选：pm-parity-lab 可执行文件（默认读取 PM_PARITY_LAB_BIN）")
    p_mcp.add_argument("--pm-math-core-bin", type=Path, help="可选：pm-math-core 可执行文件（默认读取 PM_MATH_CORE_BIN）")
    p_mcp.add_argument("--lean-bin", type=Path, help="可选：lean 可执行文件（默认读取 PM_LEAN_BIN）")

    p_exp = sub.add_parser("export-responses", help="导出指定臂的 responses.json 与 timing_audit.json")
    p_exp.add_argument("--data-dir", required=True, type=Path)
    p_exp.add_argument("--project-id", default="pm725-online-e1")
    p_exp.add_argument("--arm", required=True)
    p_exp.add_argument("--run-id", required=True)
    p_exp.add_argument("--system-id", required=True)
    p_exp.add_argument("--model-id", default="unspecified-model")
    p_exp.add_argument("--out", required=True, type=Path)

    args = parser.parse_args(argv)
    if args.cmd == "init":
        arms = tuple(a.strip() for a in args.arms.split(",") if a.strip())
        summary = init_server_state(
            data_dir=args.data_dir,
            project_id=args.project_id,
            seed_pack_path=args.seed_pack,
            arms=arms,
            force=bool(args.force),
            blind_window=bool(args.blind_window),
        )
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "serve":
        assert_not_in_git_dir(args.data_dir)
        eff_export = args.export_dir or (args.data_dir / "export")
        assert_not_in_git_dir(eff_export)
        pack_doc = _validate_seed_pack(args.pack) if args.pack is not None else None
        app = StandaloneV4App(args.data_dir / "state.sqlite3", lease_ttl_secs=args.lease_ttl_secs)
        srv = make_http_server(
            app,
            host=args.host,
            port=args.port,
            project_id=args.project_id,
            pack_doc=pack_doc,
            export_dir=eff_export,
        )
        print(json.dumps({"listening": f"http://{args.host}:{args.port}", "mcp_endpoint": f"http://{args.host}:{args.port}/mcp", "data_dir": str(args.data_dir), "isolated": True}), flush=True)
        try:
            srv.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            srv.server_close()
            app.close()
        return 0
    if args.cmd == "mcp-stdio":
        tok_file = args.token_file or (Path(os.environ["PM725_MCP_TOKEN_FILE"]) if os.environ.get("PM725_MCP_TOKEN_FILE") else None)
        if tok_file is not None:
            raw_token = tok_file.read_text(encoding="utf-8").strip()
        else:
            raw_token = os.environ.get("PM725_MCP_TOKEN", "").strip()
        if not raw_token:
            print("missing token: pass --token-file or set PM725_MCP_TOKEN_FILE / PM725_MCP_TOKEN", file=sys.stderr)
            return 2
        return run_mcp_stdio(
            data_dir=args.data_dir,
            project_id=args.project_id,
            raw_token=raw_token,
            pack_path=args.pack,
            export_dir=args.export_dir,
            lease_ttl_secs=args.lease_ttl_secs,
            tool_cfg=_default_tool_cfg(
                kb_root=args.kb_root,
                pm_atlas_bin=args.pm_atlas_bin,
                pm_parity_bin=args.pm_parity_bin,
                pm_math_core_bin=args.pm_math_core_bin,
                lean_bin=args.lean_bin,
            ),
        )
    if args.cmd == "export-responses":
        summary = export_arm_responses(
            db_path=args.data_dir / "state.sqlite3",
            project_id=args.project_id,
            arm_id=args.arm,
            run_id=args.run_id,
            system_id=args.system_id,
            out_path=args.out,
            model_id=args.model_id,
        )
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
