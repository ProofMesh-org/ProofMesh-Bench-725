"""Unit tests for kb/scripts/validate_kb.py."""

from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "kb" / "scripts"))
import validate_kb  # noqa: E402


def _write_hashed(dir_path: Path, date_str: str, slug: str, obj: dict) -> Path:
    raw = (json.dumps(obj, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    h8 = hashlib.sha256(raw).hexdigest()[:8]
    dir_path.mkdir(parents=True, exist_ok=True)
    p = dir_path / f"{date_str}-{h8}-{slug}.json"
    p.write_bytes(raw)
    return p


def _base_entry(**overrides: object) -> dict:
    entry = {
        "schema_version": 1,
        "canonical_id": "attempt:2026-12-20/test-entry",
        "kind": "attempt",
        "status": "machine_checked",
        "supersedes": None,
        "dependency_tier": "unconditional",
        "depends_on": [],
        "dataset_split": "explore",
        "evidence_level": "numerical",
        "created_at": "2026-12-20T12:00:00Z",
        "author": "alice",
        "author_self_check": {"passed": True, "command": "test", "notes": "ok"},
        "independent_review": None,
        "summary": "unit test entry",
        "evidence_refs": ["ref:1"],
    }
    entry.update(overrides)
    return entry


class KbValidatorTests(unittest.TestCase):
    def test_repo_kb_is_valid(self) -> None:
        errs = validate_kb.validate_kb(REPO_ROOT / "kb")
        self.assertEqual(errs, [], "\n".join(errs))

    def _make_minimal_kb(self, td: str) -> Path:
        kb = Path(td) / "kb"
        (kb / "snapshots").mkdir(parents=True)
        (kb / "entries" / "auto_data.d").mkdir(parents=True)
        (kb / "entries" / "reviewed.d").mkdir(parents=True)
        snap = {
            "schema_version": 1,
            "source_id": "demo",
            "repo": "org/repo",
            "commit": "a" * 40,
            "license": "Apache-2.0",
            "slot_id": "v4.36.0_mathlib-fc4f59e5",
            "mathlib_rev": "fc4f59e5" + "b" * 32,
            "files": [{"path": "lean/Foo.lean", "blob_sha": "c" * 40}],
        }
        (kb / "snapshots" / "demo.json").write_bytes((json.dumps(snap) + "\n").encode("utf-8"))
        return kb

    def test_forbids_barrier_in_auto_data(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            kb = self._make_minimal_kb(td)
            _write_hashed(
                kb / "entries" / "auto_data.d",
                "2026-12-20",
                "bad-barrier",
                _base_entry(canonical_id="barrier:2026-12-20/bad", kind="barrier"),
            )
            errs = validate_kb.validate_kb(kb)
            self.assertTrue(any("forbidden in auto_data.d" in e for e in errs), errs)

    def test_forbids_expert_reviewed_in_auto_data(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            kb = self._make_minimal_kb(td)
            _write_hashed(
                kb / "entries" / "auto_data.d",
                "2026-12-20",
                "bad-status",
                _base_entry(
                    status="expert_reviewed",
                    independent_review={
                        "reviewer": "bob",
                        "verdict": "approved",
                        "reviewed_at": "2026-12-20T12:05:00Z",
                        "notes": "ok",
                    },
                ),
            )
            errs = validate_kb.validate_kb(kb)
            self.assertTrue(any("status 'expert_reviewed' forbidden" in e for e in errs), errs)

    def test_forbids_dependency_tier_downgrade(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            kb = self._make_minimal_kb(td)
            _write_hashed(
                kb / "entries" / "reviewed.d",
                "2026-12-20",
                "strong-gap",
                _base_entry(
                    canonical_id="gap:2026-12-20/strong",
                    kind="gap",
                    status="draft",
                    dependency_tier="conditional_strong_theorem",
                ),
            )
            _write_hashed(
                kb / "entries" / "auto_data.d",
                "2026-12-20",
                "downgraded-attempt",
                _base_entry(
                    canonical_id="attempt:2026-12-20/down",
                    dependency_tier="unconditional",
                    depends_on=["gap:2026-12-20/strong"],
                ),
            )
            errs = validate_kb.validate_kb(kb)
            self.assertTrue(any("dependency_tier downgrade forbidden" in e for e in errs), errs)

    def test_rejects_hash8_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            kb = self._make_minimal_kb(td)
            p = kb / "entries" / "auto_data.d" / "2026-12-20-00000000-bad-hash.json"
            p.write_bytes((json.dumps(_base_entry()) + "\n").encode("utf-8"))
            errs = validate_kb.validate_kb(kb)
            self.assertTrue(any("hash8 mismatch" in e for e in errs), errs)

    def test_rejects_dangling_ref_and_excluded_reviewer(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            kb = self._make_minimal_kb(td)
            _write_hashed(
                kb / "entries" / "reviewed.d",
                "2026-12-20",
                "dangling-ref",
                _base_entry(
                    canonical_id="counterexample:2026-12-20/dangling",
                    kind="counterexample",
                    status="expert_reviewed",
                    refutes="seed:does-not-exist",
                    independent_review={
                        "reviewer": "bob",
                        "verdict": "approved",
                        "reviewed_at": "2026-12-20T12:05:00Z",
                        "notes": "bad recusal",
                        "excluded_parties": ["bob"],
                    },
                ),
            )
            errs = validate_kb.validate_kb(kb)
            self.assertTrue(any("dangling refutes" in e for e in errs), errs)
            self.assertTrue(any("excluded_parties" in e for e in errs), errs)

    def test_rejects_malformed_depends_on_dotfiles_oversize_and_git_flag_injection(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            kb = self._make_minimal_kb(td)
            # Non-string depends_on must produce clean validation error instead of AttributeError.
            _write_hashed(
                kb / "entries" / "auto_data.d",
                "2026-12-20",
                "bad-deps",
                _base_entry(canonical_id="attempt:2026-12-20/bad-deps", depends_on=[123, None]),
            )
            # Hidden dotfile in entries/ must be rejected, not silently skipped.
            (kb / "entries" / "auto_data.d" / ".sneaky.json").write_bytes(b"{}\n")
            # Oversized entry (>256 KiB) must be rejected before loading full bytes.
            big_raw = b"{" + b" " * (validate_kb.MAX_FILE_BYTES + 32) + b"}\n"
            big_h8 = hashlib.sha256(big_raw).hexdigest()[:8]
            (kb / "entries" / "auto_data.d" / f"2026-12-20-{big_h8}-oversized.json").write_bytes(big_raw)

            errs = validate_kb.validate_kb(kb)
            self.assertTrue(any("depends_on must be a list" in e for e in errs), errs)
            self.assertTrue(any("hidden dotfiles are forbidden" in e for e in errs), errs)
            self.assertTrue(any("exceeds limit" in e for e in errs), errs)

        # git_base flag injection must be rejected before invoking git.
        for bad_ref in ("--output=/tmp/pwn", "-p", "main..HEAD", ""):
            g_errs = validate_kb.check_append_only(REPO_ROOT, bad_ref)
            self.assertTrue(any("invalid git_base" in e for e in g_errs), (bad_ref, g_errs))

    def test_rejects_trailing_newlines_bool_schema_slot_mismatch_and_self_hosted_drift(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            kb = self._make_minimal_kb(td)
            # 1. Trailing newline in SHA1/slot_id/created_at/canonical_id rejected via \Z anchor.
            bad_snap = {
                "schema_version": True,  # bool must be rejected
                "source_id": "bad-nl",
                "repo": "org/bad",
                "commit": ("a" * 40) + "\n",
                "license": "MIT",
                "slot_id": "v4.36.0_mathlib-fc4f59e5\n",
                "mathlib_rev": ("11111111" + "b" * 32) + "\n",
                "files": [{"path": "lean/A.lean", "blob_sha": ("c" * 40) + "\n"}],
            }
            (kb / "snapshots" / "bad-nl.json").write_bytes((json.dumps(bad_snap) + "\n").encode("utf-8"))
            # 2. Mismatched slot_id vs mathlib_rev prefix and duplicate source_id rejected.
            mismatch_snap = {
                "schema_version": 1,
                "source_id": "demo",  # duplicate of _make_minimal_kb's demo
                "repo": "org/other",
                "commit": "d" * 40,
                "license": "MIT",
                "slot_id": "v4.36.0_mathlib-deadbeef",
                "mathlib_rev": "12345678" + "e" * 32,
                "files": [{"path": "lean/B.lean", "blob_sha": "f" * 40}],
            }
            (kb / "snapshots" / "mismatch.json").write_bytes((json.dumps(mismatch_snap) + "\n").encode("utf-8"))
            # 3. Trailing newline in entry canonical_id & created_at rejected via \Z anchor.
            _write_hashed(
                kb / "entries" / "auto_data.d",
                "2026-12-20",
                "trailing-nl",
                _base_entry(
                    canonical_id="attempt:2026-12-20/trailing-nl\n",
                    created_at="2026-12-20T12:00:00Z\n",
                ),
            )
            errs = validate_kb.validate_kb(kb)
            self.assertTrue(any("schema_version must be integer 1" in e for e in errs), errs)
            self.assertTrue(any("commit must be a 40-char" in e for e in errs), errs)
            self.assertTrue(any("mathlib_rev must be a 40-char" in e for e in errs), errs)
            self.assertTrue(any("slot_id must match" in e for e in errs), errs)
            self.assertTrue(any("blob_sha invalid" in e for e in errs), errs)
            self.assertTrue(any("duplicate snapshot source_id" in e for e in errs), errs)
            self.assertTrue(any("does not match mathlib_rev prefix" in e for e in errs), errs)
            self.assertTrue(any("invalid canonical_id" in e for e in errs), errs)
            self.assertTrue(any("created_at must be ISO UTC" in e for e in errs), errs)

        # 4. Self-hosted snapshot enforces MIT license and git blob_sha verification.
        with tempfile.TemporaryDirectory() as td:
            kb = self._make_minimal_kb(td)
            self_snap = {
                "schema_version": 1,
                "source_id": "proofmesh-bench-725",
                "repo": "ProofMesh-org/ProofMesh-Bench-725",
                "commit": "a8421c37124c1b89696cdeb1de987e7af36408f1",
                "license": "Apache-2.0",  # wrong: repo LICENSE is MIT
                "slot_id": "v4.36.0_mathlib-fc4f59e5",
                "mathlib_rev": "fc4f59e577feb1a4956671bc04ac18aaaf8cd842",
                "files": [
                    {
                        "path": "kb/entries/lean_kits.d/v4.36.0_mathlib-fc4f59e5/HeathBrownAlgebraicKit.lean",
                        "blob_sha": "0" * 40,  # tampered blob_sha
                    }
                ],
            }
            (kb / "snapshots" / "self.json").write_bytes((json.dumps(self_snap) + "\n").encode("utf-8"))
            errs = validate_kb.validate_kb(kb, repo_root=REPO_ROOT)
            self.assertTrue(any("self-hosted snapshot license must be 'MIT'" in e for e in errs), errs)
            self.assertTrue(any("blob_sha mismatch" in e for e in errs), errs)

    def test_bans_auto_data_formal_verified_unexpected_dirs_and_conditional_external_deps(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            kb = self._make_minimal_kb(td)
            # Unexpected subdirectory under kb/entries/ must be rejected.
            (kb / "entries" / "sneaky.d").mkdir()
            # auto_data.d claiming formal_verified must be rejected.
            _write_hashed(
                kb / "entries" / "auto_data.d",
                "2026-12-20",
                "auto-formal",
                _base_entry(
                    canonical_id="attempt:2026-12-20/auto-formal",
                    evidence_level="formal_verified",
                ),
            )
            # reviewed.d formal_verified without lean_kits.d meta ref & approval must be rejected.
            _write_hashed(
                kb / "entries" / "reviewed.d",
                "2026-12-20",
                "bad-formal",
                _base_entry(
                    canonical_id="gap:2026-12-20/bad-formal",
                    kind="gap",
                    status="draft",
                    evidence_level="formal_verified",
                    evidence_refs=["docs/README.md"],
                ),
            )
            # Unconditional entry depending on ext:GRH or non-unconditional upstream snapshot must be rejected.
            _write_hashed(
                kb / "entries" / "auto_data.d",
                "2026-12-20",
                "ext-grh",
                _base_entry(
                    canonical_id="attempt:2026-12-20/ext-grh",
                    dependency_tier="unconditional",
                    depends_on=[
                        "ext:GRH",
                        "upstream:demo@aaaaaaaa/lean/Foo.lean",
                        "upstream:nonexistent@bbbbbbbb/lean/X.lean",
                    ],
                ),
            )
            errs = validate_kb.validate_kb(kb)
            self.assertTrue(any("unexpected entry under kb/entries/" in e for e in errs), errs)
            self.assertTrue(any("evidence_level 'formal_verified' forbidden in auto_data.d" in e for e in errs), errs)
            self.assertTrue(any("evidence_level='formal_verified' requires approved independent_review" in e for e in errs), errs)
            self.assertTrue(any("requires an evidence_refs link to a valid kb/entries/lean_kits.d" in e for e in errs), errs)
            self.assertTrue(any("cannot depend on conditional external reference 'ext:GRH'" in e for e in errs), errs)
            self.assertTrue(any("without explicit dependency_tier='unconditional'" in e for e in errs), errs)
            self.assertTrue(any("unknown upstream snapshot source_id 'nonexistent'" in e for e in errs), errs)

        # Positive case: reviewed.d formal_verified with approval + real lean_kits.d meta passes,
        # and unconditional upstream snapshot explicitly tagged unconditional passes.
        with tempfile.TemporaryDirectory() as td:
            kb = self._make_minimal_kb(td)
            snap_p = kb / "snapshots" / "demo.json"
            snap = json.loads(snap_p.read_text(encoding="utf-8"))
            snap["dependency_tier"] = "unconditional"
            snap_p.write_bytes((json.dumps(snap) + "\n").encode("utf-8"))
            kit_dir = kb / "entries" / "lean_kits.d" / "v4.36.0_mathlib-fc4f59e5"
            kit_dir.mkdir(parents=True)
            (kit_dir / "ok-meta.json").write_bytes(
                (json.dumps({"schema_version": 1, "kit_name": "ok-kit", "status": "expert_reviewed"}) + "\n").encode("utf-8")
            )
            _write_hashed(
                kb / "entries" / "reviewed.d",
                "2026-12-20",
                "good-formal",
                _base_entry(
                    canonical_id="operator:2026-12-20/good-formal",
                    kind="operator",
                    status="expert_reviewed",
                    evidence_level="formal_verified",
                    dependency_tier="unconditional",
                    depends_on=["upstream:demo@aaaaaaaa/lean/Foo.lean"],
                    independent_review={
                        "reviewer": "bob",
                        "verdict": "approved",
                        "reviewed_at": "2026-12-20T12:10:00Z",
                        "notes": "verified",
                    },
                    evidence_refs=["kb/entries/lean_kits.d/v4.36.0_mathlib-fc4f59e5/ok-meta.json"],
                ),
            )
            errs = validate_kb.validate_kb(kb)
            self.assertEqual(errs, [], "\n".join(errs))

    def test_git_base_append_only_covers_entries_and_snapshots(self) -> None:
        import subprocess

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            kb = self._make_minimal_kb(td)
            entry1 = _write_hashed(
                kb / "entries" / "auto_data.d",
                "2026-12-20",
                "initial",
                _base_entry(canonical_id="attempt:2026-12-20/initial"),
            )

            def _git(*args: str) -> str:
                proc = subprocess.run(
                    ["git", "-C", str(repo), *args],
                    check=True,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                )
                return proc.stdout.strip()

            _git("init")
            _git("config", "user.email", "test@example.com")
            _git("config", "user.name", "Test User")
            _git("add", ".")
            _git("commit", "-m", "initial kb")
            base_sha = _git("rev-parse", "HEAD")

            # 1. Pure append (new shard) passes --git-base.
            _write_hashed(
                kb / "entries" / "auto_data.d",
                "2026-12-20",
                "added",
                _base_entry(canonical_id="attempt:2026-12-20/added"),
            )
            _git("add", ".")
            _git("commit", "-m", "append shard")
            self.assertEqual(validate_kb.check_append_only(repo, base_sha), [])

            # 2. Modifying kb/snapshots/ fails unless --allow-snapshot-update is passed.
            snap_p = kb / "snapshots" / "demo.json"
            snap = json.loads(snap_p.read_text(encoding="utf-8"))
            snap["commit"] = "1" * 40
            snap_p.write_bytes((json.dumps(snap) + "\n").encode("utf-8"))
            _git("add", ".")
            _git("commit", "-m", "modify snapshot")
            snap_errs = validate_kb.check_append_only(repo, base_sha)
            self.assertTrue(any("kb/snapshots/demo.json" in e for e in snap_errs), snap_errs)
            self.assertEqual(
                validate_kb.check_append_only(repo, base_sha, allow_snapshot_update=True),
                [],
            )

            # 3. Modifying kb/entries/ fails even when allow_snapshot_update=True.
            entry1.unlink()
            _git("add", "-A")
            _git("commit", "-m", "delete entry")
            ent_errs = validate_kb.check_append_only(repo, base_sha, allow_snapshot_update=True)
            self.assertTrue(any("append-only violation" in e for e in ent_errs), ent_errs)


if __name__ == "__main__":
    unittest.main()
