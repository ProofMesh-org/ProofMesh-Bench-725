#!/usr/bin/env python3
"""独立隔离的 ProofMesh v4 联网测试服务（纯 Python 标准库，零侵入正式服与 Staging）。

设计目标：
1. 100% 不触碰线上 `proofmesh.goldbach.tech` 与 Staging `proofmesh.dwknowledge.cloud`；
2. 零外部依赖（`sqlite3` + `http.server.ThreadingHTTPServer` + `secrets`），数据目录
   强制在 Git 工作树之外（防止运行态数据库、Token 或测试交付物误入仓库）；
3. 严格兼容 `ProofMesh/docs/PROJECT_WORKBENCHES.md` 与 `contracts/pm-bridge/client.py`
   的 `/api/v4/projects` 契约：
   - 具名 Bearer Token 鉴权（`planner` / `prover` / `reviewer`）；
   - 集合分页（`claimable=true`、`pending=true`、`limit`、`after`）；
   - 租约轮次 `lease_epoch` 与过期自动释放；
   - `request_id` 严格幂等（同内容回放原回执，异内容 `409 request_id_conflict`）；
   - 正文 64 KiB 上限（`413 project_body_too_large`）；
   - 禁同人自审（`403 self_review_forbidden`）；
   - `needs_revision` 递增 `work_version` 重开、`accepted` 进入 `ACCEPTED` 且
     `verification_status` 始终保持 `unverified`（绝不伪造 `verified`）；
   - 全部响应带 `Cache-Control: no-store`。
4. 盲测安全硬门：
   - `init --seed-pack <pack.json>` 只接受公开可见包 `pm-blind/public-pack/v1`，
     检测到 `sealed_bundle` 或任何 `answer`/`salt`/`order_seed`/`proof_body` 键立即
     fail-closed 拒收，从物理上防止测试服务泄题；
   - 生成的 `tokens.json` 含随机高熵令牌，控制台仅打印角色名与文件路径，**绝不打印明文**。
5. 完整闭环：
   - `GET /api/v4/scoreboard?project_id=...`：脱敏多臂实时进度榜；
   - `export-responses --arm ...`：导出标准 `pm-blind/responses/v1` `responses.json`，
     无缝衔接 `bridge_lint.py` → `blind.py freeze` → 保管端 `blind.py score` / `verify`。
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
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

MAX_BODY_BYTES = 131_072  # 128 KiB JSON request body cap
MAX_CONTENT_BYTES = 65_536  # 64 KiB delivery content cap
DEFAULT_LEASE_TTL_SECS = 1800
SERVER_SCHEMA = "pm725.standalone-v4-test-server/v1"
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
ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}\Z")
SHA256_RE = re.compile(r"^[0-9a-f]{64}\Z")


def _is_exact_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool)


class ServerConfigError(ValueError):
    """配置或导入安全错误（fail-closed）。"""


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_text(text: str) -> str:
    return _sha256_bytes(text.encode("utf-8"))


def _canonical(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _now_ts() -> int:
    return int(time.time())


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
    # 即使目录尚未创建，也向上找到最近已存在的父目录检查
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


def _init_db(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), check_same_thread=False, isolation_level=None)
    conn.row_factory = sqlite3.Row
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
    return conn


def init_server_state(
    *,
    data_dir: Path,
    project_id: str = "pm725-online-e1",
    seed_pack_path: Path | None = None,
    arms: tuple[str, ...] = ("arm_a", "arm_b", "arm_c"),
    allow_in_git: bool = False,
    force: bool = False,
) -> dict[str, Any]:
    """初始化仓外 SQLite 数据库、随机多角色 Token 文件与可选公开盲包工单。"""
    if not allow_in_git:
        assert_not_in_git_dir(data_dir)
    _validate_id("project_id", project_id)
    data_dir.mkdir(parents=True, exist_ok=True)
    db_path = data_dir / "state.sqlite3"
    tokens_path = data_dir / "tokens.json"
    if not force and (db_path.exists() or tokens_path.exists()):
        raise ServerConfigError(f"data_dir already initialized (pass --force to overwrite): {data_dir}")

    if seed_pack_path is not None:
        if seed_pack_path.is_symlink() or not seed_pack_path.is_file():
            raise ServerConfigError(f"seed pack not a regular file: {seed_pack_path}")
        pack = json.loads(seed_pack_path.read_text(encoding="utf-8"))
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
        for idx, it in enumerate(pack_items):
            if not isinstance(it, dict) or (set(it) - ALLOWED_PUBLIC_ITEM_KEYS):
                raise ServerConfigError(f"seed pack items[{idx}] contains unexpected keys")
            task = it.get("task")
            if not isinstance(task, dict) or (set(task) - ALLOWED_TASK_KEYS):
                raise ServerConfigError(f"seed pack items[{idx}].task contains unexpected keys")
        if "pack_sha256" in pack:
            expected_sha = _sha256_text(_canonical({k: v for k, v in pack.items() if k != "pack_sha256"}))
            if pack["pack_sha256"] != expected_sha:
                raise ServerConfigError(f"seed pack pack_sha256 mismatch: {pack['pack_sha256']!r} != {expected_sha}")
    else:
        pack = None

    conn = _init_db(db_path)
    lock = threading.Lock()
    try:
        with lock:
            # 生成固定多角色测试身份（每次 init 生成高熵随机令牌）
            roster = [
                ("planner-lead", "planner", None),
                ("reviewer-1", "planner", None),
                ("reviewer-2", "planner", None),
                ("prover-arm-a", "prover", "arm_a"),
                ("prover-arm-b", "prover", "arm_b"),
                ("prover-arm-c", "prover", "arm_c"),
            ]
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
                "INSERT OR REPLACE INTO projects (project_id, title, owner_id, visibility, members_json, created_at) "
                "VALUES (?, ?, ?, 'private', ?, ?)",
                (project_id, f"ProofMesh-725 Standalone Test ({project_id})", "planner-lead", _canonical(member_ids), now),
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
                for arm in arms:
                    _validate_id("arm_id", arm)
                    for item in pack.get("items") or []:
                        iid = _validate_id("item_id", item["item_id"])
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
                            "INSERT OR REPLACE INTO works "
                            "(project_id, work_id, bench_id, manifest_version, kind, title, spec_json, source_json, "
                            "status, work_version, lease_epoch, holder_id, lease_expires_at, current_delivery_id, "
                            "arm_id, item_id, created_by, created_at) "
                            "VALUES (?, ?, 'parity-725', '1.0.0', 'blind_bridge', ?, ?, NULL, 'OPEN', 1, 0, NULL, NULL, NULL, ?, ?, 'planner-lead', ?)",
                            (project_id, wid, f"[{arm}] {iid}", _canonical(spec), arm, iid, now),
                        )
                        seeded_works += 1
    finally:
        conn.close()

    tokens_doc = {
        "schema": SERVER_SCHEMA,
        "project_id": project_id,
        "warning": "此文件含测试服 Bearer Token 明文，严禁提交 Git 或发到公开群；仅按角色私发。",
        "actors": token_records,
    }
    tokens_path.write_text(json.dumps(tokens_doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    try:
        os.chmod(tokens_path, 0o600)
    except OSError:
        pass

    return {
        "schema": SERVER_SCHEMA,
        "data_dir": str(data_dir),
        "db_path": str(db_path),
        "tokens_file": str(tokens_path),
        "project_id": project_id,
        "actors": sorted(token_records.keys()),
        "seeded_works": seeded_works,
    }


class StandaloneV4App:
    """线程安全的 SQLite 版 `/api/v4/projects` 状态机。"""

    def __init__(self, db_path: Path, *, lease_ttl_secs: int = DEFAULT_LEASE_TTL_SECS) -> None:
        self.db_path = db_path
        self.lease_ttl_secs = max(5, int(lease_ttl_secs))
        self.lock = threading.Lock()
        self.conn = _init_db(db_path)

    def close(self) -> None:
        with self.lock:
            self.conn.close()

    def authenticate(self, auth_header: str) -> dict[str, Any] | None:
        if not auth_header.startswith("Bearer "):
            return None
        raw = auth_header[7:].strip()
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
            w_rows = self.conn.execute("SELECT * FROM works WHERE project_id = ?", (pid,)).fetchall()
            d_rows = self.conn.execute("SELECT * FROM deliveries WHERE project_id = ?", (pid,)).fetchall()
        by_arm: dict[str, dict[str, Any]] = {}
        for w in w_rows:
            arm = w["arm_id"] or "unassigned"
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
        d_by_work = {d["delivery_id"]: d for d in d_rows}
        work_arm = {w["work_id"]: (w["arm_id"] or "unassigned") for w in w_rows}
        for d in d_rows:
            arm = work_arm.get(d["work_id"], "unassigned")
            slot = by_arm.setdefault(arm, {"total": 0, "open": 0, "leased": 0, "submitted": 0, "accepted": 0, "deliveries": 0, "pending_reviews": 0, "verified": 0})
            slot["deliveries"] += 1
            if d["review_status"] == "pending":
                slot["pending_reviews"] += 1
            if d["verification_status"] == "verified":
                slot["verified"] += 1
        return 200, {
            "schema": "pm725.standalone-v4-scoreboard/v1",
            "project_id": pid,
            "total_works": len(w_rows),
            "total_deliveries": len(d_by_work),
            "by_arm": by_arm,
            "note": "脱敏进度榜：仅反映流转状态，不含盲题答案或评分结论。",
        }

    def handle_request(self, method: str, raw_path: str, actor: dict[str, Any] | None, body: dict[str, Any] | None) -> tuple[int, dict[str, Any]]:
        parsed = urllib.parse.urlsplit(raw_path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=False)

        if method == "GET" and path == "/api/health":
            return 200, {"status": "ok", "service": "pm725-standalone-v4-test-server", "isolated": True}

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

        # Query param strictness
        is_collection = (method == "GET") and (len(parts) in (0, 2) and (not parts or parts[1] in ("work", "deliveries")))
        if not is_collection and parsed.query:
            return 400, {"error": "unexpected_query"}

        def page_params(allowed_flag: str | None = None) -> tuple[int, str | None, bool] | None:
            allowed = {"limit", "after"} | ({allowed_flag} if allowed_flag else set())
            if set(qs) - allowed:
                return None
            for k, v in qs.items():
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
                rows = self.conn.execute("SELECT * FROM projects ORDER BY project_id ASC").fetchall()
                vis = [
                    r for r in rows
                    if (self._is_member(r, actor["user_id"]) or r["visibility"] == "public")
                    and (after is None or r["project_id"] > after)
                ]
                page = vis[:limit]
                return 200, {
                    "items": [{"project_id": r["project_id"], "title": r["title"], "visibility": r["visibility"]} for r in page],
                    "next_after": page[-1]["project_id"] if len(vis) > limit else None,
                }

            # POST /api/v4/projects
            if method == "POST" and len(parts) == 0:
                if actor["role"] not in ("planner", "admin"):
                    return 403, {"error": "planner_required"}
                pid = (body or {}).get("project_id", "")
                title = (body or {}).get("title", "")
                if not ID_RE.match(str(pid)) or not isinstance(title, str) or not title.strip():
                    return 400, {"error": "invalid_project_request"}
                members = list({actor["user_id"], *(str(x) for x in ((body or {}).get("members") or []))})
                vis = (body or {}).get("visibility", "private")
                if vis not in ("private", "public"):
                    return 400, {"error": "invalid_project_request"}
                self.conn.execute(
                    "INSERT OR REPLACE INTO projects (project_id, title, owner_id, visibility, members_json, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                    (pid, title.strip(), actor["user_id"], vis, _canonical(members), now),
                )
                return 200, {"project_id": pid, "owner_id": actor["user_id"], "visibility": vis}

            pid = parts[0]
            proj, err = self._get_project_checked(pid, actor)
            if err or proj is None:
                return err[0], {"error": err[1]}

            # GET /api/v4/projects/{p}
            if method == "GET" and len(parts) == 1:
                benches = self.conn.execute("SELECT * FROM benches WHERE project_id = ? ORDER BY bench_id ASC", (pid,)).fetchall()
                return 200, {
                    "project_id": proj["project_id"],
                    "title": proj["title"],
                    "owner_id": proj["owner_id"],
                    "visibility": proj["visibility"],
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
                b = body or {}
                exp_rev = b.get("expected_revision")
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
                rows = self.conn.execute("SELECT * FROM works WHERE project_id = ? ORDER BY work_id ASC", (pid,)).fetchall()
                out_items = []
                for w in rows:
                    if after is not None and w["work_id"] <= after:
                        continue
                    # 多臂硬隔离：prover 只能看见自己所属 arm 的工单
                    if actor["role"] == "prover" and actor.get("arm_id") and w["arm_id"] and w["arm_id"] != actor["arm_id"]:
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
                if not ID_RE.match(wid):
                    return 400, {"error": "invalid_project_request"}
                spec = b.get("spec")
                if not isinstance(spec, dict):
                    return 400, {"error": "invalid_project_request"}
                bid = str(b.get("bench_id", "parity-725"))
                mver = str(b.get("manifest_version", "1.0.0"))
                kind = str(b.get("kind", "blind_bridge"))
                title = str(b.get("title", wid))
                self.conn.execute(
                    "INSERT INTO works (project_id, work_id, bench_id, manifest_version, kind, title, spec_json, source_json, status, work_version, lease_epoch, arm_id, item_id, created_by, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'OPEN', 1, 0, ?, ?, ?, ?)",
                    (pid, wid, bid, mver, kind, title, _canonical(spec), _canonical(b["source"]) if b.get("source") else None, spec.get("arm_id"), spec.get("item_id"), actor["user_id"], now),
                )
                return 200, {"project_id": pid, "work_id": wid, "bench_id": bid, "manifest_version": mver, "source": b.get("source")}

            # GET /api/v4/projects/{p}/work/{w}
            if method == "GET" and len(parts) == 3 and parts[1] == "work":
                wid = parts[2]
                w = self.conn.execute("SELECT * FROM works WHERE project_id = ? AND work_id = ?", (pid, wid)).fetchone()
                if w is None:
                    return 404, {"error": "project_resource_not_found"}
                if actor["role"] == "prover" and actor.get("arm_id") and w["arm_id"] and w["arm_id"] != actor["arm_id"]:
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
                    "verification_status": "unverified",
                    "events": [{"event_id": e["event_id"], "kind": e["kind"], "actor_id": e["actor_id"], "detail": json.loads(e["detail_json"]), "created_at": e["created_at"]} for e in ev_rows],
                }

            # POST /api/v4/projects/{p}/work/{w}/claim
            if method == "POST" and len(parts) == 4 and parts[1] == "work" and parts[3] == "claim":
                if not self._is_member(proj, actor["user_id"]):
                    return 403, {"error": "named_member_required"}
                wid = parts[2]
                w = self.conn.execute("SELECT * FROM works WHERE project_id = ? AND work_id = ?", (pid, wid)).fetchone()
                if w is None:
                    return 404, {"error": "project_resource_not_found"}
                if actor["role"] == "prover" and actor.get("arm_id") and w["arm_id"] and w["arm_id"] != actor["arm_id"]:
                    return 404, {"error": "project_resource_not_found"}
                b = body or {}
                if actor["role"] == "prover" and actor.get("arm_id") and w["arm_id"] and w["arm_id"] != actor["arm_id"]:
                    return 403, {"error": "arm_isolation_forbidden"}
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
                self.conn.execute(
                    "UPDATE works SET status = 'LEASED', lease_epoch = ?, holder_id = ?, lease_expires_at = ? WHERE project_id = ? AND work_id = ?",
                    (new_epoch, actor["user_id"], exp_at, pid, wid),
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
                }

            # POST /api/v4/projects/{p}/work/{w}/deliveries
            if method == "POST" and len(parts) == 4 and parts[1] == "work" and parts[3] == "deliveries":
                if not self._is_member(proj, actor["user_id"]):
                    return 403, {"error": "named_member_required"}
                wid = parts[2]
                b = body or {}
                req_id = b.get("request_id", "")
                content = b.get("content")
                cfg_sha = b.get("config_sha256", "")
                if not isinstance(req_id, str) or not ID_RE.match(req_id) or not isinstance(content, str) or not SHA256_RE.match(str(cfg_sha)):
                    return 400, {"error": "invalid_project_request"}
                c_bytes = content.encode("utf-8")
                if len(c_bytes) > MAX_CONTENT_BYTES:
                    return 413, {"error": "project_body_too_large"}
                c_sha = _sha256_bytes(c_bytes)

                # 先查严格幂等重放（即使已完成或复核结束也返回原回执）
                prev = self.conn.execute(
                    "SELECT * FROM deliveries WHERE project_id = ? AND work_id = ? AND author_id = ? AND request_id = ?",
                    (pid, wid, actor["user_id"], req_id),
                ).fetchone()
                if prev is not None:
                    if (
                        prev["content_sha256"] != c_sha
                        or prev["config_sha256"] != cfg_sha
                        or prev["kind"] != b.get("kind")
                        or prev["input_fingerprint"] != b.get("input_fingerprint")
                        or prev["evidence_level"] != b.get("evidence_level")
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
                if w is None:
                    return 404, {"error": "project_resource_not_found"}
                if actor["role"] == "prover" and actor.get("arm_id") and w["arm_id"] and w["arm_id"] != actor["arm_id"]:
                    return 404, {"error": "project_resource_not_found"}
                st = self._effective_status(w, now)
                if actor["role"] == "prover" and actor.get("arm_id") and w["arm_id"] and w["arm_id"] != actor["arm_id"]:
                    return 403, {"error": "arm_isolation_forbidden"}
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
                self.conn.execute(
                    "INSERT INTO deliveries (delivery_id, project_id, work_id, work_version, lease_epoch, version, request_id, kind, input_fingerprint, config_sha256, evidence_level, content, content_sha256, author_id, review_status, verification_status, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', 'unverified', ?)",
                    (did, pid, wid, ver, int(w["lease_epoch"]), ver, req_id, str(b.get("kind", "")), str(b.get("input_fingerprint", "")), cfg_sha, str(b.get("evidence_level", "engine_candidate")), content, c_sha, actor["user_id"], now),
                )
                self.conn.execute(
                    "UPDATE works SET status = 'SUBMITTED', holder_id = NULL, lease_expires_at = NULL, current_delivery_id = ? WHERE project_id = ? AND work_id = ?",
                    (did, pid, wid),
                )
                self._add_event(pid, wid, "delivery", actor["user_id"], {"delivery_id": did, "content_sha256": c_sha})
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
                    "verification_status": "unverified",
                }

            # GET /api/v4/projects/{p}/deliveries
            if method == "GET" and len(parts) == 2 and parts[1] == "deliveries":
                pp = page_params("pending")
                if pp is None:
                    return 400, {"error": "invalid_project_query"}
                limit, after, pending_only = pp
                w_cur = {
                    r["work_id"]: (r["current_delivery_id"], r["status"])
                    for r in self.conn.execute("SELECT work_id, current_delivery_id, status FROM works WHERE project_id = ?", (pid,)).fetchall()
                }
                rows = self.conn.execute("SELECT * FROM deliveries WHERE project_id = ? ORDER BY delivery_id ASC", (pid,)).fetchall()
                out_items = []
                for d in rows:
                    if after is not None and d["delivery_id"] <= after:
                        continue
                    # 多臂硬隔离：prover 只能看自己的交付物，不能偷看他臂作答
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
                if not self._is_member(proj, actor["user_id"]) or actor["role"] not in ("planner", "admin"):
                    return 403, {"error": "planner_required"}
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

                # 永不自动晋升 verification_status="verified"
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


def make_http_server(app: StandaloneV4App, *, host: str = "127.0.0.1", port: int = 18787) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _reply(self, status: int, payload: dict[str, Any]) -> None:
            raw = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Vary", "Authorization, Cookie")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _dispatch(self, method: str) -> None:
            auth = self.headers.get("Authorization", "")
            actor = app.authenticate(auth) if auth else None
            body: dict[str, Any] | None = None
            if method in ("POST", "PUT"):
                if self.headers.get("Transfer-Encoding", "").strip().lower() == "chunked":
                    self._reply(400, {"error": "unsupported_transfer_encoding"})
                    return
                cl_raw = self.headers.get("Content-Length", "0")
                try:
                    cl = int(cl_raw)
                except ValueError:
                    self._reply(400, {"error": "invalid_project_request"})
                    return
                if cl < 0:
                    self._reply(400, {"error": "invalid_project_request"})
                    return
                if cl > MAX_BODY_BYTES:
                    self._reply(413, {"error": "project_body_too_large"})
                    return
                raw_body = self.rfile.read(cl) if cl > 0 else b"{}"
                try:
                    body = json.loads(raw_body.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    self._reply(400, {"error": "invalid_project_json"})
                    return
                if not isinstance(body, dict):
                    self._reply(400, {"error": "invalid_project_json"})
                    return
            status, payload = app.handle_request(method, self.path, actor, body)
            self._reply(status, payload)

        def do_GET(self) -> None:  # noqa: N802
            self._dispatch("GET")

        def do_POST(self) -> None:  # noqa: N802
            self._dispatch("POST")

        def do_PUT(self) -> None:  # noqa: N802
            self._dispatch("PUT")

    return ThreadingHTTPServer((host, port), Handler)


def export_arm_responses(
    *,
    db_path: Path,
    project_id: str,
    arm_id: str,
    run_id: str,
    system_id: str,
    out_path: Path,
    model_id: str = "unspecified-model",
) -> dict[str, Any]:
    """将指定臂的最新交付物导出为标准 `pm-blind/responses/v1` `responses.json`。"""
    conn = _init_db(db_path)
    try:
        rows = conn.execute(
            """
            SELECT w.item_id, w.current_delivery_id, d.content, d.author_id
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
    for r in rows:
        iid = r["item_id"]
        if not iid:
            continue
        if r["content"] is None:
            responses.append(
                {
                    "schema": "pm-blind/response/v1",
                    "item_id": iid,
                    "status": "timeout",
                    "verdict": None,
                    "bridge": None,
                    "reason_code": None,
                    "explanation": "未在截止前提交交付物",
                    "usage": {"model_id": model_id, "tokens_used": None, "tokens_estimated": None, "duration_ms": 0},
                }
            )
            continue
        doc = json.loads(r["content"])
        res = doc.get("result") if isinstance(doc, dict) else {}
        bridge = res.get("bridge") if isinstance(res, dict) else None
        verdict = res.get("verdict") if isinstance(res, dict) else None
        if verdict not in ("derivable", "not_derivable"):
            verdict = "derivable" if isinstance(bridge, dict) and bridge.get("premises") and bridge.get("conclusion") else "not_derivable"
        reason_code = res.get("reason_code") if verdict == "not_derivable" else None
        if verdict == "not_derivable" and not reason_code:
            reason_code = "other"
        usage_in = res.get("usage") if isinstance(res.get("usage"), dict) else {}
        responses.append(
            {
                "schema": "pm-blind/response/v1",
                "item_id": iid,
                "status": "answered",
                "verdict": verdict,
                "bridge": bridge if verdict == "derivable" else None,
                "reason_code": reason_code,
                "explanation": str(res.get("explanation") or f"exported from standalone v4 server ({r['current_delivery_id']})"),
                "usage": {
                    "model_id": str(usage_in.get("model_id") or model_id),
                    "tokens_used": usage_in.get("tokens_used"),
                    "tokens_estimated": usage_in.get("tokens_estimated"),
                    "duration_ms": (
                        res.get("duration_ms")
                        if _is_exact_int(res.get("duration_ms"))
                        else (usage_in.get("duration_ms") if _is_exact_int(usage_in.get("duration_ms")) else None)
                    ),
                },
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
    return {"out_path": str(out_path), "arm_id": arm_id, "count": len(responses)}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="独立隔离的 ProofMesh v4 联网测试服务（零侵入正式服与 Staging）")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_init = sub.add_parser("init", help="在仓外目录初始化 SQLite 库、多角色 Token 文件与可选公开盲包工单")
    p_init.add_argument("--data-dir", required=True, type=Path)
    p_init.add_argument("--project-id", default="pm725-online-e1")
    p_init.add_argument("--seed-pack", type=Path)
    p_init.add_argument("--arms", default="arm_a,arm_b,arm_c")
    p_init.add_argument("--force", action="store_true", help="显式允许覆盖已初始化的数据目录")

    p_srv = sub.add_parser("serve", help="启动独立多线程 HTTP v4 测试服务")
    p_srv.add_argument("--data-dir", required=True, type=Path)
    p_srv.add_argument("--host", default="127.0.0.1")
    p_srv.add_argument("--port", type=int, default=18787)
    p_srv.add_argument("--lease-ttl-secs", type=int, default=DEFAULT_LEASE_TTL_SECS)

    p_exp = sub.add_parser("export-responses", help="导出指定臂的 responses.json")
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
        )
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "serve":
        assert_not_in_git_dir(args.data_dir)
        app = StandaloneV4App(args.data_dir / "state.sqlite3", lease_ttl_secs=args.lease_ttl_secs)
        srv = make_http_server(app, host=args.host, port=args.port)
        print(json.dumps({"listening": f"http://{args.host}:{args.port}", "data_dir": str(args.data_dir), "isolated": True}))
        try:
            srv.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            srv.server_close()
            app.close()
        return 0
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
