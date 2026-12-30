"""Live relay delivery, recovery, retries and draft ownership."""

from __future__ import annotations

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from handoff import handoff_from_dict
from scripts import run_real_host_relay_e2e as relay

from _real_host_delivery import BAD_PROOF, BAD_STATEMENT, SPOOF


class LiveRelayCases:
    def test_four_agent_dual_bench_relay(self):
        self.assertEqual(
            relay.exercise(),
            {
                "works": 9,
                "deliveries": 10,
                "sources": 11,
                "cross_bench": 5,
                "artifacts": 18,
                "knowledge": 9,
                "drafts": 1,
            },
        )

    def test_failed_l1_never_reaches_unconditional_search(self):
        with (
            relay.live_stack() as stack,
            relay.Agent("agent-d", stack.actor_env("agent-d")) as author,
            relay.Agent("agent-c", stack.actor_env("agent-c")) as reviewer,
        ):
            spec = {"frozen_statement": BAD_STATEMENT, "imports": ["Init"], "allowed_imports": ["Init"]}
            author.create("badleaf", bench=relay.LEAN, spec=spec)
            receipt = author.submit(
                author.claim("badleaf"),
                "badleaf",
                BAD_STATEMENT,
                delivery_kind="leaf_proof",
                proof_body=BAD_PROOF,
                conditionality="unconditional",
                evidence_level="formal",
            )
            source = relay.lean_source(BAD_STATEMENT, BAD_PROOF)
            relay.trusted_receipt(stack, reviewer.delivery(receipt), source, expected_outcome="failed")
            remote = reviewer.delivery(receipt)
            self.assertEqual(remote["verification_status"], "unverified")
            independent = reviewer.rpc(
                "tools/call", {"name": "pm1227_lean_verify", "arguments": {"source": source, "declaration": "harmless"}}
            )
            self.assertTrue(independent["isError"])
            self.assertEqual(json.loads(independent["content"][0]["text"])["status"], "rejected")
            doc = reviewer.review(remote, "Review the failure record only.", lean=SPOOF)
            self.assertNotIn("lean_receipt", doc["review"])
            self.assertEqual(doc["verification_status"], "reviewed")
            knowledge = stack.admin.get_knowledge(relay.PROJECT, "badleaf")
            for item in (doc, knowledge["metadata"], json.loads(knowledge["content"]), reviewer.hit("badleaf")):
                self.assertEqual(item["trust_state"], "reviewed")
            self.assertIsNone(reviewer.hit("badleaf", unconditional_only=True))
            self.assertEqual(reviewer.delivery(receipt)["verification_status"], "unverified")

    def test_review_preflight_and_durable_knowledge_recovery(self):
        with (
            relay.live_stack() as stack,
            relay.Agent("agent-a", stack.actor_env("agent-a")) as author,
            relay.Agent("agent-c", stack.actor_env("agent-c")) as reviewer,
        ):
            author.create("longtag")
            receipt = author.submit(author.claim("longtag"), "longtag", "invalid tag", tags=["界" * 43])
            pending = reviewer.delivery(receipt)
            error = reviewer.review(pending, "must stay pending", error="invalid_project_request")
            self.assertIn("tag", error["message"])
            reviewer.call(
                "pm_review",
                **relay.pointer(pending),
                entry_id="longtag",
                decision="needs_revision",
                note="please clarify",
                reviewer_id="agent-c",
                author_id="agent-a",
                statement_false="false",
                error="ValueError",
            )
            self.assertEqual(reviewer.delivery(receipt)["review_status"], "pending")
            self.assertTrue((stack.kb / "_drafts/longtag.json").is_file())
            self.assertFalse(relay.knowledge_ids(stack))
            self.assertFalse((stack.kb / "barriers/longtag.json").exists())

            author.create("sync")
            args = author.submission(author.claim("sync"), "sync", "retry publication")
            sent = author.call("pm_submit_handoff", **args)
            remote = reviewer.delivery(sent["receipt"])
            with (
                relay.lose_ack(stack, "/knowledge", before_forward=True) as (url, unavailable),
                relay.Agent("agent-c", dict(stack.actor_env("agent-c"), PM_BASE_URL=url)) as unavailable_client,
            ):
                unavailable_client.review(remote, "publish", error="bridge_error")
            promoted = stack.kb / "handoffs/sync.json"
            self.assertEqual(reviewer.delivery(sent["receipt"])["review_status"], "accepted")
            self.assertIn(promoted, unavailable["files"])
            self.assertFalse(relay.knowledge_ids(stack))
            self.assertFalse(Path(sent["draft_path"]).exists())
            before = promoted.read_bytes()
            with (
                relay.lose_ack(stack, "/knowledge") as (url, lost),
                relay.Agent("agent-c", dict(stack.actor_env("agent-c"), PM_BASE_URL=url)) as interrupted,
            ):
                interrupted.review(remote, "publish", error="bridge_error")
            self.assertEqual(unavailable["payload"], lost["payload"])
            self.assertEqual(relay.knowledge_ids(stack), {"sync"})
            reviewer.review(remote, "different review", error="ValueError")
            reviewer.review(dict(remote, version=2), "publish", error="ValueError")
            reviewer.review(pending, "publish", entry="sync", error="ValueError")
            # A new process must recover from disk even if Host committed the lost POST.
            with relay.Agent("agent-c", stack.actor_env("agent-c")) as restart:
                reply = restart.call(
                    "pm_review",
                    **relay.pointer(remote),
                    entry_id="sync",
                    decision="accepted",
                    note="publish",
                    author_id="agent-a",
                    reviewer_id="agent-c",
                    sync_knowledge=True,
                    refresh_atlas=True,
                )
                self.assertEqual(reply["knowledge_receipt"], lost["receipt"])
                self.assertEqual(restart.hit("sync")["trust_state"], "reviewed")
            self.assertEqual(relay.knowledge_ids(stack), {"sync"})
            events = reviewer.work("sync")["events"]
            self.assertEqual(sum(e["event_kind"] == "delivery.accepted" for e in events), 1)
            self.assertIsNone(author.call("pm_submit_handoff", **args)["draft_path"])
            self.assertEqual(before, promoted.read_bytes())
            self.assertFalse(Path(sent["draft_path"]).exists())

    def test_concurrent_first_send_with_a_lost_ack(self):
        with (
            relay.live_stack() as stack,
            relay.Agent("agent-a", stack.actor_env("agent-a")) as author,
            relay.lose_ack(stack) as (url, lost),
            relay.Agent("agent-a", dict(stack.actor_env("agent-a"), PM_BASE_URL=url)) as other,
        ):
            author.create("cold")
            args = author.submission(author.claim("cold"), "cold", "identical first sends")
            start = threading.Barrier(2, timeout=10)

            def submit(agent, error):
                start.wait()
                return agent.call("pm_submit_handoff", error=error, **args)

            with ThreadPoolExecutor(2) as pool:
                left = pool.submit(submit, author, None)
                right = pool.submit(submit, other, "bridge_error")
                receipt = left.result()["receipt"]
                self.assertIn("network error", right.result()["message"])
            self.assertEqual(receipt, lost["receipt"])
            with relay.Agent("agent-a", stack.actor_env("agent-a")) as retry:
                self.assertEqual(retry.call("pm_submit_handoff", **args)["receipt"], receipt)
            record = relay.read(next(Path(author.env["PM_OUTBOX_DIR"]).glob("*.json")))
            self.assertEqual(record["payload"], lost["payload"])
            self.assertEqual(record["receipt"], receipt)
            self.assertEqual(len(stack.admin.list_deliveries(relay.PROJECT)["items"]), 1)
            self.assertEqual(relay.read(stack.kb / "_drafts/cold.json")["pm_delivery_receipt"], receipt)

    def test_legacy_wire_replay_and_draft_ownership(self):
        with (
            relay.live_stack() as stack,
            relay.Agent("agent-a", stack.actor_env("agent-a")) as a,
            relay.Agent("agent-b", stack.actor_env("agent-b")) as b,
            relay.Agent("agent-c", stack.actor_env("agent-c")) as c,
        ):
            a.create("old")
            args = a.submission(a.claim("old"), "shared", "legacy finding", created_at="2026-01-01T00:00:00Z")
            # Reproduce #106: default category on the wire, override and next second on disk.
            handoff = handoff_from_dict(args["handoff"])
            pm = stack.client("agent-a")
            pm.outbox_dir = Path(a.env["PM_OUTBOX_DIR"])
            text, cfg, fp = handoff.to_pm_delivery_content(entry_id="shared")
            record = pm.prepare_delivery(
                project_id=relay.PROJECT,
                work_id="old",
                work_version=1,
                lease_epoch=1,
                request_id=args["request_id"],
                kind=handoff.delivery_kind,
                config_sha256=cfg,
                input_fingerprint=fp,
                evidence_level=handoff.evidence_level,
                content_text=text,
            )
            receipt = pm.submit_delivery(record)
            local = dict(
                json.loads(text),
                pm_delivery_receipt=receipt,
                category="conjectures",
                kind="conjecture",
                created_at="2026-01-01T00:00:01Z",
            )
            path = stack.kb / "_drafts/shared.json"
            path.parent.mkdir(exist_ok=True)
            path.write_text(json.dumps(local), encoding="utf-8")
            replay = a.call("pm_submit_handoff", **args, category="conjectures")
            self.assertEqual(replay["receipt"], receipt)
            b.create("competing")
            other = b.submission(b.claim("competing"), "shared", "distinct finding")
            b.call("pm_submit_handoff", **other, error="ValueError")
            self.assertEqual(b.work("competing")["status"], "LEASED")
            self.assertEqual(relay.read(path), local)
            doc = c.review(c.delivery(receipt), "review original")
            self.assertEqual(doc["category"], "handoffs")
            self.assertEqual(doc["created_at"], json.loads(text)["created_at"])
            replay = a.call("pm_submit_handoff", **args, category="conjectures")
            self.assertIsNone(replay["draft_path"])
            self.assertFalse(path.exists())
            self.assertEqual(len(stack.admin.list_deliveries(relay.PROJECT)["items"]), 1)
