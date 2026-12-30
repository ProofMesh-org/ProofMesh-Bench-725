"""Baton isolation, receipts, resource limits and audit propagation."""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import selectors
import subprocess
import sys
import unittest
from copy import deepcopy
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from benchmarks.blind.blindlib.canonical import digest_obj, load_json
from benchmarks.m4_relay import cli, demo, manifest, replay_audit, workspace
from benchmarks.m4_relay.leakcheck import scan_tree
from benchmarks.m4_relay.schema import now, timestamp

from _m4_relay_fixtures import NEED_TOOLS, REAL_TOOLS, alter


class BatonCustodyCases:
    def test_frozen_goal_cannot_be_replaced_by_a_handoff_type(self):
        obs = demo.sample_observation("C", 2, now())
        obs["claims"] = [dict(path="Result.lean", declaration="conclusion", goal_id="identity")]
        validated = workspace.validate_observation(obs, "C", "alice", self.plan)
        self.assertEqual(validated["handoff"]["target_statement"], demo.PROP)
        obs["handoff"]["target_statement"] = "True"
        with self.assertRaisesRegex(ValueError, "target_statement conflicts"):
            workspace.validate_observation(obs, "C", "alice", self.plan)

    @unittest.skipUnless(REAL_TOOLS, NEED_TOOLS)
    def test_seal_checks_the_frozen_lean_type(self):
        for i, target in enumerate(("∀ n : Nat, n = 0", "(0 : Nat) = 0", None)):
            with self.subTest(target=target):
                self.root = self.base / f"binding-{i}"
                self.plan = demo.init_sample(self.root)
                work = self.start("C")
                obs = self.obs(work, "C")
                (work / "Step.lean").write_bytes(b"theorem fixedZero : (0 : Nat) = 0 := rfl")
                obs["review_files"].append("Step.lean")
                obs["review"].update(lean_path="Step.lean", declaration="fixedZero")
                obs["handoff"].pop("target_statement", None)
                if target:
                    obs["handoff"]["target_statement"] = target
                if i == 0:
                    with self.assertRaisesRegex(ValueError, "target_type_mismatch"):
                        self.seal("C", 0, obs)
                    self.assertFalse(workspace.seal_dir(self.root, "C", "one-hop").exists())
                else:
                    result = self.seal("C", 0, obs)
                    self.assertEqual(result["trust_state"], "verified" if target else "reviewed")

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
