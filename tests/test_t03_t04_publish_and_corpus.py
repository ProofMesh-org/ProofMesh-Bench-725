"""T03 (publish whitelist & retryable push) and T04 (canonical promotion & audit_corpus)."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[1]
BENCH_DIR = REPO_ROOT / "contracts" / "bench-1227"
if str(BENCH_DIR) not in sys.path:
    sys.path.insert(0, str(BENCH_DIR))

from _gateway_sync import GitSyncWorker, is_forbidden_sync_path  # noqa: E402
from blackboard import BlackboardStore  # noqa: E402
from handoff import KB_CATEGORIES  # noqa: E402

KB_SEED_CANDIDATES = (
    REPO_ROOT / "external_kb",
    REPO_ROOT.parent / "ProofMesh-KB-725-1227",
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

    def _diverged_board(self, *, conflict=True):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        work, remote = _init_repo_with_remote(base)
        rel = "blackboard/bounties.json"
        board = work / rel
        board.parent.mkdir()
        board.write_bytes(b'{"bounties":[]}\n')
        self.assertEqual(_git(work, "add", rel).returncode, 0)
        self.assertEqual(_git(work, "commit", "-m", "base").returncode, 0)
        self.assertEqual(_git(work, "push").returncode, 0)
        peer = base / "peer"
        self.assertEqual(_git(base, "clone", str(remote), str(peer)).returncode, 0)
        target = peer / (rel if conflict else "BLACKBOARD.md")
        target.write_bytes(b'{"bounties":[{"id":"peer"}]}\n')
        self.assertEqual(_git(peer, "-c", "user.name=Peer", "-c", "user.email=peer@example.invalid",
                              "commit", "-am", "peer").returncode, 0)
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

    def test_new_write_during_push_is_not_autostashed(self):
        worker, board, remote = self._diverged_board(conflict=False)
        upstream = _git(remote, "rev-parse", "main").stdout
        run = worker._run_git
        newer = b'{"bounties":[{"id":"newer"}]}\n'

        def write_after_push(*args, **kwargs):
            result = run(*args, **kwargs)
            if args[0] == "push":
                board.write_bytes(newer)
            return result

        with patch.object(worker, "_run_git", side_effect=write_after_push):
            result = worker.sync_once()
        self.assertTrue(result["pending_dirty"])
        self.assertIn("pull_failed", result["last_error"])
        self.assertEqual(board.read_bytes(), newer)
        self.assertEqual(_git(remote, "rev-parse", "main").stdout, upstream)
        self.assertIsNone(worker.sync_once()["last_error"])
        self.assertEqual(_git(remote, "show", "main:blackboard/bounties.json").stdout.encode(), newer)

    def test_failed_abort_blocks_the_next_sync(self):
        worker, board, _ = self._diverged_board()
        run = worker._run_git

        def fail_abort(*args, **kwargs):
            if args == ("rebase", "--abort"):
                return subprocess.CompletedProcess(args, 1, "", "abort failed")
            return run(*args, **kwargs)

        with patch.object(worker, "_run_git", side_effect=fail_abort):
            result = worker.sync_once()
        self.assertIn("git_rebase_abort_failed", result["last_error"])
        self.assertTrue(result["pending_dirty"])
        unmerged = _git(worker.repo_dir, "ls-files", "--unmerged").stdout
        self.assertTrue(unmerged)
        self.assertEqual(worker.sync_once()["last_error"], "git_rebase_in_progress")
        self.assertEqual(_git(worker.repo_dir, "ls-files", "--unmerged").stdout, unmerged)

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
            self.skipTest("ProofMesh-KB-725-1227 checkout not available locally")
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
            self.skipTest("ProofMesh-KB-725-1227 checkout not available locally")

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
