"""Background Git synchronization for the blackboard repository."""

from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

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

    @contextmanager
    def _write_locks(self) -> Iterator[None]:
        # review_draft and CLI writers can bypass writer_lock. curate_digest
        # nests the bounty lock and continues writing the board after releasing it.
        with (
            self.writer_lock,
            _cross_platform_lock(self.repo_dir / "kb" / "v3" / "_drafts" / ".drafts.lock"),
            _cross_platform_lock(self.repo_dir / "blackboard" / ".curate.lock"),
            _cross_platform_lock(self.repo_dir / "blackboard" / ".bounties.lock"),
            _cross_platform_lock(self.repo_dir / "blackboard" / ".routes.lock"),
        ):
            yield

    def _operation_error(self) -> str | None:
        # Linked worktrees have their own Git operation state.
        git_dir = self._run_git("rev-parse", "--absolute-git-dir")
        if git_dir.returncode != 0:
            raise RuntimeError(f"git_dir_unavailable:{git_dir.stderr.strip()}")
        root = Path(git_dir.stdout.rstrip("\n"))
        if any((root / name).exists() for name in ("rebase-merge", "rebase-apply")):
            return "git_rebase_in_progress"
        for name in ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD"):
            if (root / name).exists():
                return f"git_{name[:-5].lower()}_in_progress"
        unmerged = self._run_git("ls-files", "--unmerged")
        if unmerged.returncode:
            return f"git_ls_files_failed:{unmerged.stderr.strip()}"
        return "git_unmerged_paths" if unmerged.stdout else None

    def _tracked_dirty_paths(self) -> tuple[set[str], str | None]:
        status = self._run_git("status", "--porcelain", "-z", "--no-renames", "--untracked-files=no")
        if status.returncode:
            return set(), f"git_status_failed:{status.stderr.strip()}"
        return {row[3:] for row in status.stdout.split("\0") if row}, None

    def _retry_locked(self) -> str | None:
        # Even a clean checkout can contain ignored files or receive manual
        # edits. Keep every intermediate rebase state in a disposable worktree.
        before, error = self._tracked_dirty_paths()
        if error:
            return error
        original = self._run_git("rev-parse", "HEAD")
        if original.returncode:
            return f"git_head_failed:{original.stderr.strip()}"
        with tempfile.TemporaryDirectory(prefix="blackboard-sync-") as tmp:
            tree = str(Path(tmp) / "retry")
            add = self._run_git("worktree", "add", "--detach", tree, original.stdout.strip())
            if add.returncode:
                return f"git_worktree_failed:{add.stderr.strip()}"
            try:
                try:
                    rebase = self._run_git("-C", tree, "rebase", "--no-autostash", "--no-update-refs",
                                           f"origin/{self.branch}", timeout=60.0)
                except subprocess.TimeoutExpired:
                    return "git_push_failed:rebase_failed:timeout"
                if rebase.returncode:
                    unmerged = self._run_git("-C", tree, "ls-files", "--unmerged")
                    reason = "rebase_aborted" if unmerged.stdout else "rebase_failed"
                    return f"git_push_failed:{reason}:{(rebase.stderr or rebase.stdout).strip()}"
                head = self._run_git("-C", tree, "rev-parse", "HEAD")
                if head.returncode:
                    return f"git_head_failed:{head.stderr.strip()}"
                delta = self._run_git("diff", "--name-only", "--no-renames", "-z",
                                      original.stdout.strip(), head.stdout.strip(), "--")
                if delta.returncode:
                    return f"git_diff_failed:{delta.stderr.strip()}"
                branch = self._run_git("symbolic-ref", "--short", "HEAD")
                current = self._run_git("rev-parse", "HEAD")
                if branch.returncode or branch.stdout.strip() != self.branch or current.stdout != original.stdout:
                    return "git_branch_changed"
                error = self._operation_error()
                if error:
                    return error
                # Checkout can silently recreate a manually deleted file.
                # Recheck after rebase, immediately before applying its result.
                local, error = self._tracked_dirty_paths()
                if error:
                    return error
                overlap = local.intersection(delta.stdout.split("\0"))
                if overlap:
                    return "git_push_failed:local_changes_overlap:" + ", ".join(sorted(overlap))
                if local != before:
                    return "git_push_failed:dirty_paths_changed:" + ", ".join(sorted(local ^ before))
                checkout = self._run_git("checkout", "--no-overwrite-ignore", "-B", self.branch, head.stdout.strip())
                if checkout.returncode:
                    return f"git_push_failed:local_changes:{checkout.stderr.strip()}"
            finally:
                # Discard only our temporary tree, including any unmerged index.
                self._run_git("worktree", "remove", "--force", tree)
        return None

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
        diff = self._run_git("diff", "--cached", "--no-renames", "--name-only", "-z")
        if diff.returncode != 0:
            return f"git_diff_cached_failed:{diff.stderr.strip()}"
        for rel in diff.stdout.split("\0"):
            if rel and is_forbidden_sync_path(rel):
                # Unstage only if the worktree still holds the staged version.
                same = self._run_git("--literal-pathspecs", "diff", "--quiet", "--", rel)
                if same.returncode == 0:
                    self._run_git("--literal-pathspecs", "reset", "--", rel)
                return f"forbidden_staged_path:{rel}"
        return None

    def _commit_locked(self, changes: list[str]) -> tuple[str | None, str | None]:
        error = self._check_staged_whitelist()
        if error:
            return None, error
        specs, add_specs = [], []
        for row in changes:
            path = row[3:]
            spec = f":(literal){path}"
            specs.append(spec)
            # A staged deletion (including the old side of git mv) is already
            # absent from the index. Commit it, but only add it if recreated.
            if row[0] != "D" or os.path.lexists(self.repo_dir / path):
                add_specs.append(spec)
        if add_specs:
            add = self._run_git("add", "--", *add_specs)
            if add.returncode:
                return None, f"git_add_failed:{add.stderr.strip()}"
        error = self._check_staged_whitelist()
        if error:
            return None, error
        # Keep unrelated pre-staged edits in the index and out of the commit.
        commit = self._run_git("commit", "--only", "-m", self.commit_message, "--", *specs)
        if commit.returncode:
            msg = (commit.stderr or commit.stdout).strip()
            return None, None if "nothing to commit" in msg.lower() else f"git_commit_failed:{msg}"
        head = self._run_git("rev-parse", "HEAD")
        if head.returncode:
            return None, f"git_head_failed:{head.stderr.strip()}"
        return head.stdout.strip(), None

    def _sync_local(self, *, retry: bool = False) -> tuple[str | None, str | None]:
        # Re-scan after validation, including files created during push/fetch.
        validated = False
        while True:
            with self._write_locks():
                error = self._operation_error()
                if error:
                    return None, error
                status = self._run_git("status", "--porcelain", "-z", "--no-renames", "--untracked-files=all",
                                       "--", *self.SYNC_PATHS, *_EXCLUDED_PATHSPECS)
                if status.returncode:
                    return None, f"git_status_failed:{status.stderr.strip()}"
                changes = [row for row in status.stdout.split("\0") if row]
                if not changes or validated:
                    sha, error = self._commit_locked(changes) if changes else (None, None)
                    if retry and not error:
                        error = self._retry_locked()
                    return sha, error
            error = self._run_validators()
            if error:
                return None, error
            validated = True

    def sync_once(self) -> dict[str, Any]:
        """本地提交与变基共用写锁；校验、推送与抓取均在锁外。"""
        if not (self.repo_dir / ".git").exists():
            self._set_result(error="kb_repo_not_git_checkout", dirty=False)
            return self.status()

        sha, error = self._sync_local()
        if error:
            self._set_result(error=error, dirty=True)
            return self.status()

        ahead = self._remote_ahead_count()
        if not self.auto_push or not (sha or ahead):
            self._set_result(commit=sha, remote_ahead=ahead or 0)
            return self.status()

        push = self._run_git("push", "origin", self.branch, timeout=60.0)
        if push.returncode:
            fetch = self._run_git("fetch", "origin", self.branch, timeout=60.0)
            if fetch.returncode:
                error = f"git_push_failed:fetch_failed:{(fetch.stderr or fetch.stdout).strip()}"
            else:
                extra, error = self._sync_local(retry=True)
                sha = extra or sha
                if not error:
                    push = self._run_git("push", "origin", self.branch, timeout=60.0)
            if not error and push.returncode:
                error = f"git_push_failed:{(push.stderr or push.stdout).strip()}"

        ahead = self._remote_ahead_count()
        if not error and ahead:
            error = f"git_push_incomplete:ahead={ahead}"
        head = self._run_git("rev-parse", "HEAD")
        pushed = head.stdout.strip() if head.returncode == 0 else sha
        self._set_result(
            commit=sha,
            pushed_commit=None if error else pushed,
            remote_ahead=ahead if ahead is not None else int(bool(error)),
            error=error,
            dirty=bool(error),
        )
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
