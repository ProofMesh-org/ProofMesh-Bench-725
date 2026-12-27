"""V3 交接、重放和常驻服务的失败路径回归。"""

import hashlib
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "contracts/bench-1227"))

import verifier
from atlas_client import ResidentAtlasClient, detect_pm_atlas_bin
from handoff import handoff_from_dict
from mcp_server import Research1227App, TOOL_SPECS


def sample(**kwargs):
    return dict({"goal": "g", "findings": "f", "barriers": "b", "evidence": ["e"],
                 "assumptions": [], "next_steps": ["s"]}, **kwargs)


class ReplayTests(unittest.TestCase):
    def test_placeholder_and_command_priority(self):
        with patch.dict(os.environ, {"PM_LEAN_BIN": "bin with spaces", "LEAN_COMMAND": ""}):
            self.assertEqual(verifier.detect_lean_command(), ["bin with spaces", "--stdin"])
            os.environ["LEAN_COMMAND"] = "lake env lean --stdin"
            self.assertEqual(verifier.detect_lean_command(), ["lake", "env", "lean", "--stdin"])
        src = "theorem demo : True := sorryAx _ true"
        self.assertEqual(verifier.verify_lean_source(src, declaration="demo")["status"], "rejected")
        self.assertEqual(verifier.three_way_replay(src, "", declaration="demo")["verdict"], "compile_failed")

    def test_failed_run_is_not_evidence(self):
        consumer = "theorem demo : True := helper"
        for result in ({"status": "unverified", "reason": "timeout"},
                       {"status": "rejected", "exit_code": 1, "stderr": "no toolchain"},
                       {"status": "rejected", "exit_code": 1, "stdout": "<stdin>:1:0: error: syntax"}):
            with patch.object(verifier, "verify_lean_source", side_effect=[{"status": "kernel_checked"}, result]):
                replay = verifier.three_way_replay("theorem helper : True := trivial\n" + consumer,
                                                   consumer, declaration="demo")
                self.assertEqual(replay["verdict"], "unverified")

    @unittest.skipUnless(shutil.which(verifier.detect_lean_command()[0]), "Lean unavailable")
    def test_real_lean_unrelated_command_and_invalid_replacement(self):
        helper = "theorem helper (a b : Nat) : a * b = b * a := Nat.mul_comm a b\n"
        for command in ("attribute [local simp] helper", "#check\n  helper"):
            removed = command + "\ntheorem demo : True := True.intro"
            replay = verifier.three_way_replay(helper + removed, removed, declaration="demo")
            self.assertEqual(replay["verdict"], "unverified")
        consumer = "theorem demo : 2 * 3 = 3 * 2 := helper 2 3"
        replay = verifier.three_way_replay(helper + consumer, consumer, "bad syntax", declaration="demo")
        self.assertEqual(replay["dependency"], "helper")
        self.assertEqual(replay["verdict"], "unverified")


class Sandbox(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        self.log = self.root / "calls.jsonl"


class HandoffTests(Sandbox):
    def test_pinned_paths_modules_and_artifact_bytes(self):
        pinned = json.loads((ROOT / "kb/snapshots/openai-math.json").read_text())
        sources = ["ATG", "front2.tensor_sandbox", "openai-math-effective-abc",
                   *[f"Family {i}" for i in range(382, 387)]]
        for item in pinned["files"]:
            sources.extend(["openai/math/" + item["path"],
                            item["path"][5:-5].replace("/", ".")])
        for source in sources:
            with self.subTest(source=source), self.assertRaises(ValueError):
                handoff_from_dict(sample(evidence=[source]))
        path = self.root / "demo.lean"
        path.write_bytes(b" " * 65524 + "import OAI.NumberTheory.«ABC».Main".encode())
        h = handoff_from_dict(sample(artifact_paths=[path.name]))
        with self.assertRaises(ValueError):
            h.save_to_kb_v3(self.root, "bad")
        self.assertFalse((self.root / "handoffs").exists())

    def test_hash_paths_links_and_tampering(self):
        path = self.root / "a"
        path.write_bytes(b"abc")
        for name in ("../a", "x/../a", str(path), "C:/a", "x\\..\\a", "./a"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                handoff_from_dict(sample(artifact_hashes={name: "a" * 64}))
        h = handoff_from_dict(sample(artifact_paths=["a"]))
        self.assertEqual(h.compute_artifact_hashes(self.root)["a"], hashlib.sha256(b"abc").hexdigest())
        path.write_bytes(b"changed")
        with self.assertRaises(ValueError):
            h.compute_artifact_hashes(self.root)
        (self.root / "link").symlink_to(path)
        (self.root / "dir").symlink_to(self.root, target_is_directory=True)
        for name in ("link", "dir/a"):
            with self.assertRaises(ValueError):
                handoff_from_dict(sample(artifact_paths=[name])).compute_artifact_hashes(self.root)

    def test_metrics_and_parent_dag(self):
        self.assertIsNone(handoff_from_dict(sample()).to_dict()["tokens_used_by_task"])
        for tokens in (False, True, -1, 0, 1.0, "10", 2**63):
            with self.assertRaises(ValueError):
                handoff_from_dict(sample(tokens_used_by_task=tokens))
        child = handoff_from_dict(sample(parent_ids=["parent"], conditionality="unconditional"))
        with self.assertRaises(ValueError):
            child.save_to_kb_v3(self.root, "child")
        for cond, status in (("conditional", "verified"), ("refuted", "verified"),
                             ("counterexample", "verified"), ("unconditional", "unverified"),
                             ("unconditional", "verified")):
            parent = handoff_from_dict(sample(conditionality=cond, verification_status=status))
            parent.save_to_kb_v3(self.root, "parent")
            if cond == "unconditional" and status == "verified":
                child.save_to_kb_v3(self.root, "child")
            else:
                with self.assertRaises(ValueError):
                    child.save_to_kb_v3(self.root, "child")
        with self.assertRaises(ValueError):
            handoff_from_dict(sample(parent_ids=["child"])).save_to_kb_v3(self.root, "parent")
        with self.assertRaises(ValueError):
            child.to_dict(entry_id="parent")


class ServiceTests(Sandbox):
    def test_all_tools_record_one_full_event_per_exception(self):
        app = Research1227App(telemetry_path=self.log)
        names = [spec["name"] for spec in TOOL_SPECS]
        message = "internal\n" + "字" * 900
        def invoke(index):
            name = names[index % len(names)]
            result = app.call_tool(name, {"challenge_id": str(index), "artifact_path": "src.lean"})
            self.assertTrue(result["isError"])
            if name == "pm1227_atlas_query":
                self.assertEqual(json.loads(result["content"][0]["text"])["retrieval_status"], "query_failed")

        with patch.object(app, "_dispatch", side_effect=RuntimeError(message)), ThreadPoolExecutor(4) as pool:
            list(pool.map(invoke, range(140)))
        rows = [json.loads(line) for line in self.log.read_text().splitlines()]
        self.assertEqual(len(rows), 140)
        self.assertEqual({row["challenge_id"] for row in rows}, {str(i) for i in range(140)})
        self.assertEqual({row["tool"] for row in rows}, set(names))
        for row in rows:
            self.assertEqual(row["artifact_path"], "src.lean")
            self.assertEqual(row["error_category"], "RuntimeError")
            self.assertEqual(row["error_message"], message)
            self.assertEqual(row["retrieval_status"], "query_failed" if row["tool"] == names[0] else None)

    def test_four_states_filters_and_contradictions(self):
        mock = Mock()
        app = Research1227App(telemetry_path=self.log, atlas_client=mock)
        filters = dict(kind="lemma", conditionality="conditional", slot="abc", tag="t", assumption="H",
                       primitive_only=True, unconditional_only=True, include_barriers=False, limit=17)
        for status, hits, ok in [("direct_hit", [{"doc_id": "a"}], True), ("kb_empty", [], True),
                                 ("zero_direct_hits", [], True), ("zero_direct_hits", [], False),
                                 ("bogus", [], True), ("direct_hit", [], True)]:
            mock.query.return_value = dict(retrieval_status=status, hits=hits, ok=ok)
            res = app.call_tool("pm1227_atlas_query", dict(query="term", **filters))
            mock.query.assert_called_with("term", **filters)
            expected = status if ok and status != "bogus" and (status != "direct_hit" or hits) else "query_failed"
            self.assertEqual(json.loads(res["content"][0]["text"])["retrieval_status"], expected)
            self.assertEqual(json.loads(self.log.read_text().splitlines()[-1])["retrieval_status"], expected)
            self.assertEqual(res["isError"], expected == "query_failed")

    def test_submission_checks_before_writes_and_binds_same_bytes(self):
        pm = Mock()
        pm.submit_delivery.return_value = {"delivery_id": "example"}
        kb = self.root / "kb"
        app = Research1227App(pm_client=pm, kb_v3_root=kb, artifact_root=self.root, telemetry_path=self.log)
        args = dict(entry_id="proof", project_id="project", work_id="work", work_version=1,
                    lease_epoch=1, request_id="r", handoff=sample(artifact_paths=["proof.lean"]))
        path = self.root / "proof.lean"
        path.write_text("import OAI.NumberTheory.ExtendedRiemannHypothesis.Main")
        self.assertTrue(app.call_tool("pm1227_pm_submit_handoff", args)["isError"])
        pm.prepare_delivery.assert_not_called()
        self.assertFalse(kb.exists())
        path.write_text("theorem example_proof : True := trivial")
        self.assertFalse(app.call_tool("pm1227_pm_submit_handoff", args)["isError"])
        body = pm.prepare_delivery.call_args.kwargs["content_text"]
        self.assertEqual((kb / "handoffs/proof.json").read_text(), body)
        self.assertEqual(json.loads(body)["artifact_hashes"]["proof.lean"], hashlib.sha256(path.read_bytes()).hexdigest())

    def test_client_timeout_eof_and_unavailable(self):
        with ResidentAtlasClient(atlas_bin=self.root / "missing") as missing:
            self.assertEqual(missing.query("x")["retrieval_status"], "query_failed")
        with ResidentAtlasClient(atlas_bin=sys.executable, timeout=0.25) as client:
            for cmd in ([sys.executable, "-c", "import sys; sys.stdin.read()"],
                        [sys.executable, "-c", "pass"], [str(self.root / "missing")]):
                with patch.object(client, "_build_cmd", return_value=cmd):
                    result = client.query("x")
                    self.assertFalse(result["ok"])
                    self.assertEqual(result["retrieval_status"], "query_failed")

    def test_oversized_stdio_http_and_connection_limit(self):
        binary = detect_pm_atlas_bin()
        cmd = [binary, "serve", "--no-ledger"]
        result = subprocess.run([*cmd, "--stdio"], input=b" " * (8 * 1024**2) + b"\n",
                                capture_output=True, timeout=15, check=True)
        self.assertEqual(json.loads(result.stdout)["retrieval_status"], "query_failed")
        with subprocess.Popen([*cmd, "--http", "127.0.0.1:0"], stderr=subprocess.PIPE) as proc:
            try:
                port = int(proc.stderr.readline().rsplit(b":", 1)[1])
                def connect():
                    return socket.create_connection(("127.0.0.1", port), timeout=3)
                with connect() as sock:
                    sock.sendall(b"POST /query HTTP/1.1\r\nContent-Length: 8388609\r\n\r\n")
                    self.assertIn(b"413", sock.recv(128))
                sockets = []
                try:
                    for _ in range(32):
                        sockets.append(connect())
                    with connect() as busy:
                        self.assertIn(b"503", busy.recv(128))
                    sockets[0].sendall(b"GET /health HTTP/1.1\r\n\r\n")
                    self.assertIn(b"200", sockets[0].recv(128))
                finally:
                    for sock in sockets:
                        sock.close()
            finally:
                proc.kill()
