"""Background Git synchronization for the blackboard repository."""

from __future__ import annotations

import os
import re
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

from _blackboard_common import _cross_platform_lock
from _gateway_protocol import _now_iso

_URL_CREDS_RE = re.compile(r"(https?://)[^@\s/]+@", re.IGNORECASE)


def _sanitize_error(msg: str | None) -> str | None:
    if not msg:
        return None
    return _URL_CREDS_RE.sub(r"\1***@", str(msg))[:500]

_BENCH_DIR = str(Path(__file__).resolve().parent)
_PUBLIC_KB_V3_FILES = ("kb/v3/README.md", "kb/v3/seed-v1.txt")
_PUBLIC_KB_V3_CATEGORIES = (
    "problems",
    "routes",
    "lemmas",
    "conjectures",
    "barriers",
    "counterexamples",
    "experiments",
    "tools",
    "references",
    "handoffs",
)
_EXCLUDED_PATHSPECS = (
    ":(exclude,glob)kb/v3/_drafts",
    ":(exclude,glob)kb/v3/_drafts/**",
    ":(exclude,glob)**/_drafts/**",
    ":(exclude,glob)blackboard/channels",
    ":(exclude,glob)blackboard/channels/**",
    ":(exclude,glob)**/*.lock",
    ":(exclude,glob)**/*.tmp",
    ":(exclude,glob)**/.kbv3-*",
    ":(exclude,glob)**/__pycache__/**",
    ":(exclude,glob)**/*.pyc",
)


def is_forbidden_sync_path(rel_path: str) -> bool:
    """判定相对路径是否属于禁止自动公开同步的私密/草稿/临时文件。"""
    norm = rel_path.replace("\\", "/").lstrip("/")
    if not norm:
        return True
    parts = norm.split("/")
    name = parts[-1]
    if "_drafts" in parts:
        return True
    if norm == "blackboard/channels" or norm.startswith("blackboard/channels/"):
        return True
    if name.endswith(".lock") or name.endswith(".tmp") or name.startswith(".kbv3-"):
        return True
    if "__pycache__" in parts or name.endswith(".pyc"):
        return True
    return False


class GitSyncWorker:
    """后台串行 Git 同步器：严格白名单隔离 + 校验闸门 + 断网可恢复重推。"""

    SYNC_PATHS = (
        "BLACKBOARD.md",
        "blackboard/board.json",
        "blackboard/bounties.json",
        "blackboard/state.json",
        "blackboard/routes_board.json",
        "blackboard/MODERATOR_PROTOCOL.md",
        "tools",
        *_PUBLIC_KB_V3_FILES,
        *(f"kb/v3/{cat}" for cat in _PUBLIC_KB_V3_CATEGORIES),
    )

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
        self._last_pushed_commit: str | None = None
        self._remote_ahead = 0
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
                "last_pushed_commit": self._last_pushed_commit,
                "remote_ahead": self._remote_ahead,
                "last_error": self._last_error,
                "sync_count": self._sync_count,
            }

    def _run_git(self, *args: str, timeout: float = 45.0) -> subprocess.CompletedProcess[str]:
        env = dict(os.environ)
        env["GIT_TERMINAL_PROMPT"] = "0"
        return subprocess.run(
            ["git", *args],
            cwd=str(self.repo_dir),
            env=env,
            text=True,
            capture_output=True,
            timeout=timeout,
            check=False,
        )

    def _set_result(
        self,
        *,
        commit: str | None = None,
        pushed_commit: str | None = None,
        remote_ahead: int | None = None,
        error: str | None = None,
        dirty: bool = False,
    ) -> None:
        with self._status_lock:
            self._last_sync_at = _now_iso()
            if commit:
                self._last_commit = commit
                self._sync_count += 1
            if pushed_commit:
                self._last_pushed_commit = pushed_commit
            if remote_ahead is not None:
                self._remote_ahead = max(0, int(remote_ahead))
            self._last_error = _sanitize_error(error)
            self._dirty = dirty

    def _remote_ahead_count(self) -> int | None:
        """返回本地领先 origin/<branch> 的提交数；若远端引用不存在则返回 None。"""
        ref = f"origin/{self.branch}"
        chk = self._run_git("rev-parse", "--verify", ref)
        if chk.returncode != 0:
            return None
        cnt = self._run_git("rev-list", "--count", f"{ref}..HEAD")
        if cnt.returncode != 0:
            return None
        try:
            return max(0, int(cnt.stdout.strip()))
        except ValueError:
            return None

    def _rebase_in_progress(self) -> bool:
        # Linked worktrees use a .git file and have their own rebase state.
        git_dir = self._run_git("rev-parse", "--absolute-git-dir")
        if git_dir.returncode != 0:
            raise RuntimeError("git_dir_unavailable")
        root = Path(git_dir.stdout.rstrip("\n"))
        return any((root / name).exists() for name in ("rebase-merge", "rebase-apply"))

    def _pull_for_retry(self) -> str | None:
        with self.writer_lock:
            if self._rebase_in_progress():
                return "git_rebase_in_progress"
            # A concurrent write during push must survive. Defer a dirty tree
            # instead of risking a second conflict when Git reapplies a stash.
            try:
                pull = self._run_git("pull", "--rebase", "--no-autostash", "origin", self.branch, timeout=60.0)
                if pull.returncode == 0:
                    return None
                error = (pull.stderr or pull.stdout).strip()
            except subprocess.TimeoutExpired:
                error = "timeout"
            if self._rebase_in_progress():
                # Never release the writer lock with our conflict markers in
                # the live JSON. A failed abort must block subsequent commits.
                abort = self._run_git("rebase", "--abort")
                if abort.returncode != 0:
                    return "git_rebase_abort_failed:" + (abort.stderr or abort.stdout).strip()
                return f"git_push_failed:rebase_aborted:{error}"
            return f"git_push_failed:pull_failed:{error}"

    def _push_with_retry(self, current_sha: str | None) -> tuple[bool, str | None, int, str | None]:
        """执行推送（冲突时在 writer_lock 下自动 rebase 重试一次），返回 (ok, sha, ahead, error)。"""
        push = self._run_git("push", "origin", self.branch, timeout=60.0)
        if push.returncode != 0:
            error = self._pull_for_retry()
            if error:
                return False, current_sha, self._remote_ahead_count() or 1, error
            push = self._run_git("push", "origin", self.branch, timeout=60.0)
        head = self._run_git("rev-parse", "HEAD")
        sha = head.stdout.strip() if head.returncode == 0 else current_sha
        if push.returncode != 0:
            err = _sanitize_error((push.stderr or push.stdout).strip())
            ahead = self._remote_ahead_count()
            return False, sha, (ahead if ahead is not None else 1), f"git_push_failed:{err}"
        ahead = self._remote_ahead_count()
        if ahead is not None and ahead > 0:
            return False, sha, ahead, f"git_push_incomplete:ahead={ahead}"
        return True, sha, 0, None

    def _run_validators(self) -> str | None:
        """提交前执行 validate_kb.py 与 audit_corpus.py 双闸门校验。"""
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
                return f"validate_kb_failed:{(val.stderr or val.stdout).strip()}"

        auditor = self.repo_dir / "kb" / "v3" / "tools" / "audit_corpus.py"
        if auditor.is_file() and (self.repo_dir / "kb" / "v3" / "seed-v1.txt").is_file():
            env = dict(os.environ)
            prev_pp = env.get("PYTHONPATH", "")
            env["PYTHONPATH"] = f"{_BENCH_DIR}{os.pathsep}{prev_pp}" if prev_pp else _BENCH_DIR
            aud = subprocess.run(
                [sys.executable, "-B", str(auditor), "--root", str(self.repo_dir / "kb" / "v3")],
                cwd=str(self.repo_dir),
                env=env,
                text=True,
                capture_output=True,
                timeout=90.0,
                check=False,
            )
            if aud.returncode != 0:
                return f"audit_corpus_failed:{(aud.stderr or aud.stdout).strip()}"
        return None

    def _check_staged_whitelist(self) -> str | None:
        diff = self._run_git("-c", "core.quotepath=false", "diff", "--cached", "--name-only")
        if diff.returncode != 0:
            return f"git_diff_cached_failed:{diff.stderr.strip()}"
        for line in diff.stdout.splitlines():
            rel = line.strip()
            if rel and is_forbidden_sync_path(rel):
                self._run_git("reset")
                return f"forbidden_staged_path:{rel}"
        return None

    def sync_once(self) -> dict[str, Any]:
        """最小锁粒度同步：锁内仅做状态快照与 git add/commit，校验与网络推送在锁外执行。"""
        with self.writer_lock:
            if not (self.repo_dir / ".git").exists():
                self._set_result(error="kb_repo_not_git_checkout", dirty=False)
                return self.status()

            if self._rebase_in_progress():
                self._set_result(error="git_rebase_in_progress", dirty=True)
                return self.status()

            existing = [p for p in self.SYNC_PATHS if (self.repo_dir / p).exists()]
            pathspecs = [*existing, *_EXCLUDED_PATHSPECS] if existing else []

            has_changes = False
            if existing:
                st = self._run_git("-c", "core.quotepath=false", "status", "--porcelain", "--", *pathspecs)
                if st.returncode != 0:
                    self._set_result(error=f"git_status_failed:{st.stderr.strip()}", dirty=True)
                    return self.status()
                has_changes = bool(st.stdout.strip())

        if not has_changes:
            if self.auto_push:
                ahead = self._remote_ahead_count()
                if ahead is not None and ahead > 0:
                    head = self._run_git("rev-parse", "HEAD")
                    sha = head.stdout.strip() if head.returncode == 0 else None
                    ok, new_sha, rem_ahead, err = self._push_with_retry(sha)
                    self._set_result(
                        pushed_commit=(new_sha if ok else None),
                        remote_ahead=rem_ahead,
                        error=err,
                        dirty=not ok,
                    )
                    return self.status()
            self._set_result(remote_ahead=0, error=None, dirty=False)
            return self.status()

        # 慢校验（validate_kb.py / audit_corpus.py）在 writer_lock 外执行，避免阻塞普通黑板写入。
        val_err = self._run_validators()
        if val_err is not None:
            self._set_result(error=val_err, dirty=True)
            return self.status()

        with (
            self.writer_lock,
            _cross_platform_lock(self.repo_dir / "kb" / "v3" / "_drafts" / ".drafts.lock"),
            _cross_platform_lock(self.repo_dir / "blackboard" / ".bounties.lock"),
        ):
            # Validation ran outside the lock. A manual rebase may have started.
            if self._rebase_in_progress():
                self._set_result(error="git_rebase_in_progress", dirty=True)
                return self.status()
            # 清理历史残留暂存，防止夹带禁止路径被一并提交。
            staged_err = self._check_staged_whitelist()
            if staged_err is not None:
                self._set_result(error=staged_err, dirty=True)
                return self.status()

            add = self._run_git("add", "--", *pathspecs)
            if add.returncode != 0:
                self._set_result(error=f"git_add_failed:{add.stderr.strip()}", dirty=True)
                return self.status()

            staged_err = self._check_staged_whitelist()
            if staged_err is not None:
                self._set_result(error=staged_err, dirty=True)
                return self.status()

            commit = self._run_git("commit", "-m", self.commit_message)
            if commit.returncode != 0:
                msg = (commit.stderr or commit.stdout).strip()
                if "nothing to commit" not in msg.lower():
                    self._set_result(error=f"git_commit_failed:{msg}", dirty=True)
                    return self.status()
                sha = None
            else:
                head = self._run_git("rev-parse", "HEAD")
                sha = head.stdout.strip() if head.returncode == 0 else None

        # 网络推送在 writer_lock 外执行，防止远端抖动拖慢所有 /mcp 写入。
        if self.auto_push:
            ok, new_sha, rem_ahead, err = self._push_with_retry(sha)
            self._set_result(
                commit=sha,
                pushed_commit=(new_sha if ok else None),
                remote_ahead=rem_ahead,
                error=err,
                dirty=not ok,
            )
            return self.status()

        ahead = self._remote_ahead_count()
        self._set_result(commit=sha, remote_ahead=(ahead if ahead is not None else 0), error=None, dirty=False)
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
