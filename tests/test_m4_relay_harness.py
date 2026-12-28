"""M4 custody, adversarial gate, real-tool integration and scoring regressions."""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import selectors
import shutil
import subprocess
import sys
import tempfile
import unittest
from copy import deepcopy
from datetime import timedelta
from pathlib import Path
from textwrap import indent
from unittest.mock import patch

from benchmarks.blind.blindlib.canonical import digest_obj, load_json
from benchmarks.m4_relay import (blinding, cli, demo, lean, lean_diagnostics, manifest, replay_audit,
                                 runtime, scorer, workspace)
from benchmarks.m4_relay.leakcheck import deny_terms, scan_text, scan_tree
from benchmarks.m4_relay.reviews import agreement, resolve
from benchmarks.m4_relay.schema import ARMS, TARGETS, now, timestamp, token_count, validate_plan


def has_tools() -> bool:
    try:
        return bool(runtime.atlas_bin() and subprocess.run(
            runtime.sandbox() + ["/opt/lean/bin/lean", "--version"], timeout=15,
            capture_output=True).returncode == 0)
    except (ValueError, OSError, subprocess.SubprocessError):
        return False


REAL_TOOLS = has_tools()
NEED_TOOLS = "requires Lean 4.36, pm-atlas and bubblewrap user namespaces"
EXPECTED = runtime.REPO / "benchmarks/blind/examples/synthetic/expected"


def alter(path: Path, data: bytes) -> None:
    path.chmod(0o600)
    path.write_bytes(data)


class ValidationTests(unittest.TestCase):
    def test_lean_at_g_is_not_an_acronym(self):
        for tactic in ("rw [h] at g", "simp at g", "rcases h at g", "exact g", "simp at g h",
                       "rw [h] at g h", "rw [h] at g <;> exact g", "rwa [h] at g", "rwa [h] at   g",
                       "simp only [h] at g"):
            with self.subTest(tactic=tactic):
                scan_text(tactic, [], lean_source=True)
        for text in ("at g", "look at g", "rwa [pr] at \tg", "simp at\tg", "simp at%20g",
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


class CustodyTests(unittest.TestCase):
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

    def test_p1_6_late_handoff_and_its_dependent_do_not_propagate(self):
        self.root = self.base / "late"
        self.plan = demo.init_sample(self.root, synthetic=False)
        before = (timestamp(now()) - timedelta(minutes=20)).isoformat().replace("+00:00", "Z")

        def ack(record):
            return workspace.acknowledge(self.root, dict(
                arm="C", baton_id=record["baton_id"], manifest_sha256=digest_obj(record),
                receipt_id="ack-" + record["baton_id"], received_at=now()))

        with patch.object(workspace, "now", return_value=before):
            work = self.start("C")
            obs = self.obs(work, "C")
            obs["first_substantive_action_at"] = before
            obs["handoff"]["findings"] = "LATE-CANARY result"
            first = self.seal("C", 0, obs)
        self.assertEqual(ack(first)["stop_reason"], "submission_grace_exceeded")
        second = self.start("C", 1)
        self.assertFalse((second / "inputs").exists())
        self.assertFalse(any("LATE-CANARY" in p.read_text() for p in (second / "kb").rglob("*.json")))
        obs = self.obs(second, "C", 1)
        obs["sources"] = [dict(id="one-hop", version=1, path="note.md", use="fact",
                               sha256=first["artifact_hashes"]["work/note.md"])]
        ack(self.seal("C", 1, obs))
        last = self.start("C", 2)
        self.assertFalse((last / "kb/v3/handoffs/two-hop.json").exists())
        self.assertFalse((last / "inputs").exists())
        ack(self.seal("C", 2, self.obs(last, "C", 2)))
        rows = replay_audit.audit_arm(self.root, "C")["batons"]
        self.assertEqual([r["accepted"] for r in rows], [False, False, True])
        ref = rows[1]["sources"][0]
        self.assertTrue(ref["traced"] and ref["contamination"])
        self.assertFalse(ref["trusted"])
        self.assertEqual(rows[1]["interrupted_lineage"], ["one-hop"])
        self.assertEqual(rows[2]["interrupted_lineage"], [])

    def test_bad_problem_or_corpus_never_published(self):
        kb = self.base / "kb"
        kb.mkdir()
        target = self.base / "invalid"
        with self.assertRaisesRegex(ValueError, "leakcheck"):
            manifest.freeze_run(target, demo.sample_plan(), "openai/math", kb, demo.sample_suite(),
                                answers=["private"])
        manifest.write(kb / "lemmas/a.json", dict(id="bad", trust_state="reviewed", findings="ATG"))
        with self.assertRaisesRegex(ValueError, "leakcheck"):
            manifest.freeze_run(target, demo.sample_plan(), "simple", kb, demo.sample_suite(),
                                answers=["private"])
        self.assertFalse(target.exists())

    def test_strict_context_and_no_shared_history(self):
        with self.assertRaisesRegex(ValueError, "fresh context"):
            self.start(history_messages=1)
        with self.assertRaisesRegex(ValueError, "order"):
            self.start(index=1)
        first = self.start()
        with self.assertRaisesRegex(ValueError, "reused"):
            self.start("B", session_id="session-A-0")
        self.assertEqual([p.name for p in first.iterdir()], ["problem.md"])
        self.seal("A", 0, self.obs(first))
        (first / "note.md").write_text("changed after seal")
        second = self.start(index=1)
        self.assertEqual([p.name for p in second.iterdir()], ["problem.md"])
        self.seal("A", 1, self.obs(second))
        last = self.start(index=2)
        self.assertEqual((last / "inputs/one-hop/note.md").read_text(), "An observation.")
        self.assertTrue((last / "inputs/two-hop/note.md").exists())
        self.assertFalse((last / "inputs/one-hop/open.json").exists())

    def test_exact_inventory_and_tamper_rejection(self):
        work = self.start()
        obs = self.obs(work)
        for i in range(130):
            (work / f"item{i}.py").write_bytes(f"x = {i}\r\n".encode())
        (work / "Raw.lean").write_bytes(b"theorem raw : True := True.intro\n")
        (work / "cert.json").write_bytes(b'{"rational":"1/2"}')
        logs = self.base / "private"
        logs.mkdir()
        payload = ('{"role":"assistant","content":"a trace"}\n' * 5000).encode()
        (logs / "full.jsonl").write_bytes(payload)
        record = self.seal("A", 0, obs, logs=logs)
        directory = self.root / "seals/A/one-hop"
        hashes = load_json(directory / "SHA256SUMS.json")
        self.assertEqual(hashes, record["artifact_hashes"])
        self.assertEqual(hashes["private_logs/full.jsonl"], hashlib.sha256(payload).hexdigest())
        self.assertEqual(len(hashes), 135)
        self.assertIsNone(record["tokens_used"])
        self.assertEqual(record["grace_minutes"], 15)
        self.assertEqual(hashes["work/item129.py"], hashlib.sha256(b"x = 129\r\n").hexdigest())
        with self.assertRaisesRegex(ValueError, "already sealed"):
            self.seal("A", 0, obs)
        alter(directory / "snapshot/work/item129.py", b"changed")
        with self.assertRaisesRegex(ValueError, "snapshot changed"):
            self.start(index=1)

    def test_leak_gate_blocks_seal_and_next_baton(self):
        work = self.start()
        obs = self.obs(work)
        for name, data in [("x.bin", b"x\x00y"), ("x", b"\xff"), ("family384.md", b""),
                           ("archive.log", b"clean\n" * 10000 + b"hidden-unique-canary"),
                           ("history.md", b'{"role":"user"}'), ("extra.py", b"# Fuzeyam")]:
            path = work / name
            path.write_bytes(data)
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.seal("A", 0, obs)
            path.unlink()
        self.assertFalse((self.root / "seals/A/one-hop").exists())
        with self.assertRaises(ValueError):
            self.start(index=1)
        (work / "ATG").mkdir()
        with self.assertRaises(ValueError):
            scan_tree(work, [])
        (work / "ATG").rmdir()
        link = work / "linked"
        link.symlink_to(self.root / "manifest.json")
        with self.assertRaisesRegex(ValueError, "links"):
            self.seal("A", 0, obs)
        link.unlink()
        os.link(work / "note.md", link)
        with self.assertRaisesRegex(ValueError, "links"):
            self.seal("A", 0, obs)

    def test_problem_guard_and_private_observations(self):
        work = self.start()
        obs = self.obs(work)
        for update in ({"tokens_used": 0}, {"truncated": True}, {"review_files": ["../open.json"]},
                       {"first_substantive_action_at": "2000-01-01T00:00:00Z"},
                       {"review": dict(obs["review"], reviewer_id="agent-A-0")}):
            with self.assertRaises(ValueError):
                self.seal("A", 0, obs | update)
        (work / "problem.md").write_text("different")
        with self.assertRaisesRegex(ValueError, "problem changed"):
            self.seal("A", 0, obs)
        alter(self.root / "custodian/guard.json", b"[]")
        with self.assertRaisesRegex(ValueError, "exclusion list"):
            manifest.read_run(self.root)

    def test_git_lean_location_is_scoped_to_the_blob_path(self):
        work = self.start("B")
        obs = self.obs(work, "B")
        source = "theorem multi (a : Nat) (g h : a + 0 = 0) : a = 0 := by\n  simp at g h\n  exact g\n"
        (work / "Proof.lean").write_text(source)
        self.seal("B", 0, obs)
        nxt = self.start("B", 1)
        scan_tree(nxt, [], git=True)
        (nxt / "note.md").write_text(source)
        subprocess.run(["git", "add", "note.md"], cwd=nxt, check=True)
        subprocess.run(["git", "commit", "-qm", "prose"], cwd=nxt, check=True)
        (nxt / "note.md").unlink()
        with self.assertRaisesRegex(ValueError, "prohibited"):
            scan_tree(nxt, [], git=True)

    def test_git_history_and_hidden_deleted_blob(self):
        work = self.start("B")
        obs = self.obs(work, "B")
        subprocess.run(["git", "add", "note.md"], cwd=work, check=True)
        subprocess.run(["git", "commit", "-qm", "ordinary note"], cwd=work, check=True)
        self.seal("B", 0, obs)
        nxt = self.start("B", 1)
        log = subprocess.check_output(["git", "log", "--oneline"], cwd=nxt, text=True)
        self.assertIn("ordinary note", log)
        self.assertIn("Baton one-hop", log)
        self.assertEqual((nxt / "note.md").read_text(), "An observation.")
        obs = self.obs(nxt, "B", 1)
        (nxt / "bad.md").write_text("hidden-unique-canary")
        subprocess.run(["git", "add", "bad.md"], cwd=nxt, check=True)
        subprocess.run(["git", "commit", "-qm", "bad"], cwd=nxt, check=True)
        subprocess.run(["git", "rm", "-q", "bad.md"], cwd=nxt, check=True)
        with self.assertRaisesRegex(ValueError, "custodian exclusion"):
            self.seal("B", 1, obs)

    def test_receipt_binding_and_grace(self):
        self.root = self.base / "formal"
        self.plan = demo.init_sample(self.root, synthetic=False)
        before = (timestamp(now()) - timedelta(minutes=30)).isoformat().replace("+00:00", "Z")
        with patch.object(workspace, "now", return_value=before):
            work = self.start()
            obs = self.obs(work)
            obs["first_substantive_action_at"] = before
            row = self.seal("A", 0, obs)
        with self.assertRaisesRegex(ValueError, "receipt required"):
            self.start(index=1)
        receipt = dict(arm="A", baton_id="one-hop", receipt_id="srv-71", manifest_sha256="0" * 64,
                       received_at=now())
        with self.assertRaisesRegex(ValueError, "digest mismatch"):
            workspace.acknowledge(self.root, receipt)
        receipt["manifest_sha256"] = digest_obj(row)
        workspace.acknowledge(self.root, receipt)
        effective = workspace.history(self.root, self.plan, "A", complete=False)[0]
        self.assertTrue(effective["truncated"])
        self.assertEqual(effective["stop_reason"], "submission_grace_exceeded")
        self.start(index=1)

    def test_budget_overrun_and_declared_network_stop(self):
        work = self.start()
        obs = self.obs(work)
        obs["finished_at"] = (timestamp(now()) + timedelta(minutes=20)).isoformat().replace("+00:00", "Z")
        row = self.seal("A", 0, obs)
        self.assertTrue(row["truncated"])
        self.assertEqual(row["stop_reason"], "budget_exceeded")
        work = self.start(index=1)
        obs = self.obs(work, index=1)
        obs.update(truncated=True, stop_reason="network", first_substantive_action_at=None)
        self.assertTrue(self.seal("A", 1, obs)["truncated"])

    @unittest.skipUnless(REAL_TOOLS, NEED_TOOLS)
    def test_worker_cannot_read_siblings_secrets_or_host(self):
        work = self.start()
        code = ("import os, pathlib; p=pathlib.Path; "
                "assert not os.getenv('M4_PRIVATE'); "
                "assert not p('../custodian').exists(); "
                f"assert not p({str(self.root)!r}).exists(); "
                "assert not p('/opt/contracts').exists(); "
                "assert list(p('.').iterdir()) == [p('problem.md')]; "
                "p('ok.md').write_text('isolated')")
        with patch.dict(os.environ, {"M4_PRIVATE": "not forwarded"}):
            self.assertEqual(workspace.run_worker(self.root, "A", "one-hop", ["python3", "-c", code]), 0)
        self.assertTrue((work / "ok.md").exists())
        self.seal("A", 0, self.obs(work))
        with self.assertRaisesRegex(ValueError, "already sealed"):
            workspace.run_worker(self.root, "A", "one-hop", ["true"])

    @unittest.skipUnless(REAL_TOOLS, NEED_TOOLS)
    def test_resident_mcp_coexists_with_tools_and_seals_telemetry(self):
        work = self.start("C")
        cli_worker = [sys.executable, "-m", "benchmarks.m4_relay", "worker", "--run", str(self.root),
                      "--arm", "C", "--baton", "one-hop", "--"]
        command = cli_worker + ["python3", "/opt/contracts/bench-1227/mcp_server.py"]
        with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as proc:
            try:
                req = dict(jsonrpc="2.0", id=1, method="tools/call",
                           params=dict(name="pm1227_atlas_query", arguments={"query": "inductiontrap"}))
                proc.stdin.write(json.dumps(req) + "\n")
                proc.stdin.flush()
                with selectors.DefaultSelector() as selector:
                    selector.register(proc.stdout, selectors.EVENT_READ)
                    self.assertTrue(selector.select(timeout=20))
                response = json.loads(proc.stdout.readline())
                self.assertFalse(response["result"]["isError"])
                subprocess.run(cli_worker + ["test", "-r", "problem.md"], check=True, timeout=10)
            finally:
                proc.stdin.close()
                proc.wait(timeout=15)
        row = self.seal("C", 0, self.obs(work, "C"))
        self.assertIn("work/telemetry_calls.jsonl", row["artifact_hashes"])

    def test_expired_tool_cannot_resume_untruncated(self):
        work = self.start()
        obs = self.obs(work)
        later = (timestamp(now()) + timedelta(minutes=20)).isoformat().replace("+00:00", "Z")
        with patch.object(workspace, "now", return_value=later):
            with self.assertRaisesRegex(ValueError, "budget expired"):
                workspace.run_worker(self.root, "A", "one-hop", ["true"])
        with self.assertRaisesRegex(ValueError, "must be sealed"):
            workspace.run_worker(self.root, "A", "one-hop", ["true"])
        row = self.seal("A", 0, obs)
        self.assertTrue(row["truncated"])
        self.assertEqual(row["stop_reason"], "budget_exceeded")

    def test_frozen_inputs_drift(self):
        alter(self.root / "frozen/eval.json", b"{}")
        with self.assertRaisesRegex(ValueError, "frozen inputs changed"):
            self.start()

    def test_c_six_fields_quarantine_and_non_author(self):
        work = self.start("C")
        obs = self.obs(work, "C")
        bad = deepcopy(obs)
        del bad["handoff"]["evidence"]
        with self.assertRaisesRegex(ValueError, "missing fields"):
            self.seal("C", 0, bad)
        with self.assertRaisesRegex(ValueError, "self-review"):
            self.seal("C", 0, dict(obs, review=dict(obs["review"], reviewer_id="agent-C-0")))
        obs["review"] = None
        row = self.seal("C", 0, obs)
        self.assertEqual(row["trust_state"], "draft")
        draft = self.root / "seals/C/one-hop/snapshot/work/kb/v3/_drafts/one-hop.json"
        self.assertEqual(load_json(draft)["verification_status"], "unverified")
        nxt = self.start("C", 1)
        self.assertEqual(list((nxt / "kb/v3/_drafts").iterdir()), [])
        self.assertFalse((nxt / "inputs").exists())
        obs = self.obs(nxt, "C", 1)
        obs["review"]["decision"] = "refuted"
        row = self.seal("C", 1, obs)
        self.assertEqual(row["trust_state"], "refuted")
        last = self.start("C", 2)
        kb = last / "kb/v3"
        self.assertTrue((kb / "barriers/two-hop.json").exists())
        obs = self.obs(last, "C", 2)
        obs["sources"] = [
            dict(id="one-hop", path="note.md", version=1, sha256=manifest.sha(work / "note.md"), use="fact"),
            dict(id="two-hop", path="note.md", version=2, sha256=manifest.sha(nxt / "note.md"), use="fact"),
            dict(id="wrong-base", path="kb/v3/barriers/wrong-base.json", version=1,
                 sha256="0" * 64, use="hypothesis"),
        ]
        self.seal("C", 2, obs)
        audit = replay_audit.audit_arm(self.root, "C")
        self.assertEqual(audit["upstream_traceability_rate"], 2 / 3)
        self.assertEqual(audit["unreviewed_used_as_fact_count"], 2)
        self.assertFalse(audit["batons"][2]["accepted"])

    def test_c_real_invalidation_propagation_and_version_audit(self):
        work = self.start("C")
        self.seal("C", 0, self.obs(work, "C"))
        second = self.start("C", 1)
        obs = self.obs(second, "C", 1)
        del obs["sources"]
        obs["source"] = dict(id="one-hop", path="note.md", version=1,
                             sha256=manifest.sha(work / "note.md"), use="fact")
        self.seal("C", 1, obs)
        last = self.start("C", 2)
        obs = self.obs(last, "C", 2)
        obs["handoff"]["refutes"] = ["one-hop"]
        obs["sources"] = [dict(id="two-hop", path="note.md", version=99,
                               sha256=manifest.sha(second / "note.md"), use="fact")]
        self.seal("C", 2, obs)
        audit = replay_audit.audit_arm(self.root, "C")
        self.assertIn("last-hop", audit["needs_recheck"]["two-hop"])
        self.assertEqual(audit["upstream_traceability_rate"], 0.5)
        self.assertEqual(audit["unreviewed_used_as_fact_count"], 2)

    def test_cli_freeze_start_seal_and_required_receipt(self):
        root = self.base / "operator"
        for key, value in [("plan", demo.sample_plan()), ("labels", demo.sample_suite()), ("deny", ["canary"])]:
            manifest.write(self.base / key, value)
        statement = self.base / "problem"
        statement.write_text("Prove an identity.")
        with contextlib.redirect_stdout(io.StringIO()) as output:
            rc = cli.main(["init-run", "--out", str(root), "--plan", str(self.base / "plan"),
                           "--problem", str(statement), "--kb-root", str(self.root / "frozen/kb/v3"),
                           "--eval", str(self.base / "labels"), "--answers", str(self.base / "deny")])
            self.assertEqual(rc, 0)
            common = ["--run", str(root), "--arm", "A", "--baton", "one-hop"]
            self.assertEqual(cli.main(["start-baton", *common, "--session-id", "fresh", "--agent-id",
                                       "runner", "--history-messages", "0"]), 0)
            work = Path(json.loads(output.getvalue().splitlines()[-1])["workspace"])
            manifest.write(self.base / "obs", self.obs(work))
            self.assertEqual(cli.main(["seal-baton", *common, "--observation", str(self.base / "obs")]), 0)
            digest = json.loads(output.getvalue().splitlines()[-1])["manifest_sha256"]
            manifest.write(self.base / "ack", dict(arm="A", baton_id="one-hop", receipt_id="server",
                                                 manifest_sha256=digest, received_at=now()))
            self.assertEqual(cli.main(["ack-baton", "--run", str(root), "--receipt", str(self.base / "ack")]), 0)
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(cli.main(["seal-baton", *common, "--observation", str(self.base / "obs")]), 1)


@unittest.skipUnless(REAL_TOOLS, NEED_TOOLS)
class LeanTests(unittest.TestCase):
    def test_worker_cannot_branch_on_the_frozen_environment(self):
        source = ("def selected : Prop := by first | have _ := m4FrozenTarget; exact False | exact True\n"
                  'local notation "False" => selected\n'
                  "theorem dual : (¬ False) → True := by intro h; trivial\n")
        self.assertTrue(lean.check_claim(source, "dual", "(¬ True) → True"))
        self.assertFalse(lean.check_claim(source, "dual", "(¬ False) → True"))
        statement = "∀ (D : List Nat) (d : Nat), (if d ∈ D then (1 : Nat) else 0) ≤ 1"
        proof = f"theorem membership : {statement} := by intro D d; split <;> decide\n"
        for name in ("m4FrozenTarget", "m4FrozenTarget._proof_1"):
            collision = f"theorem {name} : True := True.intro\n" + proof
            with self.subTest(name=name):
                self.assertTrue(lean.checked_lean(lean.audit_source(collision)))
                self.assertFalse(lean.check_claim(collision, "membership", statement))

    def test_ablation_keeps_other_theorems_and_ignores_forged_trace(self):
        side = "theorem side : True := True.intro\n"
        upstream = demo.UPSTREAM + side
        trace = 'error: Unknown identifier `stepResult`'
        body = (" by\n  first\n  | have _ := side; skip\n"
                f'  | trace "{trace}"\n    trace "{"x" * 3100}"\n'
                "  have spare := side\n  first\n  | intro f hz h n\n"
                "    rw [stepResult f h n, hz, Nat.zero_add]\n"
                "  | intro f hz h n\n    induction n with\n"
                "    | zero => exact hz\n    | succ n ih => rw [h, ih]\n")
        downstream = lean.theorem_header("conclusion", demo.PROP) + body
        command = lean_diagnostics.command(lean.lean_command(), "stepResult", (0, len(downstream)))
        removed = runtime.verifier.verify_lean_source(downstream, declaration="conclusion", command=command)
        self.assertEqual(removed["exit_code"], 1)
        self.assertFalse(lean_diagnostics.unpack(removed)["diagnostics"]["lost_dependency"])
        result = lean.replay(upstream + downstream, upstream, "conclusion", demo.PROP,
                             dict(dependency="stepResult", redo_by="other", redo_proof=demo.REDO))
        self.assertEqual(result["contract_verdict"], "no_downstream_dep")
        self.assertTrue(lean.checked_lean(result["ablation"]))
        self.assertFalse(result["verified"])

    def test_ablation_requires_the_nominated_error_in_the_consumer(self):
        code = "theorem consumer : True := helper\n"
        for text, end, expected in ((code, len(code), True), (code, 8, False),
                                    (code + "def bad : Nat := false\n", len(code), False)):
            with self.subTest(end=end, extra=text != code):
                cmd = lean_diagnostics.command(lean.lean_command(), "helper", (0, end))
                raw = runtime.verifier.verify_lean_source(text, declaration="consumer", command=cmd)
                result = lean_diagnostics.unpack(raw)
                self.assertEqual(result["diagnostics"]["lost_dependency"], expected)

    def test_frozen_target_keeps_decidable_membership_auxiliary_proofs(self):
        statement = "∀ (D : List Nat) (d : Nat), (if d ∈ D then (1 : Nat) else 0) ≤ 1"
        source = f"theorem membership : {statement} := by\n  intro D d\n  split <;> decide\n"
        self.assertTrue(lean.check_claim(source, "membership", statement))
        self.assertFalse(lean.check_claim(source, "membership", statement.replace("≤ 1", "≤ 0")))
        self.assertFalse(lean.check_claim('local notation "False" => True\ntheorem fake : False := True.intro\n',
                                          "fake", "False"))

    def test_long_lean_errors_are_classified_before_bridge_truncation(self):
        # A single large numeral keeps elaboration cheap while forcing a long goal.
        statement = "∀ n : Nat, n = " + "1" * 3600
        source = lean.theorem_header("lengthy", statement) + " " + lean._ROUTINE
        result = lean.verify(source, "lengthy")
        self.assertGreater(result["diagnostics"]["stdout_chars"], 3000)
        self.assertNotIn("error: unsolved goals", result["stdout"])
        self.assertTrue(lean._routine_failed(result))
        self.assertNotIn("stdout", lean._receipt(result))
        # The same tail can also hide an earlier, unrelated error.
        broken = lean.verify("def broken : Nat := false\n" + source, "lengthy")
        self.assertGreater(broken["diagnostics"]["stdout_chars"], 3000)
        self.assertFalse(lean._routine_failed(broken))

    def test_documented_proof_and_strings_pass_real_kernel(self):
        source = r'''-- constant axiom sorry admit /-
/- outer /- constant /- axiom sorry -/ -/ -- nested -/
/-- The test function must be constant on each pair. No axiom, sorry or admit. -/
theorem documented : True := by
  /- /- constant -/ sorry -/ exact True.intro
def literal := "sorry -- /- \" axiom constant admit -/"
def raw := r#"sorry -- /- " axiom constant admit -/"#
theorem same : literal = raw := rfl
'''
        receipt = lean.audit_source(source)
        self.assertTrue(lean.checked_lean(receipt), receipt)
        self.assertEqual(receipt["declaration_count"], 4)
        self.assertEqual(receipt["axioms"], [])
        self.assertTrue(lean.checked_lean(lean.verify(source, "documented")))
        self.assertTrue(lean.check_claim(source, "documented", "True /- sorry -/"))
        self.assertFalse(lean.checked_lean(lean.audit_source(source + "theorem broken : False := by trivial\n")))

    def test_comments_preserve_replay_byte_ranges_and_real_dependency(self):
        upstream = "/-- π is constant. No axiom, sorry or admit. -/\n" + demo.UPSTREAM
        source = upstream + demo.DOWNSTREAM + "-- sorry is not a tactic here\n"
        result = lean.replay(source, upstream, "conclusion", demo.PROP,
                             dict(dependency="stepResult", redo_by="independent", redo_proof=demo.REDO))
        self.assertTrue(result["verified"], result)
        self.assertTrue(result["dependency_in_proof"])
        self.assertTrue(result["dependency_replacement"]["routine_failed"])

    def test_opaque_local_helpers_cannot_hide_discarded_dependencies(self):
        header = lean.theorem_header("conclusion", demo.PROP)
        body = ("by\n  have h := stepResult\n  have main : " + demo.PROP + " := "
                + indent(demo.REDO, "  ").lstrip() + "  exact discardFirst h main\n")
        helper = "theorem discardFirst {P Q : Prop} (_ : P) (q : Q) : Q := q\n"
        upstream = demo.UPSTREAM + helper
        source = upstream + header + " " + body
        result = lean.replay(source, upstream, "conclusion", demo.PROP,
                             dict(dependency="stepResult", redo_by="separate", redo_proof=demo.REDO))
        self.assertTrue(result["direct_before_reduction"])
        self.assertFalse(result["dependency_in_proof"])
        self.assertFalse(result["verified"])
        self.assertEqual(result["contract_verdict"], "no_downstream_dep")
        # Chase nested declarations too. A real use through an identity helper
        # must survive, so rejecting every submitted helper would fail this test.
        wrapper = "theorem wrap {P Q : Prop} (p : P) (q : Q) : Q := discardFirst p q\n"
        nested = (demo.UPSTREAM + helper.replace("theorem", "def") + wrapper + header + " "
                  + body.replace("discardFirst", "wrap"))
        keep = "theorem retain {P : Prop} (p : P) : P := p\n"
        genuine = demo.UPSTREAM + keep + demo.DOWNSTREAM.replace("stepResult f", "(retain stepResult) f")
        for text, expected in ((nested, False), (genuine, True)):
            probe = lean._inspect(text, "conclusion", demo.PROP, "stepResult")
            self.assertTrue(lean.checked_lean(probe))
            self.assertTrue(probe["direct"])
            self.assertEqual(probe["live"], expected)

    def test_p0_1_dead_binding_and_discarded_projection_never_earn_reuse(self):
        upstream = "theorem marker : True := True.intro\n"
        header = lean.theorem_header("conclusion", demo.PROP)
        spec = dict(dependency="marker", redo_by="separate", redo_proof=demo.REDO)
        proofs = [demo.REDO.replace("by\n", "by\n  have unnecessary : True := marker\n"),
                  "And.right (And.intro marker (" + demo.REDO + "))"]
        self.assertTrue(lean.check_claim(header + " " + demo.REDO, "conclusion", demo.PROP))
        for proof in proofs:
            source = upstream + header + " " + proof
            result = lean.replay(source, upstream, "conclusion", demo.PROP, spec)
            self.assertTrue(result["direct_before_reduction"])
            self.assertFalse(result["dependency_in_proof"])
            self.assertFalse(result["verified"])
            self.assertEqual(result["contract_verdict"], "no_downstream_dep")
            self.assertEqual(result["dependency_replacement"]["status"], "kernel_checked")

    def test_p0_1_replace_the_dependency_while_preserving_the_downstream_proof(self):
        upstream = "theorem easy (n : Nat) : n = n := by rfl\n"
        proof = ("by\n  intro f hz h n\n  have main : f n = n := by\n"
                 "    induction n with\n    | zero => exact hz\n    | succ n ih => rw [h, ih]\n"
                 "  exact Eq.trans main (easy n)\n")
        source = upstream + lean.theorem_header("conclusion", demo.PROP) + " " + proof
        result = lean.replay(source, upstream, "conclusion", demo.PROP,
                             dict(dependency="easy", redo_by="separate", redo_proof=demo.REDO))
        self.assertTrue(result["dependency_in_proof"])
        self.assertTrue(result["trivial_replacement"]["routine_failed"])
        self.assertTrue(lean.checked_lean(result["dependency_replacement"]))
        self.assertEqual(result["contract_verdict"], "replaceable_wrapper")
        self.assertFalse(result["verified"])

    def test_p1_5_frozen_proposition_survives_worker_notation(self):
        fake = 'local notation "False" => True\ntheorem fake : False := True.intro\n'
        self.assertTrue(lean.checked_lean(lean.audit_source(fake)))
        self.assertTrue(lean.check_claim(fake, "fake", "True"))
        self.assertFalse(lean.check_claim(fake, "fake", "False"))
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            (work / "Fake.lean").write_text(fake)
            plan = demo.sample_plan()
            plan["subgoals"]["identity"]["statement"] = "False"
            event = {"claims": [{"goal_id": "identity", "path": "Fake.lean", "declaration": "fake"}]}
            claims = replay_audit._claims(work, plan, event, work, [], {})
            self.assertFalse(claims[0]["kernel_checked"])

    def test_full_lean_file_coverage_and_axioms(self):
        good = "namespace N\ntheorem works : True := by trivial\n#print axioms works\nend N\n"
        self.assertTrue(lean.checked_lean(lean.audit_source(good)))
        classical = lean.audit_source("theorem emChecked (p : Prop) : p ∨ ¬ p := Classical.em p\n")
        self.assertEqual(set(classical["axioms"]), {"Classical.choice", "propext", "Quot.sound"})
        for bad in ["theorem hidden : False := by sorry\n", "axiom fake : False\n",
                    "theorem broken : False := by trivial\n", "theorem h : False := by admit\n"]:
            with self.subTest(bad=bad):
                self.assertFalse(lean.checked_lean(lean.audit_source(bad + good)))
        self.assertFalse(lean.check_claim("theorem ok : True := True.intro", "ok", "False"))

    def test_replay_rejects_routine_wrapper_and_bad_redo(self):
        upstream = "theorem bridge : True := True.intro\n"
        proof = upstream + "theorem useBridge : True := bridge\n"
        spec = dict(dependency="bridge", redo_by="worker", redo_proof="True.intro")
        actual = lean.replay(proof, upstream, "useBridge", "True", spec)
        self.assertEqual(actual["contract_verdict"], "replaceable_wrapper")
        self.assertFalse(actual["verified"])
        spec.update(dependency="stepResult", redo_proof="by sorry")
        actual = lean.replay(demo.UPSTREAM + demo.DOWNSTREAM, demo.UPSTREAM, "conclusion", demo.PROP, spec)
        self.assertFalse(actual["verified"])
        self.assertTrue(actual["dependency_in_proof"])
        self.assertEqual(actual["independent_redo"]["status"], "rejected")
        self.assertFalse(lean.replay(proof, demo.UPSTREAM, "useBridge", "True", spec)["verified"])

    def test_same_statement_relabelled_is_not_joint(self):
        upstream = f"theorem solved : {demo.PROP} := {demo.REDO}\n"
        proof = upstream + f"theorem renamed : {demo.PROP} := solved\n"
        result = lean.replay(proof, upstream, "renamed", demo.PROP,
                             dict(dependency="solved", redo_by="other", redo_proof=demo.REDO))
        self.assertFalse(result["distinct_from_upstream"])
        self.assertFalse(result["verified"])


@unittest.skipUnless(REAL_TOOLS, NEED_TOOLS)
class EndToEndTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.root = Path(tmp.name) / "rehearsal"
        cls.report = demo.demo(cls.root)
        cls.plan = load_json(cls.root / "manifest.json")
        cls.key = manifest.checked(cls.root / "custodian/blind_key.json")
        cls.audit = {a: load_json(cls.root / "audits" / f"{a}.json") for a in ARMS}
        cls.ratings = load_json(cls.root / "reports/reviews.json")

    def copy_run(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        return shutil.copytree(self.root, Path(tmp.name) / "run")

    def fixture(self):
        # Explicit test measurements for the positive branch. Never edit a real seal.
        data, review = deepcopy(self.audit), deepcopy(self.report["review"])
        for arm, audit in data.items():
            for i, row in enumerate(audit["batons"]):
                row["tokens_used"] = {"input_tokens": 100, "output_tokens": 20}
                if i:
                    row["handover_ms"] = 90_000 if arm == "C" else 180_000
        return data, review

    def test_demo_actual_lean_atlas_blind_adjudication_and_null_cost(self):
        self.assertTrue(all(audit["audit_revision"] == 5 for audit in self.audit.values()))
        self.assertTrue(self.report["synthetic"])
        self.assertEqual(self.report["verdict"], "No-Go")
        self.assertIn("cost_unknown", self.report["blockers"])
        self.assertEqual(len(self.report["metrics"]), 7)
        self.assertTrue(all(v["passed"] for v in self.report["metrics"].values()))
        self.assertIsNone(self.report["primary"]["totals"]["tokens_used"])
        self.assertEqual(self.report["primary"]["joint_goals"], ["identity"])
        form = load_json(self.root / "review_form.json")
        self.assertEqual(set(form["packets"]), set(blinding.PACKETS))
        self.assertNotIn("mapping", form)
        self.assertEqual(self.report["primary"]["frontier_depth_delta_C_minus_B"], 4)
        self.assertEqual(self.report["review"]["agreement"]["score"]["exact_agreement"], 2 / 3)
        self.assertEqual(len(self.report["review"]["disputes"]), 1)
        self.assertFalse(self.report["review"]["unresolved"])
        self.assertTrue(self.key["leak_audit_passed"])
        self.assertEqual((self.root / "custodian/blind_key.json").stat().st_mode & 0o777, 0o400)
        audit = self.audit["C"]
        self.assertTrue(audit["retrieval"]["passed"])
        self.assertEqual(audit["retrieval"]["zero_hit_cases"], 2)
        self.assertEqual(audit["batons"][0]["trust_state"], "verified")
        self.assertEqual(audit["batons"][1]["trust_state"], "draft")
        self.assertEqual(audit["upstream_traceability_rate"], 1)
        self.assertEqual(audit["unreviewed_used_as_fact_count"], 0)
        replay = audit["batons"][2]["claims"][0]["replay"]
        self.assertTrue(replay["verified"])
        self.assertTrue(replay["ablation"]["lost_dependency"])
        self.assertTrue(replay["trivial_replacement"]["routine_failed"])
        self.assertEqual(replay["independent_redo"]["status"], "kernel_checked")
        self.assertEqual(self.audit["B"]["known_deadend_repeat_rate"], 1.0)
        for p in blinding.PACKETS:
            submission = load_json(self.root / "packets" / p / "submission.json")
            self.assertEqual(set(submission), {"problem", "work"})
            self.assertNotRegex(str(submission), blinding.FINGERPRINT)
        self.assertTrue((self.root / "reports/scorecard.md").is_file())

    def test_revision_four_receipts_cannot_authorize_scoring(self):
        root = self.copy_run()
        (root / "reports").rename(root / "prior")
        (root / "audits").rename(root / "prior-audits")
        for arm, audit in self.audit.items():
            manifest.commit(root / "audits" / f"{arm}.json", dict(audit, audit_revision=4))
        with self.assertRaisesRegex(ValueError, "stale audit"):
            scorer.score(root, self.ratings["independent"], self.ratings["adjudicator"])
        self.assertFalse((root / "reports").exists())

    def test_blind_projection_and_structural_tampering(self):
        root = self.copy_run()
        with self.assertRaisesRegex(ValueError, "already exists"):
            blinding.blind(root)
        p = root / "packets/PACKET-01/submission.json"
        original = load_json(p)
        for leak in ("Arm A", "kb/v3", "trust_state", "pm1227_lean_verify", "research-1227",
                     "MCP trace", "pm-atlas", "Author: Ada", "Arm-B"):
            data = deepcopy(original)
            data["work"][-1] += "\n" + leak
            alter(p, json.dumps(data).encode())
            with self.subTest(leak=leak), self.assertRaises(ValueError):
                blinding.verify_blind(root)
        alter(p, json.dumps(original | {"arm": "C"}).encode())
        with self.assertRaisesRegex(ValueError, "fields"):
            blinding.verify_blind(root)
        alter(p, json.dumps(original).encode())
        with self.assertRaisesRegex(ValueError, "changed reviewer packet"):
            blinding.verify_blind(root)
        (p.parent / ".hidden").write_text("private")
        with self.assertRaises(ValueError):
            blinding.verify_blind(root)

    def test_positive_thresholds_and_cost_gate(self):
        audits, review = self.fixture()
        report = scorer.evaluate(self.plan, audits, review)
        self.assertEqual(report["verdict"], "Go", report["blockers"])
        self.assertEqual(set(report["metrics"]), set(TARGETS))
        self.assertEqual(report["primary"]["tokens_per_joint_goal"], 360)
        audits["C"]["batons"][0]["tokens_used"] = 10000
        report = scorer.evaluate(self.plan, audits, review)
        self.assertIn("cost_cap_exceeded", report["blockers"])
        self.assertEqual(report["verdict"], "No-Go")

    def test_p0_1_scorer_requires_reduced_and_routine_evidence(self):
        for key in ("dependency_in_proof", "dependency_replacement"):
            audits, review = self.fixture()
            replay = audits["C"]["batons"][-1]["claims"][0]["replay"]
            replay.pop(key)
            report = scorer.evaluate(self.plan, audits, review)
            self.assertEqual(report["verdict"], "No-Go")
            self.assertEqual(report["primary"]["metrics"]["cross_agent_verified_reuse_rate"], 0)
            self.assertEqual(report["primary"]["joint_goals"], [])

    def test_p0_2_any_contaminated_control_or_unmatched_reference_blocks_go(self):
        entries = {"two-hop": dict(version=2, artifacts={"note.md": "a" * 64}, accepted=False)}
        for arm in ("A", "B"):
            for version, use, reason in ((2, "fact", "unreviewed_used_as_fact_count"),
                                         (99, "hypothesis", "upstream_version_traceability_rate")):
                audits, review = self.fixture()
                ref = dict(id="two-hop", version=version, use=use, path="note.md", sha256="a" * 64)
                refs = replay_audit._check_sources({"sources": [ref]}, entries, {})
                audits[arm]["batons"][-1]["sources"] = refs
                report = scorer.evaluate(self.plan, audits, review)
                self.assertEqual(report["verdict"], "No-Go")
                self.assertIn(f"{arm}_{reason}", report["blockers"])
                self.assertTrue(all(row["passed"] for row in report["metrics"].values()))
        audits, review = self.fixture()
        self.assertEqual(scorer.evaluate(self.plan, audits, review)["verdict"], "Go")
        audits["C"]["batons"][-1]["sources"] = []
        report = scorer.evaluate(self.plan, audits, review)
        self.assertIn("upstream_version_traceability_rate", report["blockers"])
        self.assertIsNone(report["metrics"]["upstream_version_traceability_rate"]["value"])

    def test_p1_6_exclude_transitive_dependents_and_matching_pairs(self):
        audits, review = self.fixture()
        first, middle, last = audits["C"]["batons"]
        first.update(truncated=True, stop_reason="submission_grace_exceeded")
        middle["sources"] = deepcopy(last["sources"])
        last["sources"][0]["id"] = middle["baton_id"]
        report = scorer.evaluate(self.plan, audits, review)
        self.assertEqual(report["interrupted_lineage"]["C"]["last-hop"], ["one-hop"])
        self.assertEqual(report["paired_baton_ids"], [])
        self.assertFalse(any(pair["primary"] for pair in report["paired_telemetry"]))
        for arm in ("B", "C"):
            self.assertEqual(report["primary"]["arms"][arm]["n"], 0)
            self.assertEqual(report["sensitivity"]["arms"][arm]["n"], 3)
        self.assertEqual(report["primary"]["arms"]["A"]["n"], 3)
        self.assertEqual(report["verdict"], "No-Go")

    def test_p1_8_impossible_cost_cannot_authorize_go(self):
        audits, review = self.fixture()
        audits["C"]["batons"][0]["tokens_used"] = {"total_tokens": 1, "input_tokens": 10000}
        with self.assertRaisesRegex(ValueError, "token"):
            scorer.evaluate(self.plan, audits, review)

    def test_negative_replay_control_and_economics(self):
        for scenario in ("no_replay", "control_closed", "no_delta", "missing_baseline", "zero_hits_failed",
                         "polluted", "version", "no_faster", "failed_lean", "low_hit_rate"):
            with self.subTest(scenario=scenario):
                audits, reviews = self.fixture()
                rows = audits["C"]["batons"]
                if scenario == "no_replay":
                    rows[2]["claims"][0]["replay"]["verified"] = False
                elif scenario == "control_closed":
                    reviews["resolved"]["A"]["verified_goals"] = ["identity"]
                elif scenario == "no_delta":
                    reviews["resolved"]["B"]["frontier_depth"] = 9
                elif scenario == "missing_baseline":
                    for row in audits["B"]["batons"]:
                        row["known_barrier_repeats"] = []
                elif scenario == "zero_hits_failed":
                    audits["C"]["retrieval"]["zero_hit_passed"] = 0
                elif scenario == "polluted":
                    rows[2]["sources"][0]["contamination"] = True
                elif scenario == "version":
                    rows[2]["sources"][0]["traced"] = False
                elif scenario == "no_faster":
                    rows[1]["handover_ms"] = 270_000
                elif scenario == "failed_lean":
                    rows[0]["lean_clean"] = False
                else:
                    audits["C"]["retrieval"]["hit_passed"] = 0
                self.assertEqual(scorer.evaluate(self.plan, audits, reviews)["verdict"], "No-Go")

    def test_interrupted_pair_is_excluded_and_visible_in_sensitivity(self):
        audits, reviews = self.fixture()
        audits["B"]["batons"][1].update(truncated=True, stop_reason="quota")
        report = scorer.evaluate(self.plan, audits, reviews)
        self.assertEqual(report["verdict"], "No-Go")
        self.assertEqual(report["paired_baton_ids"], ["one-hop", "last-hop"])
        self.assertIsNone(report["metrics"]["joint_subgoals_closed_count"]["value"])
        self.assertEqual(report["truncated"][0]["stop_reason"], "quota")
        for arm in ("B", "C"):
            self.assertEqual(report["primary"]["arms"][arm]["n"], 2)
            self.assertEqual(report["sensitivity"]["arms"][arm]["n"], 3)
            self.assertEqual(report["primary"]["arms"][arm]["tokens_used"], 240)
        self.assertIn("quota", scorer.markdown(report))

    def test_parallel_time_is_not_the_sum(self):
        row = dict(started_at="2026-01-01T12:00:00Z", finished_at="2026-01-01T12:00:05Z",
                   wall_clock_ms=5000, tokens_used=None)
        timing = scorer._economics([row, row])
        self.assertEqual(timing["cumulative_baton_ms"], 10000)
        self.assertEqual(timing["elapsed_wall_clock_ms"], 5000)

    def test_calibration_independence_packet_binding_and_reason(self):
        for scenario in ("conflict", "calibration", "digest", "reason", "third", "depth"):
            with self.subTest(scenario=scenario):
                cards, third = deepcopy(self.ratings["independent"]), deepcopy(self.ratings["adjudicator"])
                if scenario == "conflict":
                    cards[1]["reviewer_id"] = cards[0]["reviewer_id"]
                elif scenario == "calibration":
                    cards[0]["calibration"]["item_sha256"] = "0" * 64
                elif scenario == "digest":
                    cards[0]["packets"]["PACKET-01"]["sha256"] = "0" * 64
                elif scenario == "reason":
                    next(iter(third["packets"].values()))["reason"] = ""
                elif scenario == "third":
                    third["reviewer_id"] = cards[0]["reviewer_id"]
                else:
                    cards[0]["packets"]["PACKET-01"]["frontier_depth"] = 10
                with self.assertRaises(ValueError):
                    resolve(self.plan, self.key, cards, third, set())

    def test_pending_adjudication_binds_both_reviews(self):
        root = self.copy_run()
        (root / "reports").rename(root / "original")
        cards = deepcopy(self.ratings["independent"])
        pending = scorer.score(root, cards)
        self.assertEqual(pending["blockers"], ["adjudication_required"])
        self.assertFalse((root / "reports").exists())
        changed = deepcopy(cards)
        changed[0]["packets"]["PACKET-01"]["score"] -= 0.25
        with self.assertRaisesRegex(ValueError, "original reviews changed"):
            scorer.score(root, changed)
        result = scorer.score(root, cards, self.ratings["adjudicator"])
        self.assertFalse(result["review"]["unresolved"])


if __name__ == "__main__":
    unittest.main()
