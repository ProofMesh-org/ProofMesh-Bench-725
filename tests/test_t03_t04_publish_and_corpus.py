"""T03 (publish whitelist & retryable push) and T04 (canonical promotion & audit_corpus)."""

from __future__ import annotations

import hashlib
import json
import multiprocessing
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[1]
BENCH_DIR = REPO_ROOT / "contracts" / "bench-1227"
if str(BENCH_DIR) not in sys.path:
    sys.path.insert(0, str(BENCH_DIR))

import handoff  # noqa: E402
from _blackboard_common import _PROCESS_LOCKS, _cross_platform_lock  # noqa: E402
from _gateway_sync import GitSyncWorker, is_forbidden_sync_path  # noqa: E402
from blackboard import BlackboardStore  # noqa: E402
from handoff import KB_CATEGORIES  # noqa: E402

KB_SEED_CANDIDATES = (
    REPO_ROOT / "external_kb",
    REPO_ROOT.parent / "ProofMesh-KB-LAMPAS",
)


def _find_kb_repo() -> Path | None:
    env_dir = os.environ.get("PM1227_KB_REPO_DIR", "").strip()
    if env_dir and (Path(env_dir) / "kb" / "v3" / "tools" / "audit_corpus.py").is_file():
        return Path(env_dir)
    for cand in KB_SEED_CANDIDATES:
        if (cand / "kb" / "v3" / "tools" / "audit_corpus.py").is_file():
            return cand
    return None


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], cwd=str(cwd), text=True, capture_output=True, check=False)


def _init_repo_with_remote(base: Path) -> tuple[Path, Path]:
    remote = base / "remote.git"
    work = base / "work"
    remote.mkdir()
    work.mkdir()
    assert _git(remote, "init", "--bare", "--initial-branch=main").returncode == 0
    assert _git(work, "init", "--initial-branch=main").returncode == 0
    assert _git(work, "config", "user.name", "TestBot").returncode == 0
    assert _git(work, "config", "user.email", "test@example.invalid").returncode == 0
    assert _git(work, "remote", "add", "origin", str(remote)).returncode == 0
    (work / "BLACKBOARD.md").write_text("# Initial\n", encoding="utf-8")
    assert _git(work, "add", "BLACKBOARD.md").returncode == 0
    assert _git(work, "commit", "-m", "init").returncode == 0
    assert _git(work, "push", "-u", "origin", "main").returncode == 0
    return work, remote


def _interrupt_after_conflict(work: Path) -> None:
    # Keep even an abandoned worktree inside the fixture's temporary directory.
    tempfile.tempdir = str(work.parent)
    worker = GitSyncWorker(work, writer_lock=threading.RLock(), auto_push=True)
    run = worker._run_git

    def interrupt(*args, **kwargs):
        result = run(*args, **kwargs)
        if "rebase" in args and result.returncode:
            tree = Path(args[1]) if args[0] == "-C" else work
            if b"<<<<<<<" in (tree / "blackboard/bounties.json").read_bytes():
                (work.parent / "at-conflict").write_bytes((work / "blackboard/bounties.json").read_bytes())
                os._exit(73)  # Simulate a crash before any Python cleanup.
        return result

    with patch.object(worker, "_run_git", side_effect=interrupt):
        worker.sync_once()


def _stub_lean_verify(source: str, declaration: str, lean_command=None, *, expected_type=None) -> dict:
    del lean_command
    axioms = ["propext", "Quot.sound"]
    decl = declaration.strip()
    return {
        "status": "kernel_checked",
        "exit_code": 0,
        "declaration": decl,
        "axioms": axioms,
        "stdout": f"'{decl}' depends on axioms: [{', '.join(axioms)}]",
        "stderr": "",
        "target_matched": bool(expected_type),
        "lean_version": "4.36.0",
    }


class T03PublishIsolationTests(unittest.TestCase):
    def test_forbidden_paths_excluded_and_pre_staged_rejected(self) -> None:
        self.assertTrue(is_forbidden_sync_path("kb/v3/_drafts/a.json"))
        self.assertTrue(is_forbidden_sync_path("kb/v3/_drafts/.drafts.lock"))
        self.assertTrue(is_forbidden_sync_path("blackboard/channels/finding.jsonl"))
        self.assertTrue(is_forbidden_sync_path("kb/v3/handoffs/x.json.tmp"))
        self.assertFalse(is_forbidden_sync_path("kb/v3/handoffs/x.json"))
        self.assertFalse(is_forbidden_sync_path("blackboard/bounties.json"))

        with tempfile.TemporaryDirectory() as td:
            work, _remote = _init_repo_with_remote(Path(td))
            (work / "kb" / "v3" / "_drafts").mkdir(parents=True)
            (work / "kb" / "v3" / "_drafts" / "secret-draft.json").write_text('{"x":1}\n', encoding="utf-8")
            (work / "kb" / "v3" / "_drafts" / ".drafts.lock").write_text("", encoding="utf-8")
            (work / "blackboard" / "channels").mkdir(parents=True)
            (work / "blackboard" / "channels" / "finding.jsonl").write_text('{"p":1}\n', encoding="utf-8")
            (work / "kb" / "v3" / "handoffs").mkdir(parents=True)
            (work / "kb" / "v3" / "handoffs" / "leftover.tmp").write_text("tmp", encoding="utf-8")
            (work / "BLACKBOARD.md").write_text("# Updated\n", encoding="utf-8")

            worker = GitSyncWorker(work, writer_lock=threading.RLock(), branch="main", auto_push=True)
            st = worker.sync_once()
            self.assertIsNone(st["last_error"])
            self.assertFalse(st["pending_dirty"])
            self.assertEqual(st["remote_ahead"], 0)
            committed = _git(work, "show", "--name-only", "--pretty=format:", "HEAD").stdout.splitlines()
            self.assertEqual([x for x in committed if x.strip()], ["BLACKBOARD.md"])

            # 强制预暂存草稿文件，sync_once 必须拒绝并 reset。
            assert _git(work, "add", "-f", "kb/v3/_drafts/secret-draft.json").returncode == 0
            (work / "BLACKBOARD.md").write_text("# Updated 2\n", encoding="utf-8")
            st2 = worker.sync_once()
            self.assertTrue(st2["pending_dirty"])
            self.assertIn("forbidden_staged_path", st2["last_error"] or "")
            cached = _git(work, "diff", "--cached", "--name-only").stdout.strip()
            self.assertEqual(cached, "")

    def test_forbidden_staged_version_survives_further_edits(self):
        worker, _, _ = self._diverged_board(conflict=False)
        rel = "kb/v3/_drafts/private.json"
        draft = worker.repo_dir / rel
        draft.parent.mkdir(parents=True)
        draft.write_bytes(b"staged")
        self.assertEqual(_git(worker.repo_dir, "add", "-f", rel).returncode, 0)
        draft.write_bytes(b"editing")
        self.assertEqual(worker.sync_once()["last_error"], f"forbidden_staged_path:{rel}")
        self.assertEqual(_git(worker.repo_dir, "show", ":" + rel).stdout, "staged")
        self.assertEqual(draft.read_bytes(), b"editing")

    def test_failed_push_retries_without_new_write(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            work, remote = _init_repo_with_remote(Path(td))
            bad_remote = Path(td) / "missing.git"
            assert _git(work, "remote", "set-url", "origin", str(bad_remote)).returncode == 0
            (work / "BLACKBOARD.md").write_text("# Offline change\n", encoding="utf-8")

            worker = GitSyncWorker(work, writer_lock=threading.RLock(), branch="main", auto_push=True)
            st1 = worker.sync_once()
            self.assertTrue(st1["pending_dirty"])
            self.assertIn("git_push_failed", st1["last_error"] or "")
            self.assertGreaterEqual(st1["remote_ahead"], 1)
            local_head = _git(work, "rev-parse", "HEAD").stdout.strip()

            # 恢复远端且不再写入任何文件，直接 sync_once 必须补推追平。
            assert _git(work, "remote", "set-url", "origin", str(remote)).returncode == 0
            st2 = worker.sync_once()
            self.assertIsNone(st2["last_error"])
            self.assertFalse(st2["pending_dirty"])
            self.assertEqual(st2["remote_ahead"], 0)
            self.assertEqual(st2["last_pushed_commit"], local_head)
            remote_head = _git(remote, "rev-parse", "refs/heads/main").stdout.strip()
            self.assertEqual(remote_head, local_head)

    def test_staged_rename_with_board_update_and_staged_deletion(self):
        for action in ("mv", "rm"):
            with self.subTest(action=action), tempfile.TemporaryDirectory() as td:
                work, remote = _init_repo_with_remote(Path(td))
                worker = GitSyncWorker(work, writer_lock=threading.RLock(), auto_push=True)
                (work / "tools").mkdir()
                (work / "tools/old.py").write_bytes(b"print(1)\n")
                self.assertIsNone(worker.sync_once()["last_error"])
                if action == "mv":
                    self.assertEqual(_git(work, "mv", "tools/old.py", "tools/new.py").returncode, 0)
                    (work / "BLACKBOARD.md").write_bytes(b"updated\n")
                else:
                    self.assertEqual(_git(work, "rm", "tools/old.py").returncode, 0)
                results = [worker.sync_once() for _ in range(2)]
                self.assertEqual([st["last_error"] for st in results], [None, None])
                self.assertFalse(any(st["pending_dirty"] for st in results))
                self.assertEqual(_git(remote, "ls-tree", "--name-only", "main", "tools/old.py").stdout, "")
                if action == "mv":
                    self.assertEqual(_git(remote, "show", "main:BLACKBOARD.md").stdout, "updated\n")
                    self.assertEqual(_git(remote, "show", "main:tools/new.py").stdout, "print(1)\n")

    def _diverged_board(self, *, conflict=True, peer_path=None):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        work, remote = _init_repo_with_remote(base)
        rel = "blackboard/bounties.json"
        board = work / rel
        board.parent.mkdir()
        board.write_bytes(b'{"bounties":[]}\n')
        (work / "README.md").write_bytes(b"original\n")
        (work / "CHANGELOG.md").write_bytes(b"base\n")
        self.assertEqual(_git(work, "add", rel, "README.md", "CHANGELOG.md").returncode, 0)
        self.assertEqual(_git(work, "commit", "-m", "base").returncode, 0)
        self.assertEqual(_git(work, "push").returncode, 0)
        peer = base / "peer"
        self.assertEqual(_git(base, "clone", str(remote), str(peer)).returncode, 0)
        target = peer / (peer_path or (rel if conflict else "BLACKBOARD.md"))
        target.write_bytes(b'{"bounties":[{"id":"peer"}]}\n')
        self.assertEqual(_git(peer, "add", str(target.relative_to(peer))).returncode, 0)
        self.assertEqual(_git(peer, "-c", "user.name=Peer", "-c", "user.email=peer@example.invalid",
                              "commit", "-m", "peer").returncode, 0)
        self.assertEqual(_git(peer, "push").returncode, 0)
        board.write_bytes(b'{"bounties":[{"id":"local"}]}\n')
        worker = GitSyncWorker(work, writer_lock=threading.RLock(), auto_push=True)
        return worker, board, remote

    def test_conflicting_push_restores_board_and_keeps_commit_for_retry(self):
        worker, board, remote = self._diverged_board()
        work = worker.repo_dir
        local = board.read_bytes()
        upstream = _git(remote, "rev-parse", "main").stdout
        for _ in range(2):  # Also cover a background retry without a new write.
            result = worker.sync_once()
            self.assertEqual(board.read_bytes(), local)
            self.assertTrue(result["pending_dirty"])
            self.assertIn("rebase_aborted", result["last_error"])
            self.assertEqual(result["remote_ahead"], 1)
            self.assertEqual(_git(work, "rev-parse", "HEAD").stdout.strip(), result["last_commit"])
            self.assertEqual(_git(work, "symbolic-ref", "--short", "HEAD").stdout.strip(), "main")
            self.assertFalse(_git(work, "ls-files", "--unmerged").stdout)
            self.assertEqual(_git(remote, "rev-parse", "main").stdout, upstream)

    def test_diverged_push_preserves_unrelated_readme(self):
        for staged in (False, True):
            with self.subTest(staged=staged):
                worker, board, remote = self._diverged_board(conflict=False)
                work = worker.repo_dir
                readme = work / "README.md"
                if staged:
                    readme.write_bytes(b"index\n")
                    self.assertEqual(_git(work, "add", "README.md").returncode, 0)
                readme.write_bytes(b"manual\n")
                result = worker.sync_once()
                self.assertIsNone(result["last_error"])
                self.assertFalse(result["pending_dirty"])
                self.assertEqual(readme.read_bytes(), b"manual\n")
                self.assertEqual(_git(work, "show", ":README.md").stdout, "index\n" if staged else "original\n")
                self.assertEqual(_git(remote, "show", "main:README.md").stdout, "original\n")
                self.assertEqual(_git(remote, "show", "main:blackboard/bounties.json").stdout.encode(), board.read_bytes())
                self.assertIn("peer", _git(work, "show", "HEAD:BLACKBOARD.md").stdout)

    def test_diverged_push_reports_overlapping_manual_edit(self):
        for deleted in (False, True):
            with self.subTest(deleted=deleted):
                worker, _, remote = self._diverged_board(peer_path="README.md")
                readme = worker.repo_dir / "README.md"
                if deleted:
                    readme.unlink()
                else:
                    readme.write_bytes(b"manual\n")
                upstream = _git(remote, "rev-parse", "main").stdout
                result = worker.sync_once()
                self.assertTrue(result["pending_dirty"])
                self.assertIn("README.md", result["last_error"])
                if deleted:
                    self.assertFalse(readme.exists())
                else:
                    self.assertEqual(readme.read_bytes(), b"manual\n")
                self.assertEqual(_git(remote, "rev-parse", "main").stdout, upstream)
                self.assertFalse(_git(worker.repo_dir, "ls-files", "--unmerged").stdout)

    def test_ignored_untracked_file_survives_upstream_addition(self):
        worker, board, remote = self._diverged_board(peer_path="notes.md")
        work = worker.repo_dir
        (work / ".git/info/exclude").write_bytes(b"notes.md\n")
        (work / "notes.md").write_bytes(b"private\n")
        self.assertEqual(_git(work, "check-ignore", "notes.md").returncode, 0)
        result = worker.sync_once()
        self.assertEqual((work / "notes.md").read_bytes(), b"private\n")
        self.assertTrue(result["pending_dirty"])
        self.assertIn("notes.md", result["last_error"])
        self.assertEqual(_git(remote, "show", "main:notes.md").stdout, '{"bounties":[{"id":"peer"}]}\n')
        self.assertEqual(_git(work, "show", "HEAD:blackboard/bounties.json").stdout.encode(), board.read_bytes())

    def test_manual_change_during_rebase_blocks_checkout(self):
        for deleted in (False, True):
            with self.subTest(deleted=deleted):
                worker, _, remote = self._diverged_board(peer_path="README.md")
                work = worker.repo_dir
                (work / "CHANGELOG.md").write_bytes(b"unrelated\n")
                readme = work / "README.md"
                upstream = _git(remote, "rev-parse", "main").stdout
                # Run the edit inside a real Git rebase, after the initial dirty scan.
                hook = work / ".git/hooks/pre-rebase"
                action = 'rm "$LIVE_README"' if deleted else 'echo manual > "$LIVE_README"'
                hook.write_bytes(f"#!/bin/sh\n{action}\n".encode())
                hook.chmod(0o755)
                with patch.dict(os.environ, LIVE_README=str(readme)), patch.object(
                    worker, "_run_git", wraps=worker._run_git
                ) as run:
                    result = worker.sync_once()
                if deleted:
                    self.assertFalse(readme.exists())
                else:
                    self.assertEqual(readme.read_bytes(), b"manual\n")
                self.assertTrue(result["pending_dirty"])
                self.assertNotIn("checkout", [call.args[0] for call in run.call_args_list])
                self.assertIn("local_changes_overlap:README.md", result["last_error"])
                self.assertEqual(_git(work, "show", "HEAD:README.md").stdout, "original\n")
                self.assertEqual(_git(remote, "rev-parse", "main").stdout, upstream)

    def test_new_write_during_push_is_committed_before_retry(self):
        worker, board, remote = self._diverged_board(conflict=False)
        run = worker._run_git
        newer = b'{"bounties":[{"id":"newer"}]}\n'

        def write_after_push(*args, **kwargs):
            result = run(*args, **kwargs)
            if args[0] == "push" and result.returncode:
                board.write_bytes(newer)
            return result

        with patch.object(worker, "_run_git", side_effect=write_after_push):
            result = worker.sync_once()
        self.assertIsNone(result["last_error"])
        self.assertFalse(result["pending_dirty"])
        self.assertEqual(board.read_bytes(), newer)
        self.assertEqual(_git(remote, "show", "main:blackboard/bounties.json").stdout.encode(), newer)

    def test_push_window_write_survives_rebase_conflict(self):
        worker, board, remote = self._diverged_board()
        work = worker.repo_dir
        # Only the second write conflicts. Autostash would leave conflict markers on restore.
        self.assertEqual(_git(work, "restore", "blackboard/bounties.json").returncode, 0)
        (work / "BLACKBOARD.md").write_bytes(b"first\n")
        upstream = _git(remote, "rev-parse", "main").stdout
        run = worker._run_git
        newer = b'{"bounties":[{"id":"during-push"}]}\n'

        def write_after_push(*args, **kwargs):
            result = run(*args, **kwargs)
            if args[0] == "push" and result.returncode:
                with _cross_platform_lock(board.parent / ".bounties.lock"):
                    board.write_bytes(newer)
            return result

        with patch.object(worker, "_run_git", side_effect=write_after_push):
            result = worker.sync_once()
        self.assertTrue(result["pending_dirty"])
        self.assertIn("rebase_aborted", result["last_error"])
        self.assertEqual(result["remote_ahead"], 2)
        self.assertEqual(board.read_bytes(), newer)
        self.assertEqual(_git(work, "show", "HEAD:blackboard/bounties.json").stdout.encode(), newer)
        self.assertEqual(_git(work, "rev-parse", "HEAD").stdout.strip(), result["last_commit"])
        self.assertFalse(_git(work, "ls-files", "--unmerged").stdout)
        self.assertEqual(_git(remote, "rev-parse", "main").stdout, upstream)

    def test_file_locks_cover_commit_rebase_and_checkout_but_not_network(self):
        worker, _, _ = self._diverged_board(conflict=False)
        held = []
        calls = {}
        run = worker._run_git

        @contextmanager
        def lock(path):
            with _cross_platform_lock(path):
                held.append(path.name)
                try:
                    yield
                finally:
                    held.pop()

        def observe(*args, **kwargs):
            calls[args[2] if args[0] == "-C" else args[0]] = tuple(held)
            return run(*args, **kwargs)

        with patch("_gateway_sync._cross_platform_lock", lock), patch.object(worker, "_run_git", side_effect=observe):
            result = worker.sync_once()
        self.assertIsNone(result["last_error"])
        for op in ("commit", "rebase", "checkout"):
            self.assertIn(op, calls)
            self.assertEqual(calls[op], (".drafts.lock", ".curate.lock", ".bounties.lock", ".routes.lock"))
        self.assertEqual(calls["push"], ())
        self.assertEqual(calls["fetch"], ())

    def test_offline_handoff_publication_holds_drafts_lock(self):
        item = handoff.ResearchHandoff(
            goal="Check a finite case", findings="Checked", assumptions=[], evidence=["log:1"],
            barriers="Finite only", next_steps=["Repeat"], conditionality="finite_numeric", author_id="alice",
        )
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "kb" / "v3"
            item.save_draft(root, "promoted")
            key = str((root / "_drafts" / ".drafts.lock").resolve())
            write = handoff._write
            locked = []

            def check_lock(path, doc):
                locked.append(key in _PROCESS_LOCKS and _PROCESS_LOCKS[key].locked())
                write(path, doc)

            with patch.object(handoff, "_write", side_effect=check_lock):
                item.save_to_kb_v3(root, "direct")
                handoff.promote_draft_to_kb_v3(
                    root, "promoted", decision="accepted", author_id="alice", reviewer_id="bob",
                )
            self.assertEqual(locked, [True, True])

    def test_manual_merge_and_cherry_pick_conflicts_are_left_alone(self):
        for op in ("merge", "cherry-pick"):
            with self.subTest(op=op):
                worker, board, remote = self._diverged_board()
                work = worker.repo_dir
                self.assertEqual(_git(work, "commit", "-am", "manual").returncode, 0)
                self.assertEqual(_git(work, "fetch", "origin").returncode, 0)
                self.assertNotEqual(_git(work, op, "origin/main").returncode, 0)
                unmerged = _git(work, "ls-files", "--unmerged").stdout
                self.assertTrue(unmerged)
                before = board.read_bytes(), _git(work, "rev-parse", "HEAD").stdout
                upstream = _git(remote, "rev-parse", "main").stdout
                result = worker.sync_once()
                self.assertTrue(result["pending_dirty"])
                self.assertEqual(_git(work, "ls-files", "--unmerged").stdout, unmerged)
                self.assertEqual((board.read_bytes(), _git(work, "rev-parse", "HEAD").stdout), before)
                self.assertEqual(_git(remote, "rev-parse", "main").stdout, upstream)

    def test_git_dir_error_includes_stderr(self):
        worker, _, _ = self._diverged_board()
        failure = subprocess.CompletedProcess([], 128, "", "fatal: bad git directory")
        with patch.object(worker, "_run_git", return_value=failure):
            with self.assertRaisesRegex(RuntimeError, "git_dir_unavailable.*bad git directory"):
                worker.sync_once()

    def test_crash_at_rebase_conflict_leaves_live_board_clean_and_retryable(self):
        worker, board, remote = self._diverged_board()
        local = board.read_bytes()
        upstream = _git(remote, "rev-parse", "main").stdout
        proc = multiprocessing.get_context("spawn").Process(target=_interrupt_after_conflict, args=(worker.repo_dir,))
        proc.start()
        proc.join(timeout=20)
        if proc.is_alive():
            proc.kill()
            proc.join()
        self.assertEqual(proc.exitcode, 73)
        self.assertEqual((worker.repo_dir.parent / "at-conflict").read_bytes(), local)
        self.assertEqual(board.read_bytes(), local)
        self.assertFalse(_git(worker.repo_dir, "ls-files", "--unmerged").stdout)
        result = worker.sync_once()
        self.assertTrue(result["pending_dirty"])
        self.assertIn("rebase_aborted", result["last_error"])
        self.assertEqual(board.read_bytes(), local)
        self.assertEqual(_git(remote, "rev-parse", "main").stdout, upstream)

    def test_clean_rebase_still_pushes_both_edits(self):
        worker, board, remote = self._diverged_board(conflict=False)
        result = worker.sync_once()
        self.assertIsNone(result["last_error"])
        self.assertFalse(result["pending_dirty"])
        self.assertEqual(_git(remote, "rev-parse", "main").stdout.strip(), result["last_pushed_commit"])
        self.assertIn("local", _git(remote, "show", "main:blackboard/bounties.json").stdout)
        self.assertIn("peer", _git(remote, "show", "main:BLACKBOARD.md").stdout)

    def test_existing_manual_rebase_is_left_alone(self):
        worker, board, _ = self._diverged_board()
        work = worker.repo_dir
        self.assertEqual(_git(work, "commit", "-am", "manual").returncode, 0)
        self.assertNotEqual(_git(work, "pull", "--rebase", "origin", "main").returncode, 0)
        original = board.read_bytes(), _git(work, "ls-files", "--unmerged").stdout
        self.assertTrue(original[1])
        result = worker.sync_once()
        self.assertTrue(result["pending_dirty"])
        self.assertEqual(result["last_error"], "git_rebase_in_progress")
        self.assertEqual((board.read_bytes(), _git(work, "ls-files", "--unmerged").stdout), original)

    def test_audit_corpus_gate_blocks_invalid_card(self) -> None:
        kb_src = _find_kb_repo()
        if kb_src is None:
            self.skipTest("ProofMesh-KB-LAMPAS checkout not available locally")
        with tempfile.TemporaryDirectory() as td:
            work, _remote = _init_repo_with_remote(Path(td))
            shutil.copytree(kb_src / "kb" / "v3", work / "kb" / "v3")
            # 写入一条损坏的正式卡片，必须触发 audit_corpus_failed 阻断提交。
            (work / "kb" / "v3" / "handoffs" / "bad-card.json").write_text('{"bad": true}\n', encoding="utf-8")
            worker = GitSyncWorker(work, writer_lock=threading.RLock(), branch="main", auto_push=False)
            st = worker.sync_once()
            self.assertTrue(st["pending_dirty"])
            self.assertIn("audit_corpus_failed", st["last_error"] or "")


class T04CanonicalPromotionAndAuditTests(unittest.TestCase):
    def test_six_promoted_card_types_pass_real_audit_corpus(self) -> None:
        kb_src = _find_kb_repo()
        if kb_src is None:
            self.skipTest("ProofMesh-KB-LAMPAS checkout not available locally")

        with tempfile.TemporaryDirectory() as td:
            kb_copy = Path(td) / "kb-repo"
            shutil.copytree(kb_src / "kb" / "v3", kb_copy / "kb" / "v3")
            baseline_docs = sum(len(list((kb_copy / "kb" / "v3" / cat).glob("*.json"))) for cat in KB_CATEGORIES)
            store = BlackboardStore(kb_copy)
            # 确认 seed 清单中存在至少一条 verified 无条件引理和一条路线/猜想。
            seeds = (kb_copy / "kb" / "v3" / "seed-v1.txt").read_text(encoding="utf-8").splitlines()
            first_lemma = next(Path(p).stem for p in seeds if p.startswith("lemmas/"))

            # 1. handoffs (reviewed)
            store.post_card(
                entry_id="t04-handoff-1", category="handoffs", author_id="alice",
                goal="Test canonical handoff promotion", findings="Findings summary",
                barriers="No further blocker", evidence=["log:t04-1"], next_steps=["Review next"],
            )
            store.review_draft(
                "t04-handoff-1", "bob", "accepted", "Checked handoff fields",
                model_id="claude-opus", verification_method="analytic_check", evidence_summary="Verified against source",
            )

            # 2. routes (reviewed, depends_on existing seed)
            store.post_card(
                entry_id="t04-route-1", category="routes", author_id="alice",
                goal="Test route promotion", findings="Uses existing seed lemma",
                barriers="Needs sharper error bound", depends_on=[first_lemma],
                evidence=["log:t04-2"], next_steps=["Test numerically"],
            )
            store.review_draft(
                "t04-route-1", "bob", "accepted", "Route dependency exists",
                model_id="claude-opus", verification_method="analytic_check", evidence_summary="Checked seed dependency",
            )

            # 3. tools (reviewed)
            store.post_card(
                entry_id="t04-tool-1", category="tools", author_id="alice",
                goal="Test tool promotion", findings="Reusable diagnostic spec",
                barriers="Prototype only", evidence=["log:t04-3"], next_steps=["Benchmark on N=1e6"],
            )
            store.review_draft(
                "t04-tool-1", "bob", "accepted", "Tool card valid",
                model_id="claude-opus", verification_method="analytic_check", evidence_summary="Checked tool contract",
            )

            # 4. barriers (self-false refuted, no refutes targets)
            store.post_card(
                entry_id="t04-barrier-1", category="barriers", author_id="alice",
                goal="Claim proved false", findings="Over-strong bound",
                barriers="Counterexample exists", evidence=["log:t04-4"], next_steps=["Record tombstone"],
            )
            store.review_draft(
                "t04-barrier-1", "bob", "refuted", "Direct counterexample disproves card",
                model_id="claude-opus", verification_method="counterexample", evidence_summary="Explicit witness n=6",
            )

            # 5. counterexamples (reviewed, refutes existing route t04-route-1)
            store.post_card(
                entry_id="t04-ce-1", category="counterexamples", author_id="carol",
                goal="Refute t04-route-1", findings="Found boundary witness",
                barriers="Only invalidates naive bound", refutes=["t04-route-1"],
                evidence=["log:t04-5"], next_steps=["Revise route assumptions"],
            )
            store.review_draft(
                "t04-ce-1", "dave", "refuted", "Witness refutes t04-route-1",
                model_id="claude-opus", verification_method="counterexample", evidence_summary="Recomputed witness",
            )

            # 6. lemmas (verified, bound Lean artifact + target_statement)
            lean_src = "theorem t04_ok : True := by trivial\n"
            store.post_card(
                entry_id="t04-lemma-1", category="lemmas", author_id="alice",
                goal="Verify trivial lemma", findings="Closed in Lean",
                barriers="None", evidence=["lean:t04_ok"], next_steps=["Reuse in downstream proofs"],
                target_statement="True",
            )
            orig_hook = BlackboardStore._run_lean_verify
            BlackboardStore._run_lean_verify = staticmethod(_stub_lean_verify)
            try:
                res = store.review_draft(
                    "t04-lemma-1", "bob", "accepted", "Kernel checked",
                    lean_source=lean_src, lean_declaration="t04_ok", expected_type="True",
                    model_id="claude-opus", verification_method="lean", evidence_summary="Lean check passed",
                )
            finally:
                BlackboardStore._run_lean_verify = orig_hook
            self.assertEqual(res["trust_state"], "verified")
            promoted_lemma = json.loads((kb_copy / "kb" / "v3" / "lemmas" / "t04-lemma-1.json").read_text(encoding="utf-8"))
            self.assertEqual(promoted_lemma["id"], "t04-lemma-1")
            self.assertIn("kb/v3/lemmas/t04-lemma-1.lean", promoted_lemma["artifact_paths"])
            self.assertEqual(
                promoted_lemma["artifact_hashes"]["kb/v3/lemmas/t04-lemma-1.lean"],
                hashlib.sha256(lean_src.encode("utf-8")).hexdigest(),
            )

            # 直接运行未修改的 audit_corpus.py，必须零报错通过！
            env = dict(os.environ)
            env["PYTHONPATH"] = str(BENCH_DIR)
            auditor = kb_copy / "kb" / "v3" / "tools" / "audit_corpus.py"
            proc = subprocess.run(
                [sys.executable, "-B", str(auditor), "--root", str(kb_copy / "kb" / "v3")],
                env=env, text=True, capture_output=True, check=False,
            )
            self.assertEqual(proc.returncode, 0, f"audit_corpus failed:\nSTDOUT: {proc.stdout}\nSTDERR: {proc.stderr}")
            summary = json.loads(proc.stdout)
            self.assertGreaterEqual(baseline_docs, 55)
            self.assertEqual(summary["documents"], baseline_docs + 6)
            self.assertIn("t04-ce-1", summary["invalidated_by"]["t04-route-1"])
            self.assertIn("t04-barrier-1", summary["invalidated_by"]["t04-barrier-1"])

            # 缺失边目标必须拒绝晋级
            store.post_card(
                entry_id="t04-bad-dep", category="routes", author_id="alice",
                goal="Broken edge", findings="Points nowhere",
                barriers="Missing dependency", depends_on=["does-not-exist-999"],
                evidence=["log:bad"], next_steps=["Fix dep"],
            )
            with self.assertRaises(ValueError):
                store.review_draft(
                    "t04-bad-dep", "bob", "accepted", "Should fail edge check",
                    model_id="claude-opus", verification_method="analytic_check", evidence_summary="Attempt promote",
                )
            self.assertFalse((kb_copy / "kb" / "v3" / "routes" / "t04-bad-dep.json").exists())


if __name__ == "__main__":
    unittest.main()
