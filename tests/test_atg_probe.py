"""Pinned ATG consumer CLI integrity and safe missing-input tests."""

from __future__ import annotations

import hashlib
import unittest
from pathlib import Path

from research.atg_probe.cli import PROBE_SHA256, SOURCE_REL, validate_source_bytes


class TestATGProbeIntegrity(unittest.TestCase):
    def test_fixed_positive_negative_and_dependency_probe_hashes(self) -> None:
        probe_root = Path(__file__).parents[1] / "research" / "atg_probe" / "probes"
        files = {
            "positive": probe_root / "AlphaLeakageConsumer.lean",
            "negative": probe_root / "AlphaLeakageTargetRewriteNegative.lean",
            "dependencies": Path(__file__).parents[1] / "kb" / "scripts" / "extract_transitive_deps.lean",
        }
        for label, path in files.items():
            with self.subTest(label=label):
                raw = path.read_bytes()
                self.assertNotIn(b"\r\n", raw)
                digest = hashlib.sha256(raw).hexdigest()
                self.assertEqual(digest, PROBE_SHA256[label])

    def test_actual_pinned_source_and_declaration_hashes(self) -> None:
        pin_root = Path(__file__).resolve().parents[1].parent / "atg-pin"
        source = pin_root / SOURCE_REL
        if not source.is_file():
            self.skipTest("fixed A2 source checkout is not present")
        result = validate_source_bytes(source.read_bytes())
        self.assertEqual(
            result["file_sha256"],
            "9cfbec42066b23bd5d9bfeeec87a32b51ad36b083d10b8c1b499326358100923",
        )
        self.assertIn("alpha_rank_split_sha256", result)
        self.assertIn("leakage_factor_bound_sha256", result)

    def test_tampered_fixed_source_is_rejected(self) -> None:
        pin_root = Path(__file__).resolve().parents[1].parent / "atg-pin"
        source = pin_root / SOURCE_REL
        if not source.is_file():
            self.skipTest("fixed A2 source checkout is not present")
        tampered = source.read_bytes() + b"\n-- changed\n"
        with self.assertRaisesRegex(ValueError, "source SHA-256 mismatch"):
            validate_source_bytes(tampered)


if __name__ == "__main__":
    unittest.main()
