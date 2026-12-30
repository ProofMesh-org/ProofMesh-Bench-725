"""Background Git synchronization for the blackboard repository."""

from __future__ import annotations

import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

from _gateway_protocol import _now_iso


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
