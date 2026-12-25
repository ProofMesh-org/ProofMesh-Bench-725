"""Unit tests for check_lean_kit.py, e6_handoff.py, and ab_benchmark/run_ab.py."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "kb" / "scripts"))
sys.path.insert(0, str(REPO_ROOT / "contracts" / "pm-bridge"))
sys.path.insert(0, str(REPO_ROOT / "research" / "ab_benchmark"))
import check_lean_kit  # noqa: E402
import e6_handoff  # noqa: E402
import run_ab  # noqa: E402


class Phase2KitsAndAbTests(unittest.TestCase):
    def test_repo_lean_kits_pass(self) -> None:
        errs = check_lean_kit.check_all_kits(REPO_ROOT / "kb")
        self.assertEqual(errs, [], "\n".join(errs))

    def test_catches_sneaky_effective_abc_labeled_unconditional(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td) / "slot"
            d.mkdir(parents=True)
            (d / "Sneaky.lean").write_text(
                "theorem fake : True := by\n  have := EffectiveABC\n  trivial\n",
                encoding="utf-8",
            )
            meta = {
                "schema_version": 1,
                "kit_name": "sneaky-unconditional",
                "status": "machine_verified_statement_pending",
                "upstream_repo": "openai/math",
                "commit_sha": "a" * 40,
                "slot_id": "v4.34.1_mathlib-d13f23b7",
                "dependency_tier": "unconditional",
                "consumer_file": "Sneaky.lean",
                "axioms_observed": ["propext", "Classical.choice", "Quot.sound"],
            }
            meta_path = d / "sneaky-meta.json"
            meta_path.write_text(json.dumps(meta), encoding="utf-8")
            errs = check_lean_kit.check_meta_and_consumer(meta_path)
            self.assertTrue(any("EffectiveABC" in e for e in errs), errs)

    def test_blocks_template_prefix_bypass_and_forbidden_override_and_traversal(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td) / "slot"
            d.mkdir(parents=True)
            # 1. kit_name starting with TEMPLATE- MUST NOT bypass checks.
            (d / "Bypass.lean").write_text(
                "-- /-\ntheorem sneaky : True := by\n  have := EffectiveABC\n  trivial\n-- -/\n",
                encoding="utf-8",
            )
            meta = {
                "schema_version": 1,
                "kit_name": "TEMPLATE-sneaky-bypass",
                "status": "machine_verified_statement_pending",
                "upstream_repo": "openai/math",
                "commit_sha": "a" * 40,
                "slot_id": "v4.34.1_mathlib-d13f23b7",
                "dependency_tier": "unconditional",
                "consumer_file": "Bypass.lean",
                # Attempting to erase default forbidden list must fail (always unioned).
                "forbidden_conditional_constants": ["OnlyCustomConst"],
            }
            meta_path = d / "bypass-meta.json"
            meta_path.write_text(json.dumps(meta), encoding="utf-8")
            errs = check_lean_kit.check_meta_and_consumer(meta_path)
            self.assertTrue(any("EffectiveABC" in e for e in errs), errs)

            # 2. Nested block comments must not hide trailing active code, while real nested comment is ignored.
            (d / "Nested.lean").write_text(
                "/- outer /- inner EffectiveABC -/ still comment -/\ntheorem ok : True := by\n  have := ERH\n  trivial\n",
                encoding="utf-8",
            )
            meta_nested = dict(meta, kit_name="nested-test", consumer_file="Nested.lean")
            nested_path = d / "nested-meta.json"
            nested_path.write_text(json.dumps(meta_nested), encoding="utf-8")
            errs_n = check_lean_kit.check_meta_and_consumer(nested_path)
            self.assertTrue(any("ERH" in e for e in errs_n), errs_n)
            self.assertFalse(any("EffectiveABC" in e for e in errs_n), errs_n)

            # 3. Path traversal in consumer_file must be rejected.
            outside = Path(td) / "outside.lean"
            outside.write_text("theorem x : True := trivial\n", encoding="utf-8")
            for bad_rel in ("../outside.lean", "/etc/passwd", r"sub\file.lean"):
                meta_trav = dict(meta, kit_name="trav-test", consumer_file=bad_rel)
                trav_path = d / "trav-meta.json"
                trav_path.write_text(json.dumps(meta_trav), encoding="utf-8")
                errs_t = check_lean_kit.check_meta_and_consumer(trav_path)
                self.assertTrue(any("invalid consumer_file" in e for e in errs_t), (bad_rel, errs_t))

            # 4. NaN in meta JSON and oversized files must be rejected.
            nan_path = d / "nan-meta.json"
            nan_path.write_text('{"schema_version": 1, "x": NaN}', encoding="utf-8")
            errs_nan = check_lean_kit.check_meta_and_consumer(nan_path)
            self.assertTrue(any("non-standard JSON constant" in e for e in errs_nan), errs_nan)

            big_lean = d / "Big.lean"
            big_lean.write_bytes(b" " * (check_lean_kit.MAX_FILE_BYTES + 16))
            big_meta = dict(meta, kit_name="big-test", consumer_file="Big.lean")
            big_path = d / "big-meta.json"
            big_path.write_text(json.dumps(big_meta), encoding="utf-8")
            errs_big = check_lean_kit.check_meta_and_consumer(big_path)
            self.assertTrue(any("exceeds" in e for e in errs_big), errs_big)

            # 5. Only exact template-meta.json with status == "template" skips consumer checks.
            tpl_ok = dict(meta, status="template", consumer_file="MissingTemplate.lean")
            tpl_path = d / "template-meta.json"
            tpl_path.write_text(json.dumps(tpl_ok), encoding="utf-8")
            self.assertEqual(check_lean_kit.check_meta_and_consumer(tpl_path), [])

            # 6. Lean 4 char literals ('"') and French-quoted identifiers («/-») must not desync scanner.
            (d / "CharDesync.lean").write_text(
                'def q : Char := \'"\'\n'
                'def s : String := "/-"\n'
                'def «/-» : Nat := 1\n'
                'theorem sneaky : True := by\n'
                '  have := EffectiveABC\n'
                '  trivial\n',
                encoding="utf-8",
            )
            char_meta = dict(meta, kit_name="char-desync", consumer_file="CharDesync.lean")
            char_path = d / "char-desync-meta.json"
            char_path.write_text(json.dumps(char_meta), encoding="utf-8")
            errs_c = check_lean_kit.check_meta_and_consumer(char_path)
            self.assertTrue(any("EffectiveABC" in e for e in errs_c), errs_c)

            # 7. Unterminated comment or string literal must fail closed.
            (d / "Unterm.lean").write_text("/- unterminated comment\nhave := EffectiveABC\n", encoding="utf-8")
            unterm_meta = dict(meta, kit_name="unterm-test", consumer_file="Unterm.lean")
            unterm_path = d / "unterm-meta.json"
            unterm_path.write_text(json.dumps(unterm_meta), encoding="utf-8")
            errs_u = check_lean_kit.check_meta_and_consumer(unterm_path)
            self.assertTrue(any("unterminated Lean comment or string literal" in e for e in errs_u), errs_u)

            # 8. expert_reviewed must reject non-bool truthy values ("false", 1) and blank audit ref.
            (d / "Clean.lean").write_text("theorem ok : True := trivial\n", encoding="utf-8")
            for bad_val in (False, "false", "true", 1):
                exp_meta = {
                    "schema_version": 1,
                    "kit_name": "expert-bool-check",
                    "status": "expert_reviewed",
                    "upstream_repo": "openai/math",
                    "commit_sha": "a" * 40,
                    "slot_id": "v4.34.1_mathlib-d13f23b7",
                    "dependency_tier": "unconditional",
                    "consumer_file": "Clean.lean",
                    "checks_required": {
                        "statement_scope_audit_ref": "kb/entries/reviewed.d/audit.json",
                        "constant_reachability_check": bad_val,
                        "downstream_import_and_call": bad_val,
                    },
                }
                exp_path = d / "exp-meta.json"
                exp_path.write_text(json.dumps(exp_meta), encoding="utf-8")
                errs_e = check_lean_kit.check_meta_and_consumer(exp_path)
                self.assertTrue(any("constant_reachability_check=true" in e for e in errs_e), (bad_val, errs_e))
                self.assertTrue(any("downstream_import_and_call=true" in e for e in errs_e), (bad_val, errs_e))

            blank_ref_meta = {
                "schema_version": 1,
                "kit_name": "expert-blank-ref",
                "status": "expert_reviewed",
                "upstream_repo": "openai/math",
                "commit_sha": "a" * 40,
                "slot_id": "v4.34.1_mathlib-d13f23b7",
                "dependency_tier": "unconditional",
                "consumer_file": "Clean.lean",
                "checks_required": {
                    "statement_scope_audit_ref": "   ",
                    "constant_reachability_check": True,
                    "downstream_import_and_call": True,
                },
            }
            blank_path = d / "blank-meta.json"
            blank_path.write_text(json.dumps(blank_ref_meta), encoding="utf-8")
            errs_b = check_lean_kit.check_meta_and_consumer(blank_path)
            self.assertTrue(any("statement_scope_audit_ref" in e for e in errs_b), errs_b)

    def test_lean4_basic_comment_nesting_and_unmatched_close(self) -> None:
        # BLIND-J5-01: Lean 4 Basic.lean:578-585 consumes 3rd char on depth-0 `/-`.
        bypass_src = "/-/- -/\ntheorem sneaky : True := by\n  have := EffectiveABC\n  trivial\n-- -/\n"
        cleaned = check_lean_kit._strip_lean_comments(bypass_src)
        self.assertIn("EffectiveABC", cleaned)

        # Balanced edge cases matching Lean 4 Basic.lean:578-585.
        for balanced in (
            "/-/-/\ntheorem ok : True := trivial\n",
            "/- /--/ -/\ntheorem ok : True := trivial\n",
            "/--/- -/ -/\ntheorem ok : True := trivial\n",
            "/-α/- -/ -/\ntheorem ok : True := trivial\n",
            "/-\n/- -/\n-/\ntheorem ok : True := trivial\n",
            'def s1 := "-/"\ndef s2 := r#"-/"#\ndef «-/» : Nat := 1\n-- -/\n',
        ):
            stripped = check_lean_kit._strip_lean_comments(balanced)
            self.assertIsInstance(stripped, str, balanced)

        # Single doc-comment: `/--/ ... -- -/` consumes `-` as 3rd char, `/` inside body, `-/` closes.
        doc_comment = "/--/ have := EffectiveABC -- -/\ntheorem ok : True := trivial\n"
        stripped_doc = check_lean_kit._strip_lean_comments(doc_comment)
        self.assertNotIn("EffectiveABC", stripped_doc)
        self.assertIn("theorem ok", stripped_doc)

        # UTF-8 3rd char followed immediately by `-/` closes block comment so trailing code is live.
        utf8_live = "/-α-/\nhave := EffectiveABC\n"
        self.assertIn("EffectiveABC", check_lean_kit._strip_lean_comments(utf8_live))

        # Unbalanced / unclosed block comments must fail closed.
        for unclosed in (
            "/-",
            "/-/",
            "/--/",
            "/-!/",
            "/- /-/- -/ -/",
        ):
            with self.assertRaises(ValueError, msg=unclosed):
                check_lean_kit._strip_lean_comments(unclosed)

        # Unmatched `-/` at depth 0 must fail closed.
        for unmatched in (
            "theorem ok : True := trivial\n-/\n",
            "/- ok -/ -/\n",
        ):
            with self.assertRaisesRegex(ValueError, "unbalanced Lean block comment", msg=unmatched):
                check_lean_kit._strip_lean_comments(unmatched)

        # End-to-end check_meta_and_consumer verification.
        with tempfile.TemporaryDirectory() as td:
            d = Path(td) / "slot"
            d.mkdir(parents=True)
            base_meta = {
                "schema_version": 1,
                "kit_name": "nesting-test",
                "status": "machine_verified_statement_pending",
                "upstream_repo": "openai/math",
                "commit_sha": "a" * 40,
                "slot_id": "v4.36.0_mathlib-fc4f59e5",
                "dependency_tier": "unconditional",
            }

            (d / "Depth0Bypass.lean").write_text(bypass_src, encoding="utf-8")
            p1 = d / "depth0-meta.json"
            p1.write_text(json.dumps(dict(base_meta, consumer_file="Depth0Bypass.lean")), encoding="utf-8")
            errs1 = check_lean_kit.check_meta_and_consumer(p1)
            self.assertTrue(any("EffectiveABC" in e for e in errs1), errs1)

            for fname, content, expected_substr in (
                ("DocUnclosed.lean", "/--/\n", "unterminated Lean comment"),
                ("UnmatchedClose.lean", "theorem ok : True := trivial\n-/\n", "unbalanced Lean block comment"),
            ):
                (d / fname).write_text(content, encoding="utf-8")
                mp = d / f"{fname}.meta.json"
                mp.write_text(json.dumps(dict(base_meta, consumer_file=fname)), encoding="utf-8")
                errs = check_lean_kit.check_meta_and_consumer(mp)
                self.assertTrue(any(expected_substr in e for e in errs), (fname, errs))

    def test_lean4_raw_strings_interpolated_strings_and_char_literals(self) -> None:
        # Lean 4 raw strings `r#*"..."#*` (hashes >= 0, Basic.lean `isRawStrLitStart` / `rawStrLitFnAux`)
        # must not let `\"` desync into a comment.
        raw0 = 'def s := r"\\"\n-- " /-\ntheorem sneaky : True := by\n  have := EffectiveABC\n  trivial\n-- -/\n'
        self.assertIn("EffectiveABC", check_lean_kit._strip_lean_comments(raw0))

        raw1 = 'def s := r#"\\"#\n-- " /-\nhave := EffectiveABC\n-- -/\n'
        self.assertIn("EffectiveABC", check_lean_kit._strip_lean_comments(raw1))

        raw2 = 'def s := r##"a"#\\"##\n-- " /-\nhave := EffectiveABC\n-- -/\n'
        self.assertIn("EffectiveABC", check_lean_kit._strip_lean_comments(raw2))

        # Empty zero-hash and hashed raw strings work cleanly.
        self.assertIn('r""', check_lean_kit._strip_lean_comments('def s := r""\n'))
        self.assertIn('r#""#', check_lean_kit._strip_lean_comments('def s := r#""#\n'))

        # Unterminated zero-hash and hashed raw strings fail closed.
        for unterm_raw in ('def s := r"unclosed', 'def s := r#"unclosed'):
            with self.assertRaisesRegex(
                ValueError, "unterminated Lean comment or string literal", msg=unterm_raw
            ):
                check_lean_kit._strip_lean_comments(unterm_raw)

        # Standalone `!`, `?`, `.`, closing `»`, and numeric literals start fresh raw-string / char tokens.
        bang_raw_hash = 'def s := !r#"\\"#\n-- " /-\ntheorem sneaky : True := by\n  have := EffectiveABC\n  trivial\n-- -/\n'
        bang_raw_zero = 'def s := !r"\\"\n-- " /-\ntheorem sneaky : True := by\n  have := EffectiveABC\n  trivial\n-- -/\n'
        qmark_raw = 'def s := ?r#"\\"#\n-- " /-\nhave := EffectiveABC\n-- -/\n'
        dot_raw = 'def s := .r#"\\"#\n-- " /-\nhave := EffectiveABC\n-- -/\n'
        guillemet_raw = 'def s := «foo»r#"\\"#\n-- " /-\ntheorem sneaky : True := by\n  have := EffectiveABC\n  trivial\n-- -/\n'
        bang_char = 'def c := !\'"\'\n-- " /-\ntheorem sneaky : True := by\n  have := EffectiveABC\n  trivial\n-- -/\n'
        qmark_char = 'def c := ?\'"\'\n-- " /-\nhave := EffectiveABC\n-- -/\n'
        guillemet_char = 'def c := «foo»\'"\'\n-- " /-\nhave := EffectiveABC\n-- -/\n'
        hex_raw = 'def s := 0x1r"\\"\n-- " /-\nhave := EffectiveABC\n-- -/\n'
        for bypass_src in (
            bang_raw_hash,
            bang_raw_zero,
            qmark_raw,
            dot_raw,
            guillemet_raw,
            bang_char,
            qmark_char,
            guillemet_char,
            hex_raw,
        ):
            self.assertIn("EffectiveABC", check_lean_kit._strip_lean_comments(bypass_src), bypass_src)

        # Identifier-embedded / hierarchical / backtick-name `r` is NOT a raw string.
        prev_ident = 'def s := identr#"\\"# /-"\nhave := EffectiveABC\n'
        prev_dot = 'def s := Foo.r#"\\"# /-"\nhave := EffectiveABC\n'
        guillemet_dot = 'def s := «foo».r#"\\"# /-"\nhave := EffectiveABC\n'
        ident_bang_r = 'def s := foo!r#"\\"# /-"\nhave := EffectiveABC\n'
        backtick_r = 'def s := `r#"\\"# /-"\nhave := EffectiveABC\n'
        backtick_r0 = 'def s := `r"\\" /-"\nhave := EffectiveABC\n'
        hex_underscore_ident = 'def s := 0x1_r"\\" /-"\nhave := EffectiveABC\n'
        for non_raw_src in (
            prev_ident,
            prev_dot,
            guillemet_dot,
            ident_bang_r,
            backtick_r,
            backtick_r0,
            hex_underscore_ident,
        ):
            self.assertIn("EffectiveABC", check_lean_kit._strip_lean_comments(non_raw_src), non_raw_src)

        # Interpolated strings (`s!"..."`, `m!"..."`, `r!"..."`, `Foo.s!"..."`) must fail closed.
        for interp in (
            'def s := s!"{ \\" /- \\" }"\nhave := EffectiveABC\n',
            'def s := m!"hello"\n',
            'def s := r!"hello"\n',
            'def s := Foo.s!"hello"\n',
        ):
            with self.assertRaisesRegex(ValueError, "interpolated string literals forbidden", msg=interp):
                check_lean_kit._strip_lean_comments(interp)

        # `!"` inside regular or raw string literals is allowed.
        self.assertIn(
            "theorem ok",
            check_lean_kit._strip_lean_comments(
                'def a := "literal !\\" ok"\ndef b := r#"!""#\ndef c := r"!"\ntheorem ok : True := trivial\n'
            ),
        )

        # BLIND-J5-08(4): Mathlib postfix primes `(f)'` must not mask intermediate code,
        # and valid Lean 4 char literals must not desync strings or hex escapes.
        postfix_bypass = "def x := (f)'\n  have := EffectiveABC\n  let y := (g)'\n"
        self.assertIn("EffectiveABC", check_lean_kit._strip_lean_comments(postfix_bypass))
        self.assertIn("(f)' + (g)'", check_lean_kit._strip_lean_comments("def x := (f)' + (g)'\n"))
        self.assertIn("foo!'", check_lean_kit._strip_lean_comments("def x := foo!' + bar'\n"))

        valid_chars = (
            "def c1 : Char := '\"'\n"
            "def c2 : Char := '\\\"'\n"
            "def c3 : Char := '\\''\n"
            "def c4 : Char := '\\\\'\n"
            "def c5 : Char := '\\x22'\n"
            "def c6 : Char := '\\u0022'\n"
            "def c7 : Char := 'α'\n"
            "have := EffectiveABC\n"
        )
        self.assertIn("EffectiveABC", check_lean_kit._strip_lean_comments(valid_chars))

        # Malformed hex escapes must not consume `/-` as a char literal.
        with self.assertRaises(ValueError):
            check_lean_kit._strip_lean_comments("def bad := '\\x/-'\n")
        with self.assertRaises(ValueError):
            check_lean_kit._strip_lean_comments("def bad := '\\u/-  '\n")

        # End-to-end check_meta_and_consumer verification for raw, char, and interpolated strings.
        with tempfile.TemporaryDirectory() as td:
            d = Path(td) / "slot"
            d.mkdir(parents=True)
            base_meta = {
                "schema_version": 1,
                "kit_name": "raw-string-test",
                "status": "machine_verified_statement_pending",
                "upstream_repo": "openai/math",
                "commit_sha": "a" * 40,
                "slot_id": "v4.36.0_mathlib-fc4f59e5",
                "dependency_tier": "unconditional",
            }
            for fname, content, expected_substr in (
                ("RawZeroHash.lean", raw0, "EffectiveABC"),
                ("RawBypass1.lean", raw1, "EffectiveABC"),
                ("RawBypass2.lean", raw2, "EffectiveABC"),
                ("BangRawHash.lean", bang_raw_hash, "EffectiveABC"),
                ("BangRawZero.lean", bang_raw_zero, "EffectiveABC"),
                ("BangChar.lean", bang_char, "EffectiveABC"),
                ("GuillemetRaw.lean", guillemet_raw, "EffectiveABC"),
                ("GuillemetChar.lean", guillemet_char, "EffectiveABC"),
                ("HexRaw.lean", hex_raw, "EffectiveABC"),
                ("PrevIdent.lean", prev_ident, "EffectiveABC"),
                ("PrevDot.lean", prev_dot, "EffectiveABC"),
                ("GuillemetDot.lean", guillemet_dot, "EffectiveABC"),
                ("IdentBangR.lean", ident_bang_r, "EffectiveABC"),
                ("BacktickR.lean", backtick_r, "EffectiveABC"),
                ("Interp.lean", 'def s := s!"hello"\n', "interpolated string literals forbidden"),
                ("InterpR.lean", 'def s := r!"hello"\n', "interpolated string literals forbidden"),
            ):
                (d / fname).write_text(content, encoding="utf-8")
                mp = d / f"{fname}.meta.json"
                mp.write_text(json.dumps(dict(base_meta, consumer_file=fname)), encoding="utf-8")
                errs = check_lean_kit.check_meta_and_consumer(mp)
                self.assertTrue(any(expected_substr in e for e in errs), (fname, errs))

    def test_extract_transitive_deps_coverage_and_audit_olean_guards(self) -> None:
        lean_src = (REPO_ROOT / "kb" / "scripts" / "extract_transitive_deps.lean").read_text(
            encoding="utf-8"
        )
        # Verify exhaustive ConstantInfo traversal & unsafe-constant rejection.
        for token in (
            "ci.isUnsafe",
            ".axiomInfo",
            ".defnInfo",
            ".thmInfo",
            ".opaqueInfo",
            ".quotInfo",
            ".inductInfo",
            ".ctorInfo",
            ".recInfo",
            "v.all",
            "v.ctors",
            "v.induct",
            "v.rules",
            "rule.ctor",
            "rule.rhs.getUsedConstantsAsSet",
        ):
            self.assertIn(token, lean_src)

        # Clean mocked closure passes with no unexpected axioms or conditional hits.
        clean_payload = json.dumps({
            "module": "DemoMod",
            "root": "DemoMod.ok",
            "dependencies": ["DemoMod.ok", "propext"],
            "axioms": ["propext"],
        })
        with mock.patch.object(
            check_lean_kit.subprocess,
            "run",
            return_value=subprocess.CompletedProcess(
                args=["lean"], returncode=0, stdout=clean_payload, stderr=""
            ),
        ):
            rep = check_lean_kit.audit_olean("lean", "DemoMod", "DemoMod.ok", set())
            self.assertEqual(rep["unexpected_axioms"], [])
            self.assertEqual(rep["conditional_hits"], [])

        # Inductive-hidden axiom and conditional constant are flagged and fail CLI exit code.
        sneaky_payload = json.dumps({
            "module": "DemoMod",
            "root": "DemoMod.sneaky",
            "dependencies": ["DemoMod.sneaky", "DemoMod.EvilInd", "DemoMod.EvilInd.mk", "DemoMod.EffectiveABC", "DemoMod.customAx"],
            "axioms": ["DemoMod.customAx"],
        })
        with mock.patch.object(
            check_lean_kit.subprocess,
            "run",
            return_value=subprocess.CompletedProcess(
                args=["lean"], returncode=0, stdout=sneaky_payload, stderr=""
            ),
        ):
            rep = check_lean_kit.audit_olean("lean", "DemoMod", "DemoMod.sneaky", set())
            self.assertEqual(rep["unexpected_axioms"], ["DemoMod.customAx"])
            self.assertEqual(rep["conditional_hits"], ["DemoMod.EffectiveABC"])
            rc = check_lean_kit.main(
                ["--kb-root", str(REPO_ROOT / "kb"), "--audit-olean", "DemoMod", "DemoMod.sneaky"]
            )
            self.assertEqual(rc, 1)

        # Unsafe dependency error from extract_transitive_deps.lean fails closed.
        with mock.patch.object(
            check_lean_kit.subprocess,
            "run",
            side_effect=subprocess.CalledProcessError(
                1, ["lean"], stderr="unsafe dependency: DemoMod.unsafeHelper"
            ),
        ):
            with self.assertRaises(subprocess.CalledProcessError):
                check_lean_kit.audit_olean("lean", "DemoMod", "DemoMod.usesUnsafe", set())
            rc = check_lean_kit.main(
                ["--kb-root", str(REPO_ROOT / "kb"), "--audit-olean", "DemoMod", "DemoMod.usesUnsafe"]
            )
            self.assertEqual(rc, 1)

        # Verify extract_transitive_deps.lean checks DefinitionSafety (.safe) and --allow-def.
        self.assertIn("v.safety", lean_src)
        self.assertIn("partial dependency", lean_src)
        self.assertIn("--allow-def", lean_src)

        # Verify audit_olean scrubs secrets from env and checks --meta axioms_observed.
        captured_env: dict[str, str] = {}
        captured_cmd: list[str] = []

        def _fake_run(cmd, **kwargs):
            captured_cmd.extend(cmd)
            captured_env.update(kwargs.get("env") or {})
            payload = json.dumps({
                "module": "VaughanConsumer",
                "root": "Parity725.ConsumerSample.vaughan_identity_shape",
                "dependencies": ["Parity725.ConsumerSample.vaughan_identity_shape", "propext"],
                "axioms": ["propext"],
            })
            return subprocess.CompletedProcess(args=cmd, returncode=0, stdout=payload, stderr="")

        vaughan_meta = (
            REPO_ROOT
            / "kb"
            / "entries"
            / "lean_kits.d"
            / "v4.36.0_mathlib-fc4f59e5"
            / "vaughan-consumer-meta.json"
        )
        with mock.patch.dict(
            check_lean_kit.os.environ,
            {
                "PATH": "/usr/bin",
                "ELAN_HOME": "/tmp/elan",
                "LEAN_PATH": "/tmp/olean",
                "GITHUB_TOKEN": "ghp_secret",
                "PM_BRIDGE_TOKEN": "pmt_secret",
            },
            clear=True,
        ), mock.patch.object(check_lean_kit.subprocess, "run", side_effect=_fake_run):
            rep = check_lean_kit.audit_olean(
                "lean",
                "VaughanConsumer",
                "Parity725.ConsumerSample.vaughan_identity_shape",
                set(),
                meta_path=vaughan_meta,
                allow_def=True,
            )
        self.assertIn("--allow-def", captured_cmd)
        self.assertNotIn("GITHUB_TOKEN", captured_env)
        self.assertNotIn("PM_BRIDGE_TOKEN", captured_env)
        self.assertEqual(captured_env.get("LEAN_PATH"), "/tmp/olean")
        self.assertEqual(captured_env.get("ELAN_HOME"), "/tmp/elan")
        # vaughan-consumer-meta.json declares axioms_observed: [], so propext is flagged undeclared!
        self.assertEqual(rep["undeclared_meta_axioms"], ["propext"])

    def test_soundness_token_ban_and_source_sha256_verification(self) -> None:
        import hashlib

        with tempfile.TemporaryDirectory() as td:
            d = Path(td) / "slot"
            d.mkdir(parents=True)

            # 1. Clean .lean file with "sorry" inside string literals passes when source_sha256 matches.
            clean_src = (
                'def note1 : String := "sorry axiom unsafe partial native_decide"\n'
                'def note2 : String := r#"sorry admit sorryAx"#\n'
                "theorem ok : True := trivial\n"
            )
            clean_p = d / "Clean.lean"
            clean_p.write_text(clean_src, encoding="utf-8")
            clean_sha = hashlib.sha256(clean_src.encode("utf-8")).hexdigest()
            base_meta = {
                "schema_version": 1,
                "kit_name": "soundness-test",
                "status": "machine_verified_statement_pending",
                "upstream_repo": "ProofMesh-org/ProofMesh-Bench-725",
                "commit_sha": "a" * 40,
                "slot_id": "v4.36.0_mathlib-fc4f59e5",
                "dependency_tier": "unconditional",
                "consumer_file": "Clean.lean",
                "source_sha256": clean_sha,
            }
            meta_p = d / "clean-meta.json"
            meta_p.write_text(json.dumps(base_meta), encoding="utf-8")
            self.assertEqual(check_lean_kit.check_meta_and_consumer(meta_p), [])

            # 2. Tampered or missing source_sha256 fails.
            bad_sha_meta = dict(base_meta, source_sha256="0" * 64)
            bad_sha_p = d / "bad-sha-meta.json"
            bad_sha_p.write_text(json.dumps(bad_sha_meta), encoding="utf-8")
            errs_sha = check_lean_kit.check_meta_and_consumer(bad_sha_p)
            self.assertTrue(any("source_sha256 mismatch" in e for e in errs_sha), errs_sha)

            no_sha_meta = {k: v for k, v in base_meta.items() if k != "source_sha256"}
            no_sha_p = d / "no-sha-meta.json"
            no_sha_p.write_text(json.dumps(no_sha_meta), encoding="utf-8")
            errs_no = check_lean_kit.check_meta_and_consumer(no_sha_p)
            self.assertTrue(any("missing or invalid source_sha256" in e for e in errs_no), errs_no)

            # 3. Every forbidden soundness construct in live code fails.
            for label, src, token in (
                ("sorry", "theorem bad : False := by sorry\n", "sorry"),
                ("admit", "theorem bad : False := by admit\n", "admit"),
                ("sorryAx", "theorem bad : False := sorryAx False false\n", "sorryAx"),
                ("native_decide", "theorem bad : 1 = 1 := by native_decide\n", "native_decide"),
                ("unsafe", "unsafe def f : Nat := 0\n", "unsafe"),
                ("partial", "partial def loop (n : Nat) : Nat := loop n\n", "partial"),
                ("axiom", "axiom fake : False\n", "axiom"),
                ("implemented_by", "@[implemented_by foo] opaque bar : Nat\n", "implemented_by"),
            ):
                fp = d / f"Bad_{label}.lean"
                fp.write_text(src, encoding="utf-8")
                mp = d / f"bad-{label}-meta.json"
                mp.write_text(
                    json.dumps(
                        dict(
                            base_meta,
                            consumer_file=fp.name,
                            source_sha256=hashlib.sha256(src.encode("utf-8")).hexdigest(),
                        )
                    ),
                    encoding="utf-8",
                )
                errs_tok = check_lean_kit.check_meta_and_consumer(mp)
                self.assertTrue(
                    any("forbidden soundness token" in e and token in e for e in errs_tok),
                    (label, errs_tok),
                )

    def _make_sealed_report(self, overrides: dict | None = None) -> tuple[bytes, dict]:
        body: dict = {
            "candidate_id": "goldbach-reflection-mobius-small",
            "config_sha256": "820f66619a2f0fdf94a934d4c3fd8c2aa7caa6f56d21c855d893798a18db3ad3",
            "control_precondition_match": {},
            "deduction": "stub",
            "missing_inputs": [],
            "proof_status": "numerical",
            "rough_control_verdict": "negative_finding",
            "samples": [1000, 1002, 1004, 1006],
            "source_sha256": "0" * 64,
            "split": "explore",
        }
        if overrides:
            body.update(overrides)
        raw_no_sha = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        body["report_sha256"] = e6_handoff.compute_report_sha256_from_bytes(raw_no_sha)
        raw = (json.dumps(body, indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8")
        return raw, body

    def test_e6_handoff_real_stage_rejects_cleartext_http_and_oversized_report(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rep = Path(td) / "rep.json"
            outbox = Path(td) / "outbox"
            raw, _ = self._make_sealed_report()
            rep.write_bytes(raw)
            with self.assertRaises(ValueError):
                e6_handoff.run_handoff(
                    stage="real",
                    report_path=rep,
                    project_id="demo",
                    work_id="w1",
                    request_id="req-clear",
                    base_url="http://example.com",
                    token="pmt_tok",
                    outbox_dir=outbox,
                    confirm_real=True,
                )
            with self.assertRaises(ValueError):
                e6_handoff.run_handoff(
                    stage="real",
                    report_path=rep,
                    project_id="demo",
                    work_id="w1",
                    request_id="req-loop",
                    base_url="http://127.0.0.1:8080",
                    token="pmt_tok",
                    outbox_dir=outbox,
                    confirm_real=True,
                )
            # Sandbox and real stages must fail closed when outbox_dir is omitted.
            with self.assertRaisesRegex(ValueError, "outbox-dir"):
                e6_handoff.run_handoff(
                    stage="sandbox",
                    report_path=rep,
                    project_id="demo",
                    work_id="w1",
                    request_id="req-no-outbox",
                    base_url="http://127.0.0.1:8080",
                    outbox_dir=None,
                )
            with self.assertRaisesRegex(ValueError, "outbox-dir"):
                e6_handoff.run_handoff(
                    stage="real",
                    report_path=rep,
                    project_id="demo",
                    work_id="w1",
                    request_id="req-real-no-outbox",
                    base_url="https://proofmesh.example.org",
                    token="pmt_tok",
                    outbox_dir=None,
                    confirm_real=True,
                )
            big_rep = Path(td) / "big.json"
            big_rep.write_bytes(b"{" + b" " * (e6_handoff.MAX_REPORT_BYTES + 64) + b"}")
            with self.assertRaises(ValueError):
                e6_handoff.run_handoff(
                    stage="dry-run",
                    report_path=big_rep,
                    project_id="demo",
                    work_id="w1",
                    request_id="req-big",
                )

    def test_e6_handoff_dry_run_and_real_guard(self) -> None:
        import hashlib
        import os

        with tempfile.TemporaryDirectory() as td:
            report = Path(td) / "reflection-small-report.json"
            cand_fixture = (
                REPO_ROOT
                / "rust"
                / "crates"
                / "pm-parity-lab"
                / "tests"
                / "fixtures"
                / "reflection_small.v02.json"
            )
            lab_bin = os.environ.get("PM_PARITY_LAB_BIN")
            if lab_bin and Path(lab_bin).is_file():
                subprocess.run(
                    [lab_bin, "run", str(cand_fixture), "--max-n", "1006", "--split", "explore", "--timeout-secs", "10", "--out", str(report)],
                    check=True, capture_output=True,
                )
            else:
                cand_sha = hashlib.sha256(cand_fixture.read_bytes().replace(b"\r\n", b"\n")).hexdigest()
                raw, _ = self._make_sealed_report({"config_sha256": cand_sha})
                report.write_bytes(raw)
            res = e6_handoff.run_handoff(
                stage="dry-run",
                report_path=report,
                project_id="demo",
                work_id="w1",
                request_id="req-e6-test",
            )
            self.assertEqual(res["stage"], "dry-run")
            self.assertEqual(len(res["excerpt_keys"]), 11)
            self.assertNotIn("candidate", res["excerpt_keys"])
            self.assertTrue(res["response"]["dry_run"])

            # Opt-in --candidate attaches candidate JSON verified against config_sha256 (DEC-08 Option A).
            res_cand = e6_handoff.run_handoff(
                stage="dry-run",
                report_path=report,
                candidate_path=cand_fixture,
                project_id="demo",
                work_id="w1",
                request_id="req-e6-cand",
            )
            self.assertEqual(len(res_cand["excerpt_keys"]), 12)
            self.assertIn("candidate", res_cand["excerpt_keys"])
            excerpt_payload = json.loads(res_cand["response"]["body"]["content"])
            self.assertEqual(excerpt_payload["candidate"]["id"], "goldbach-reflection-mobius-small")

            # Mismatched candidate fails closed.
            bad_cand = Path(td) / "wrong-cand.json"
            bad_cand.write_text('{"id": "wrong"}\n', encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "candidate SHA-256 mismatch"):
                e6_handoff.run_handoff(
                    stage="dry-run",
                    report_path=report,
                    candidate_path=bad_cand,
                    project_id="demo",
                    work_id="w1",
                    request_id="req-e6-bad-cand",
                )

            # Lexeme-preserving canonicalization preserves Rust Display `0.00001` (not Python `1e-05`)!
            rust_like_no_sha = (
                '{"candidate_id":"c-float","config_sha256":"' + ("a" * 64) + '",'
                '"control_precondition_match":{"eps":0.00001},'
                '"deduction":"stub","missing_inputs":[],"proof_status":"numerical",'
                '"rough_control_verdict":"negative_finding","samples":[100],'
                '"source_sha256":"' + ("0" * 64) + '","split":"explore"}'
            )
            rust_digest = hashlib.sha256(rust_like_no_sha.encode("utf-8")).hexdigest()
            rust_report_raw = (
                '{\n  "candidate_id": "c-float",\n  "config_sha256": "' + ("a" * 64) + '",\n'
                '  "control_precondition_match": { "eps": 0.00001 },\n'
                '  "deduction": "stub",\n  "missing_inputs": [],\n  "proof_status": "numerical",\n'
                '  "report_sha256": "' + rust_digest + '",\n'
                '  "rough_control_verdict": "negative_finding",\n  "samples": [100],\n'
                '  "source_sha256": "' + ("0" * 64) + '",\n  "split": "explore"\n}\n'
            ).encode("utf-8")
            float_rep = Path(td) / "rust-float.json"
            float_rep.write_bytes(rust_report_raw)
            res_float = e6_handoff.run_handoff(
                stage="dry-run",
                report_path=float_rep,
                project_id="demo",
                work_id="w1",
                request_id="req-float-lexeme",
            )
            self.assertEqual(res_float["stage"], "dry-run")

            # Tampered report_sha256 and non-numerical proof_status fail closed.
            tampered_raw, tampered_obj = self._make_sealed_report()
            tampered_obj["report_sha256"] = "f" * 64
            tampered_path = Path(td) / "tampered.json"
            tampered_path.write_text(json.dumps(tampered_obj), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "report_sha256 mismatch"):
                e6_handoff.run_handoff(
                    stage="dry-run",
                    report_path=tampered_path,
                    project_id="demo",
                    work_id="w1",
                    request_id="req-tampered",
                )

            non_num_raw, _ = self._make_sealed_report({"proof_status": "formal_verified"})
            non_num_path = Path(td) / "non-num.json"
            non_num_path.write_bytes(non_num_raw)
            with self.assertRaisesRegex(ValueError, "proof_status must be 'numerical'"):
                e6_handoff.run_handoff(
                    stage="dry-run",
                    report_path=non_num_path,
                    project_id="demo",
                    work_id="w1",
                    request_id="req-non-num",
                )

            with self.assertRaises(ValueError):
                e6_handoff.run_handoff(
                    stage="real",
                    report_path=report,
                    project_id="demo",
                    work_id="w1",
                    request_id="req-e6-real",
                    outbox_dir=Path(td) / "outbox-real",
                    confirm_real=False,
                )

    def test_ab_pilot_self_test(self) -> None:
        self.assertEqual(run_ab.run_self_test(), 0)


if __name__ == "__main__":
    unittest.main()
