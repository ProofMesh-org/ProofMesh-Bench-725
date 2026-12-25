"""Unit tests for scripts/check_loc_ratchet.py and loc-ratchet.toml (C-060 / DEC-36)."""

from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "scripts"))
import check_loc_ratchet  # noqa: E402


class LocRatchetTests(unittest.TestCase):
    def test_repo_loc_ratchet_passes_cli_and_module(self) -> None:
        errors, hints, count = check_loc_ratchet.check_loc_ratchet(
            REPO_ROOT, REPO_ROOT / "loc-ratchet.toml"
        )
        self.assertEqual(errors, [], "\n".join(errors))
        self.assertEqual(hints, [], "\n".join(hints))
        self.assertGreaterEqual(count, 50)

        proc = subprocess.run(
            [sys.executable, str(REPO_ROOT / "scripts" / "check_loc_ratchet.py")],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("OK loc ratchet passed", proc.stdout)

    def test_blocks_growth_above_ratchet_and_new_files_over_default_caps(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src_dir = root / "rust" / "crates" / "demo" / "src"
            tests_dir = root / "rust" / "crates" / "demo" / "tests"
            src_dir.mkdir(parents=True)
            tests_dir.mkdir(parents=True)

            # Target dir must be ignored.
            target_dir = root / "rust" / "target" / "debug"
            target_dir.mkdir(parents=True)
            (target_dir / "generated.rs").write_text("// x\n" * 5000, encoding="utf-8")

            god = src_dir / "god.rs"
            god.write_text("// line\n" * 1500, encoding="utf-8")
            ok_src = src_dir / "ok.rs"
            ok_src.write_text("// line\n" * 1000, encoding="utf-8")
            ok_test = tests_dir / "ok_test.rs"
            ok_test.write_text("// line\n" * 1200, encoding="utf-8")

            cfg = root / "loc-ratchet.toml"
            cfg.write_text(
                'default_max_lines = 1000\n'
                'default_test_max_lines = 1200\n'
                '\n'
                '[ratchet]\n'
                '"rust/crates/demo/src/god.rs" = 1500\n',
                encoding="utf-8",
            )
            errors, hints, count = check_loc_ratchet.check_loc_ratchet(root, cfg)
            self.assertEqual(errors, [])
            self.assertEqual(hints, [])
            self.assertEqual(count, 3)

            # +1 line on frozen god file fails.
            god.write_text("// line\n" * 1501, encoding="utf-8")
            errors, _, _ = check_loc_ratchet.check_loc_ratchet(root, cfg)
            self.assertTrue(any("exceeds frozen ratchet cap 1500" in e for e in errors), errors)
            god.write_text("// line\n" * 1500, encoding="utf-8")

            # New src file at 1001L fails.
            big_src = src_dir / "new_big.rs"
            big_src.write_text("// line\n" * 1001, encoding="utf-8")
            errors, _, _ = check_loc_ratchet.check_loc_ratchet(root, cfg)
            self.assertTrue(any("exceeds default src cap 1000" in e for e in errors), errors)
            big_src.unlink()

            # New test file at 1201L fails.
            big_test = tests_dir / "new_big_test.rs"
            big_test.write_text("// line\n" * 1201, encoding="utf-8")
            errors, _, _ = check_loc_ratchet.check_loc_ratchet(root, cfg)
            self.assertTrue(any("exceeds default test cap 1200" in e for e in errors), errors)
            big_test.unlink()

            # Shrinking ratcheted file by >50 lines emits a HINT and still exits 0.
            god.write_text("// line\n" * 1400, encoding="utf-8")
            errors, hints, _ = check_loc_ratchet.check_loc_ratchet(root, cfg)
            self.assertEqual(errors, [])
            self.assertTrue(any("HINT:" in h and "god.rs" in h for h in hints), hints)

    def test_rejects_stale_redundant_symlink_and_invalid_toml(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src_dir = root / "rust" / "crates" / "demo" / "src"
            src_dir.mkdir(parents=True)
            small = src_dir / "small.rs"
            small.write_text("// line\n" * 100, encoding="utf-8")
            cfg = root / "loc-ratchet.toml"
            cfg.write_text(
                'default_max_lines = 1000\n'
                'default_test_max_lines = 1200\n'
                '\n'
                '[ratchet]\n'
                '"rust/crates/demo/src/deleted.rs" = 1200\n'
                '"rust/crates/demo/src/small.rs" = 900\n',
                encoding="utf-8",
            )
            errors, _, _ = check_loc_ratchet.check_loc_ratchet(root, cfg)
            self.assertTrue(any("stale ratchet entry" in e for e in errors), errors)
            self.assertTrue(any("redundant ratchet entry" in e for e in errors), errors)

            # Symlinked .rs file under rust/ fails.
            outside = root / "outside.rs"
            outside.write_text("// x\n", encoding="utf-8")
            (src_dir / "sym.rs").symlink_to(outside)
            cfg.write_text("default_max_lines = 1000\ndefault_test_max_lines = 1200\n", encoding="utf-8")
            errors, _, _ = check_loc_ratchet.check_loc_ratchet(root, cfg)
            self.assertTrue(any("symlink Rust file forbidden" in e for e in errors), errors)

        # Direct test of Python 3.10 fallback TOML parser.
        parsed = check_loc_ratchet._parse_simple_toml(
            '# comment\n'
            'default_max_lines = 1_000 # inline comment\n'
            'default_test_max_lines = 1200\n'
            '[ratchet]\n'
            '"rust/a.rs" = 1500\n'
        )
        self.assertEqual(parsed["default_max_lines"], 1000)
        self.assertEqual(parsed["ratchet"]["rust/a.rs"], 1500)

        for bad_toml in (
            "[unknown]\na = 1\n",
            "default_max_lines = true\n",
            "default_max_lines = 100\ndefault_max_lines = 200\n",
            "bad line without equals\n",
        ):
            with self.assertRaises(ValueError, msg=bad_toml):
                check_loc_ratchet._parse_simple_toml(bad_toml)


if __name__ == "__main__":
    unittest.main()
