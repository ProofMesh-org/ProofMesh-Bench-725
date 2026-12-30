"""M4 custody, adversarial gate, real-tool integration and scoring regressions."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

from benchmarks.blind.blindlib.canonical import load_json
from benchmarks.m4_relay import blinding, demo, lean, lean_diagnostics, manifest, runtime, workspace
from benchmarks.m4_relay.leakcheck import deny_terms, scan_text
from benchmarks.m4_relay.reviews import agreement
from benchmarks.m4_relay.schema import ARMS, now, token_count, validate_plan

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from _m4_relay_custody import BatonCustodyCases
from _m4_relay_fixtures import NEED_TOOLS, REAL_TOOLS, alter
from _m4_relay_lean import LeanReplayCases
from _m4_relay_scoring import ScoringCases

EXPECTED = runtime.REPO / "benchmarks/blind/examples/synthetic/expected"


class ValidationTests(unittest.TestCase):
    def test_lean_at_g_is_not_an_acronym(self):
        for tactic in ("rw [h] at g", "simp at g", "rcases h at g", "exact g", "simp at g h",
                       "rw [h] at g h", "rw [h] at g <;> exact g", "rwa [h] at g", "rwa [h] at   g",
                       "simp only [h] at g"):
            with self.subTest(tactic=tactic):
                scan_text(tactic, [], lean_source=True)
        for text in ("look at g", "simp at%20g",
                     "simp at\u00a0g", "rw [h] at /--/ g", "simp at &#32;g",
                     "rw [h] at&#32;g", "simp at\ng", r"simp at\u0020g", "-- rw [h] at g",
                     "/- simp at g -/", 'def s := "simp at g"', 'def t := r#"rw [h] at g"#',
                     'def «a; simp at g» := 1', "simp at g -- at g", "simp at g\n-- at  g"):
            with self.subTest(text=text), self.assertRaisesRegex(ValueError, "prohibited"):
                scan_text(text, [], lean_source=True)
        for token in ("ATG", "atg", "ProofsATG", "ATGProofs", "A&#84;G", r"A\u0054G",
                      "A.T.G", "A-T-G", "A_T_G", "A T G", "AT G", "at.g", "ＡＴＧ"):
            with self.subTest(token=token), self.assertRaisesRegex(ValueError, "prohibited"):
                scan_text("rw [h] at g\n" + token, [], lean_source=True)
        with self.assertRaisesRegex(ValueError, "custodian exclusion"):
            scan_text("simp at g\nprivate solution", ["private solution"], lean_source=True)

    def test_prose_and_encoded_kb_locations_never_get_a_lean_exception(self):
        for text in ("simp at g", "rw [h] at g", "# simp at g", "at g", "at  g", "at\tg",
                     "at&#32;g", "at%20g", json.dumps({"command": "simp at g"})):
            with self.subTest(text=text), self.assertRaisesRegex(ValueError, "prohibited"):
                scan_text(text, [], chat=False)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            kb = root / "seed"
            for i, token in enumerate(("at  g", "at\tg", "at%20g", "at&#32;g", "simp at g")):
                seed = kb / "lemmas" / f"case{i}.json"
                manifest.write(seed, dict(id=f"case{i}", kind="lemma", trust_state="reviewed",
                                          findings="benchmark: " + token))
                with self.subTest(token=token), self.assertRaisesRegex(ValueError, "prohibited"):
                    manifest.freeze_run(root / "run", demo.sample_plan(), "Task", kb, demo.sample_suite(),
                                        answers=["private solution"])
                self.assertFalse((root / "run").exists())
                seed.unlink()

    def test_full_diagnostics_require_one_unsolved_error_across_both_streams(self):
        error = "<stdin>:3:2: error: unsolved goals\n" + "long context\n" * 6000
        other = "<stdin>:2:1: error: unexpected token\n"
        self.assertTrue(lean._routine_failed(dict(exit_code=1, stdout="", stderr=error)))
        for stdout, stderr in [(error, other), (other + error, ""), (error * 2, ""), ("", other)]:
            with self.subTest(lengths=(len(stdout), len(stderr))):
                self.assertFalse(lean._routine_failed(dict(exit_code=1, stdout=stdout, stderr=stderr)))
        self.assertFalse(lean._routine_failed(dict(status="unverified", reason="timeout")))
        # A short display tail alone cannot establish failure if the capture was incomplete.
        missing = lean_diagnostics.unpack(dict(exit_code=1, stdout=error[:100], stderr=""))
        self.assertFalse(lean._routine_failed(missing))

    def test_lean_lexical_mask_preserves_offsets_and_newlines(self):
        for inert in ('-- constant axiom sorry /- "\r\n',
                      '/-- constant -- " /- nested /- sorry -/ -/ α -/',
                      '/-! documentation\n/- axiom -/\nconstant -/',
                      r'"-- /- \" constant \\ sorry -/"', 'r##"-- " /- axiom -/ "##', """'"'"""):
            with self.subTest(inert=inert):
                source = "α " + inert + " axiom rogue : False"
                view = lean._strip_comments_and_strings(source)
                self.assertEqual(view, "α " + "".join(c if c in "\r\n" else " " for c in inert)
                                 + " axiom rogue : False")
                self.assertEqual(view.index("axiom"), source.index("axiom rogue"))
        self.assertFalse(lean._prohibited('def count\' := "-- constant"\n-- sorry'))
        self.assertTrue(lean._prohibited('def «--» := 1\naxiom rogue : False'))

    def test_lean_prohibited_code_and_malformed_literals_fail_closed(self):
        for code in ("constant foo : Nat", "axiom rogue : False", "theorem bad : False := by sorry",
                     "theorem bad : False := by admit", "opaque hidden : Nat", "partial def f := f",
                     "unsafe def f := 1", "@[implemented_by alt] def f := 1", "#eval 1",
                     '/- harmless /- constant -/ -/ axiom rogue : False',
                     '/- safe -/ theorem bad : False := by sorry',
                     'theorem bad : False := by let _ := "--"; sorry',
                     'def foo := s!"literal sorry { (sorry : Nat) }"',
                     '/- unclosed /- sorry -/', '"unterminated', 'r#"unclosed"'):
            with self.subTest(code=code), patch.object(lean, "verify", side_effect=AssertionError("ran Lean")):
                self.assertEqual(lean.audit_source(code)["status"], "rejected")

    def test_p1_8_reject_partial_mixed_or_inconsistent_counts(self):
        self.assertIsNone(token_count(None))
        for pair in (("input_tokens", "output_tokens"), ("prompt_tokens", "completion_tokens"),
                     ("input", "output")):
            left, right = pair
            self.assertEqual(token_count({left: 9, right: 0, "total": 9}), 9)
            for payload in ({"total_tokens": 1, left: 10000}, {"total": 1, right: 9000},
                            {"total": 99, left: 1}, {"total": 10, left: 7, right: 4},
                            {"total": 3, "total_tokens": 4, left: 1, right: 2}):
                with self.subTest(payload=payload), self.assertRaises(ValueError):
                    token_count(payload)
        for payload in ({"total": 1, "unrecognized": 10000}, {"input": 1, "output_tokens": 2},
                        {"input": 1, "output": 2, "prompt_tokens": 3, "completion_tokens": 0}):
            with self.assertRaises(ValueError):
                token_count(payload)

    def test_controls_and_telemetry(self):
        for ids in (["a"], ["a", "a"], ["one", "../other"], ["A", "a"]):
            with self.assertRaises(ValueError):
                validate_plan(dict(demo.sample_plan(), baton_ids=ids))
        with self.assertRaises(ValueError):
            validate_plan(dict(demo.sample_plan(), targets={}))
        self.assertIsNone(token_count(None))
        self.assertEqual(token_count({"input_tokens": 8, "output_tokens": 3, "total_tokens": 11}), 11)
        self.assertEqual(token_count({"total_tokens": 99}), 99)
        for bad in (0, -1, 1.5, False, {}, {"total_tokens": 0}, {"input_tokens": 2},
                    {"input_tokens": 2, "output_tokens": 3, "total_tokens": 2}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                token_count(bad)

    def test_private_blind_set_requires_matching_commitment(self):
        bundle = load_json(EXPECTED / "custodian/sealed_bundle.json")
        commitment = load_json(EXPECTED / "public/commitment.json")
        terms = deny_terms([], bundle, commitment)
        for value in [bundle["items"][0]["salt"], bundle["items"][1]["item"]["source"]["decl"],
                      bundle["items"][0]["item"]["answer"]["rationale"]]:
            with self.assertRaisesRegex(ValueError, "custodian exclusion"):
                scan_text(value, terms)
        bundle["items"][0]["item"]["answer"]["rationale"] += "edited"
        with self.assertRaisesRegex(ValueError, "commitment"):
            deny_terms([], bundle, commitment)
        for args in (([], None, None), ([], bundle, None), ([], None, commitment)):
            with self.assertRaises(ValueError):
                deny_terms(*args)

    def test_forbidden_families_and_encoded_text(self):
        cases = ["ATG", "ATG_notes", "a.t.g", "ＡＴＧ", "A\u200bTG", "openai/math",
                 r"openai\math", "OpenAI%2Fmath", r"\u0041\u0054\u0047", "Fuzeyam LP",
                 "blind_test_answer", "标准答案", '{"proof_body": "abc"}', 'role: "assistant"',
                 "HIDDEN\n\t  SOLUTION", *[f"family_{i}.txt" for i in range(382, 387)]]
        for value in cases:
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "leakcheck"):
                scan_text(value, ["hidden solution"])
        scan_text("A bound applies to family 400.", [])

    def test_fingerprint_scrubber_preserves_mathematics(self):
        material = """# Arm A
Arm-B Arm_C A组 B 组 组C
research-1227 pm1227_atlas_query pm-atlas kb/v3
_drafts trust_state needs_recheck six-field handoff
commit 482abc78412
Author: somebody <person@example.org>
MCP tool call: {"tool":"pm1227_lean_verify"}
{"jsonrpc": "2.0","method":"tools/call"}
## Findings
x₀ ∈ ℕ
"""
        self.assertEqual(blinding.scrub(material), "x₀ ∈ ℕ")
        self.assertEqual(list(blinding._content({"agent_id": "author", "findings": "math",
                                                 "review": {"note": "private"}})), ["math"])

    def test_agreement_has_explicit_degenerate_case(self):
        stat = agreement([1, 2, 3], [1, 2, 1])
        self.assertEqual(stat["exact_agreement"], 2 / 3)
        self.assertEqual(stat["mean_absolute_difference"], 2 / 3)
        self.assertEqual(stat["cohens_kappa"], 0.5)
        self.assertIsNone(agreement([2, 2], [2, 2])["cohens_kappa"])


class CustodyTests(BatonCustodyCases, unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.root = self.base / "run"
        self.plan = demo.init_sample(self.root)

    def start(self, arm="A", index=0, **kwargs):
        ids = dict(agent_id=f"agent-{arm}-{index}", session_id=f"session-{arm}-{index}", history_messages=0)
        return workspace.start_baton(self.root, arm, self.plan["baton_ids"][index], **(ids | kwargs))

    def obs(self, work, arm="A", index=0):
        (work / "note.md").write_text("An observation.", encoding="utf-8")
        obs = demo.sample_observation(arm, index, now())
        obs.update(review_files=["note.md"], claims=[], review={"reviewer_id": "independent",
                   "decision": "accepted", "note": "Checked the step"})
        return obs

    def seal(self, arm, index, obs, **kwargs):
        return workspace.seal_baton(self.root, arm, self.plan["baton_ids"][index], obs, **kwargs)

    def test_p0_4_decoded_seed_names_and_values_fail_before_publication(self):
        cases = (["ATGProofs", "A&#84;G", "openai&#47;math", "Fuze&#121;am LP", "OpenAI\nmath",
                  "openai%252Fmath", r"OpenAI\u002fmath", "o.p.e.n.ai%2fma_th", "A%26%2384%3BG", "Family ID: 382",
                  "Family_No_386", "Family No. 385", "private\nsolution", "PRIVATE%20solution",
                  "private&#95;solution", r"private\nsolution", "private...solution"]
                 + [f"Family_ID_{n}" for n in range(382, 387)])
        target = self.base / "prohibited"
        for i, value in enumerate(cases):
            for filename in (True, False):
                kb = self.base / f"seed-{i}-{filename}"
                path = kb / "lemmas" / ((value if filename else "clean") + ".json")
                manifest.write(path, dict(id="item", trust_state="reviewed",
                                          findings="Safe." if filename else value))
                with self.subTest(value=value, filename=filename), self.assertRaisesRegex(ValueError, "leakcheck"):
                    manifest.freeze_run(target, demo.sample_plan(), "Task", kb, demo.sample_suite(),
                                        answers=["private solution"])
                self.assertFalse(target.exists())
        work = self.start()
        obs = self.obs(work)
        (work / "extra.md").write_text("Fuze&#121;am LP")
        with self.assertRaisesRegex(ValueError, "leakcheck"):
            self.seal("A", 0, obs)

    def test_padded_family_ids_and_camel_case_in_paths_and_contents(self):
        target = self.base / "rejected"
        cases = ["ProofsATG", "MoreProofsATGExamples", "Proofs%41%54%47", "Family No. 0000384",
                 "Family_Ｎｏ_０３８５", "Family ID ٠٣٨٤", *[f"Family_No_{n:04d}" for n in range(382, 387)]]
        for i, token in enumerate(cases):
            for in_name in (True, False):
                seed = self.base / f"seed-{i}-{in_name}"
                filename = (token if in_name else "safe") + ".json"
                manifest.write(seed / "lemmas" / filename, dict(
                    id="canary", trust_state="reviewed", findings="Neutral" if in_name else token))
                with self.subTest(token=token, in_name=in_name), self.assertRaisesRegex(ValueError, "leakcheck"):
                    manifest.freeze_run(target, demo.sample_plan(), "Task", seed, demo.sample_suite(),
                                        answers=["private solution"])
                self.assertFalse(target.exists())
        for safe in ("Family_No_0381", "Family ID 0387", "Family_No_03820", "ProofsAtlas", "Nat.gcd"):
            scan_text(safe, [])

    def test_timestamped_roles_block_seal_and_legacy_forwarding(self):
        first = self.start()
        obs = self.obs(first)
        for role in ("**User (09:30):**", "**Assistant [12:00]:**", "User (UTC):",
                     "> __SYSTEM [10:20] (UTC)__：", "### Developer (12:15:02)",
                     "Assistant 09:31:", "User &#40;09:30&#41;:"):
            (first / "note.md").write_text(role + "\nPrivate canary.")
            with self.subTest(role=role), self.assertRaisesRegex(ValueError, "chat history"):
                self.seal("A", 0, obs)
            self.assertFalse((self.root / "seals/A/one-hop").exists())
        # Simulate a previously accepted transcript. Its hashes still match,
        # so the fresh projection must run today's gate before releasing it.
        (first / "note.md").write_text("**User (09:30):** Ask.\n**Assistant (09:31):** Reply.")
        with patch.object(workspace, "scan_tree"):
            self.seal("A", 0, obs)
        second = self.start(index=1)
        self.seal("A", 1, self.obs(second, index=1))
        with self.assertRaisesRegex(ValueError, "chat history"):
            self.start(index=2)
        self.assertFalse((self.root / "sessions/A/last-hop").exists())

    def test_any_arm_prefix_removed_and_blocked_at_release(self):
        packets = self.base / "packets"
        for packet in blinding.PACKETS:
            manifest.write(packets / packet / "submission.json", {"problem": "Task", "work": ["A result."]})
        for field in ("arm_letter", "arm_tag", "arm_x9", "arm_代号", "EXPERIMENT_ARM_ALIAS",
                      "experiment_arm_new_field", "armLetter", "experimentArmTag", "arm%5Ffuture", r"arm\_marker"):
            for value in (f"{field}: C", f"{field} = B", json.dumps({"summary": f"{field} = A"}),
                          f"~~~yaml\n{field}: B\n~~~"):
                with self.subTest(value=value):
                    self.assertEqual(blinding.scrub("A result.\n" + value), "A result.")
                    alter(packets / "PACKET-01/submission.json",
                          json.dumps({"problem": "Task", "work": [value]}).encode())
                    with self.assertRaises(ValueError):
                        blinding.audit_packets(packets, [], 1)
        self.assertEqual(blinding.scrub("farm_size = n"), "farm_size = n")

    def test_p1_7_markdown_transcripts_cannot_reach_synthesis(self):
        first = self.start()
        obs = self.obs(first)
        for transcript in ("**User:** Investigate this.\n**Assistant:** Prior chat canary.",
                           "### Assistant: canary", "> System: canary", "> **Developer**: canary",
                           "__User__：canary", "## **Assistant**\ncanary", '{"text":"**User:** canary"}'):
            (first / "note.md").write_text(transcript)
            with self.subTest(transcript=transcript), self.assertRaisesRegex(ValueError, "chat history"):
                self.seal("A", 0, obs)
            self.assertFalse((self.root / "seals/A/one-hop").exists())
        logs = self.base / "private"
        logs.mkdir()
        (logs / "trace.md").write_text("**User:** Private canary.")
        self.seal("A", 0, self.obs(first), logs=logs)
        second = self.start(index=1)
        self.seal("A", 1, self.obs(second, index=1))
        final = self.start(index=2)
        self.assertFalse(any("canary" in p.read_text() for p in final.rglob("*") if p.is_file()))

    @unittest.skipUnless(REAL_TOOLS, NEED_TOOLS)
    def test_blind_lean_locations_keep_private_file_boundaries(self):
        source = """theorem loc (a b : Nat) (h : a = b) (g : a = 0) : b = 0 := by
  rw [h] at g
  exact g
theorem multi (a : Nat) (g h : a + 0 = 0) : a = 0 := by
  simp at g h
  exact g
theorem spaced (a b : Nat) (h : a = b) (g : a = 0) : b = 0 := by
  rwa [h] at   g
"""
        self.assertTrue(lean.checked_lean(lean.audit_source(source)))
        for arm in ARMS:
            for i in range(3):
                work = self.start(arm, i)
                obs = self.obs(work, arm, i)
                if i == 0:
                    (work / "Valid.lean").write_text(source)
                    (work / "result.json").write_text('{"summary":"Conclusion."}')
                    obs["review_files"] += ["Valid.lean", "result.json"]
                self.seal(arm, i, obs)

        # Inject at projection time so the release gate is exercised independently of sealing.
        scrub = blinding.scrub
        for token in ("at g", "at  g", "at%20g"):
            for part in ("An observation.", "Conclusion.", source):
                def inject(value, identities):
                    text = scrub(value, identities)
                    if value == part:
                        text += "\n" + ("-- " if part == source else "") + "simp " + token
                    return text

                with self.subTest(token=token, part=part[:10]), patch.object(blinding, "scrub", inject):
                    with self.assertRaisesRegex(ValueError, "prohibited"):
                        blinding.blind(self.root)
                    self.assertFalse((self.root / "packets").exists())
                    self.assertFalse((self.root / "custodian/blind_key.json").exists())

        self.assertTrue(blinding.blind(self.root)["leak_audit_passed"])
        self.assertTrue(blinding.verify_blind(self.root)["leak_audit_passed"])
        for packet in blinding.PACKETS:
            path = self.root / "packets" / packet / "submission.json"
            doc = load_json(path)
            self.assertEqual(set(doc), {"problem", "work"})
            self.assertEqual(doc["work"][0], "An observation.\n\n" + source.rstrip() + "\n\nConclusion.")
        # A JSON escape must not be mistaken for the original ASCII spacing.
        alter(path, path.read_bytes().replace(b"at g", br"at\u0020g"))
        self.assertEqual(load_json(path), doc)
        with self.assertRaisesRegex(ValueError, "changed reviewer packet"):
            blinding.verify_blind(self.root)

    def test_p0_3_original_metadata_scrub_and_independent_release_audit(self):
        for arm in ARMS:
            for i in range(3):
                work = self.start(arm, i)
                obs = self.obs(work, arm, i)
                if not i:
                    note = ["Apply induction.", json.dumps({"arm_id": arm, "experiment_arm_label": arm,
                                                            "summary": f"arm_letter = {arm}"}),
                            f"arm_tag: {arm}",
                            "arm_label:\n  " + arm, f"experimentArmId = {arm}", f"**Arm ID**: {arm}",
                            "Arm A/B/C", f"session_id: {arm}",
                            f"~~~yaml\narm: {arm}\n~~~", f"试验分组代号为 {arm}，结论成立。"]
                    if arm == "B":
                        note.append("See .git/refs/heads/main and .gitignore")
                    if arm == "C":
                        note.extend(["inputs/previous/telemetry_calls.jsonl.bak", "see pm_atlas_query.log.gz",
                                     "wall_clock_ms=5 tokens_used_by_task=6 parent_ids=[]",
                                     "pm1227_lean_verify kb/v3 _drafts trust_state: reviewed"])
                    (work / "note.md").write_text("\n".join(note))
                if i == 1:
                    (work / "record.json").write_text(json.dumps(
                        {"arm": arm, "findings": f"试验分组代号为 {arm}，结论成立。"}))
                    obs["review_files"].append("record.json")
                self.seal(arm, i, obs)
        with patch.object(blinding, "scrub", return_value='{"arm_id":"C"}'):
            with self.assertRaises(ValueError):
                blinding.blind(self.root)
        self.assertFalse((self.root / "packets").exists())
        self.assertFalse((self.root / "custodian/blind_key.json").exists())
        blinding.blind(self.root)
        self.assertTrue(blinding.verify_blind(self.root)["leak_audit_passed"])
        for packet in blinding.PACKETS:
            path = self.root / "packets" / packet / "submission.json"
            data = load_json(path)
            self.assertEqual(data["work"][0], "Apply induction.")
            self.assertEqual(data["work"][1], "An observation.")
        for leak in ('{"experiment_arm_label":"C"}', "armId=B", "tokens_used_by_task=3",
                     "arm_label: A", "see .gitignore", "试验分组代号为 C", "arm%5fid%3dC"):
            changed = deepcopy(data)
            changed["work"][0] += "\n" + leak
            alter(path, json.dumps(changed).encode())
            with self.subTest(leak=leak), self.assertRaises(ValueError):
                blinding.audit_packets(self.root / "packets", [], 3)


@unittest.skipUnless(REAL_TOOLS, NEED_TOOLS)
class LeanTests(LeanReplayCases, unittest.TestCase):
    pass


@unittest.skipUnless(REAL_TOOLS, NEED_TOOLS)
class EndToEndTests(ScoringCases, unittest.TestCase):
    pass


if __name__ == "__main__":
    unittest.main()
