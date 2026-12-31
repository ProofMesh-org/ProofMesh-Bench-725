"""#126 public beta lifecycle through a live loopback gateway and disposable KB."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "contracts/bench-1227"), str(ROOT / "tests")]

import calibration
import variant_matrix as matrix
from atlas_client import ResidentAtlasClient, detect_pm_atlas_bin
from blackboard import BlackboardStore
from gateway import BlackboardGatewayServer, GatewayAuth
from mcp_server import Research1227App
from test_calibration_and_variant_matrix import _server_review
from test_gateway_and_review import _make_kb_repo
from test_p2_channels_and_search import FIELDS, LIST, POST, QUERY, WARNING

BOARD = "pm1227_blackboard_"
AGENTS = 20


class EmptyIndex:
    """Only the formal index is optional. Draft retrieval always reads real files."""

    def query(self, query, *, include_drafts, **kwargs):
        if include_drafts:
            raise AssertionError("drafts must stay out of the resident index")
        return {"ok": True, "hits": [], "retrieval_status": "zero_direct_hits"}


class BetaSoakTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.repo = _make_kb_repo(root / "repo")
        self.tokens = root / "tokens.json"
        self.log = root / "calls.jsonl"
        self.actors = {
            f"worker-{i}": {"agent_id": f"worker-{i}", "model_id": model, "can_review": True}
            for i, model in enumerate(("gpt-5", "codex-mini", "claude-4", "gemini-pro") * 5)
        }
        auth = GatewayAuth({**self.actors, "editor": {"agent_id": "hq", "can_curate": True}},
                           token_file=self.tokens)
        atlas = EmptyIndex()
        if detect_pm_atlas_bin():
            atlas = ResidentAtlasClient(kb_roots=[self.repo / "kb/v3"], include_ledger=False)
            self.addCleanup(atlas.close)
        app = Research1227App(blackboard=BlackboardStore(self.repo), telemetry_path=self.log, atlas_client=atlas)
        app.extension_registry.load_dir(ROOT / "extensions", app.extension_ctx)
        self.assertEqual(app.extension_registry.load_errors, [])
        self.gateway = BlackboardGatewayServer(app, port=0, auth=auth, registration_passkey="invite",
                                               trusted_proxy=True, trusted_proxy_ips=())
        self.gateway.start_background()
        self.addCleanup(self.gateway.shutdown)
        self.pool = ThreadPoolExecutor(max_workers=AGENTS)
        self.addCleanup(self.pool.shutdown)
        self.calls = []
        self.call_lock = threading.Lock()

    def wave(self, work, items):
        items = list(items)
        barrier = threading.Barrier(len(items), timeout=5)

        def run(item):
            barrier.wait()
            return work(item)

        return list(self.pool.map(run, items, timeout=10))

    def request(self, path, body=None, status=200, **headers):
        conn = HTTPConnection(*self.gateway.server_address, timeout=5)
        try:
            if body is not None and not isinstance(body, bytes):
                body = json.dumps(body)
            conn.request("GET" if body is None else "POST", path, body,
                         {"Content-Type": "application/json", "Connection": "close", **headers})
            response = conn.getresponse()
            raw = response.read().decode("utf-8")
            self.assertIn(response.status, (status,) if isinstance(status, int) else status, raw)
            return raw if path == "/join.md" else json.loads(raw)
        finally:
            conn.close()

    def rpc(self, token, name, *, status=200, error=None, **args):
        with self.call_lock:
            index = len(self.calls)
            self.calls.append(name)
        body = {"jsonrpc": "2.0", "id": index, "method": "tools/call", "params": {"name": name, "arguments": args}}
        reply = self.request("/mcp", body, status, Authorization="Bearer " + token,
                             **{"X-Baton-Id": str(index), "X-Model-Id": "gemini-untrusted"})
        self.assertEqual(reply["id"], index)
        if status == 403:
            self.assertEqual(reply["error"]["code"], -32003)
            return
        result = reply["result"]
        data = json.loads(result["content"][0]["text"])
        actual = data["error"] if result["isError"] else None
        self.assertIn(actual, error if isinstance(error, tuple) else (error,), data)
        return data

    def health(self):
        data = self.request("/healthz")
        self.assertTrue(data["ok"] and data["auth_enabled"])
        self.assertEqual(data["telemetry_write_errors"], 0)
        return data["total_calls"]

    def check_log(self):
        self.assertEqual(self.health(), len(self.calls))
        raw = self.log.read_text(encoding="utf-8")
        self.assertFalse(matrix.contains_held_out(raw))
        events = [json.loads(line) for line in raw.splitlines()]
        self.assertCountEqual([(e["baton_id"], e["tool"]) for e in events],
                              [(str(i), name) for i, name in enumerate(self.calls)])
        return events

    def post(self, token, key, bounty=None, **kwargs):
        return self.rpc(token, BOARD + "post", entry_id=key, category="routes", goal="Test endpoint",
                        findings="soakmarker at n=30", barriers="Missing bound",
                        evidence=["soak:n=30"], bounty_id=bounty, **kwargs)

    def review(self, token, key, decision="accepted", **args):
        return self.rpc(token, BOARD + "review", entry_id=key, decision=decision, note="Checked n=30",
                        verification_method="finite replay", evidence_summary="Both sides vanish at n=30",
                        model_id="gemini-untrusted", model_family="google", refresh_atlas=False, **args)

    def test_racing_leases_and_stale_actions(self):
        start = datetime(2030, 1, 1, tzinfo=timezone.utc)
        self.rpc("editor", BOARD + "curate", add_bounties=[
            dict(id=key, title=key, role="explorer", task_type=task)
            for key, task in (("short", "verify"), ("long", "explore"), ("other", "review"))])

        def claim(token, key):
            return self.rpc(token, BOARD + "claim", bounty_id=key, role="explorer", ttl_minutes=1440,
                            error=("RuntimeError", None))

        def contest(i):
            return claim(f"worker-{i}", "short" if i % 2 else "long")

        with patch.dict(os.environ, PM1227_BOUNTY_SHORT_TTL_MINUTES="", PM1227_BOUNTY_LONG_TTL_MINUTES=""), \
                patch("blackboard._now_utc", return_value=start) as clock:
            results = self.wave(contest, range(AGENTS))
            winners = [r["bounty"] for r in results if r["ok"]]
            self.assertCountEqual([b["id"] for b in winners], ["short", "long"])
            leases = {b["id"]: b for b in winners}
            owner = leases["short"]["claimed_by"]
            self.assertEqual(leases["short"]["lease_ttl_minutes"], 30)
            self.assertEqual(leases["long"]["lease_ttl_minutes"], 60)
            for key in ("expired", "complete", "reopen"):
                self.post(owner, key, "short", expected_generation=leases["short"]["claim_generation"])

            def heartbeat(key):
                return self.rpc(leases[key]["claimed_by"], BOARD + "renew", bounty_id=key,
                                expected_generation=leases[key]["claim_generation"],
                                progress_note="Replayed endpoint", artifact_ref=f"endpoint:{key}")["bounty"]

            def renew_at(minute, *keys):
                clock.return_value = start + timedelta(minutes=minute)
                for b in self.wave(heartbeat, keys * 2):
                    tier = 30 if b["id"] == "short" else 60
                    if b.get("unlimited_renewal") is True:
                        until = start + timedelta(minutes=minute + tier)
                    else:
                        max_until = datetime.fromisoformat(b["lease_max_until"])
                        until = min(max_until, start + timedelta(minutes=minute + tier))
                    self.assertEqual(datetime.fromisoformat(b["lease_expires_at"]), until)

            for minute in (20, 40, 60, 80, 89):
                renew_at(minute, "short", "long")
            if leases["short"].get("unlimited_renewal") is not True:
                # 在达到当前档位 lease_max_until 时必须拒续，并等到租约彻底到期后可被回收。
                cap_dt = datetime.fromisoformat(leases["short"]["lease_max_until"])
                clock.return_value = cap_dt
                self.rpc(owner, BOARD + "renew", bounty_id="short", progress_note="late", error="RuntimeError")
                clock.return_value = cap_dt + timedelta(minutes=1)
            else:
                # S 级允许连续续约，但一旦停发心跳超过 30 分钟同样必须回收。
                clock.return_value = start + timedelta(minutes=120)
            # An unrelated claim sweeps expired leases before the next owner arrives.
            self.assertIn("short", claim("worker-0", "other")["reaped_expired_ids"])
            stale = self.review("worker-0", "expired", bounty_action="complete")
            self.assertEqual(stale["trust_state"], "reviewed")
            self.assertIsNone(stale["bounty_updated"])
            current = claim(owner, "short")["bounty"]
            self.assertEqual(current["claim_generation"], leases["short"]["claim_generation"] + 1)
            self.assertNotIn("last_heartbeat", current)

            def late_review(action):
                return self.review("worker-0", action, bounty_action=action)

            for stale in self.wave(late_review, ("complete", "reopen")):
                self.assertEqual(stale["trust_state"], "reviewed")
                self.assertIsNone(stale["bounty_updated"])
            self.assertIn(
                {**current, "held_minutes": 0, "bound_draft_ids": []},
                self.request("/api/blackboard")["overview"]["claimed_bounties"],
            )
            # A new draft posted while open can still complete a previously leased bounty.
            self.rpc(owner, BOARD + "release", bounty_id="short", expected_generation=current["claim_generation"])
            self.post(owner, "fresh", "short")
            fresh = self.review("worker-0", "fresh", bounty_action="complete")
            self.assertEqual(fresh["bounty_updated"]["status"], "completed")
            if leases["long"].get("unlimited_renewal") is True:
                for minute in (140, 190, 240, 290, 340, 390):
                    renew_at(minute, "long")
            else:
                cap_m = int((datetime.fromisoformat(leases["long"]["lease_max_until"]) - start).total_seconds() // 60)
                points = list(range(135, cap_m, 45))
                if not points or points[-1] != cap_m - 1:
                    points.append(cap_m - 1)
                for minute in points:
                    renew_at(minute, "long")
        self.check_log()

    def test_generation_zero_drafts_after_upgrade(self):
        # Pre-#128 claims had no generation. #128 then saved 0 without a status.
        path = self.repo / "blackboard/bounties.json"
        bids = ("legacy-release", "legacy-expiry")
        claims = [dict(id=bid, title=bid, role="explorer", status="claimed", claimed_by="worker-1",
                       claimed_role="explorer", claimed_at="2030-01-01T00:00:00Z",
                       lease_expires_at="2030-01-01T00:30:00Z") for bid in bids]
        path.write_text(json.dumps({"schema_version": 1, "bounties": claims}), encoding="utf-8")
        start = datetime(2030, 1, 1, tzinfo=timezone.utc)
        with patch("blackboard._now_utc", return_value=start) as clock:
            for bid in bids:
                draft = self.repo / self.post("worker-1", bid, bid, expected_generation=0)["path"]
                card = json.loads(draft.read_text(encoding="utf-8"))
                self.assertEqual(card["claim_generation"], 0)
                self.assertEqual(card.pop("claim_status"), "claimed")
                draft.write_text(json.dumps(card), encoding="utf-8")

            clock.return_value = start + timedelta(minutes=1)
            self.rpc("worker-1", BOARD + "release", bounty_id=bids[0], expected_generation=0)
            clock.return_value = start + timedelta(minutes=30)
            self.assertEqual(self.rpc("editor", BOARD + "curate")["reaped_expired_ids"], [bids[1]])
            for bid in bids:
                with self.subTest(bounty=bid):
                    before = path.read_bytes()
                    stale = self.review("worker-0", bid, bounty_action="complete")
                    self.assertEqual(stale["trust_state"], "reviewed")
                    self.assertIsNone(stale["bounty_updated"])
                    self.assertEqual(path.read_bytes(), before)
                    opened = self.request("/api/blackboard")["overview"]["open_bounties"]
                    self.assertIn(bid, [b["id"] for b in opened])
                    self.post("worker-1", "fresh-" + bid, bid)
                    fresh = self.review("worker-0", "fresh-" + bid, bounty_action="complete")
                    self.assertEqual(fresh["bounty_updated"]["status"], "completed")
        self.check_log()

    def register(self, i):
        agent = f"beta-{i}"
        data = self.request("/register", {"agent_id": agent, "passkey": "invite"}, 201,
                            **{"X-Forwarded-For": f"192.0.2.{i + 1}"})
        self.assertEqual(data["agent_id"], agent)
        self.assertEqual(data["scope"], "draft_question")
        self.assertIs(data["can_review"], False)
        self.assertIs(data["can_curate"], False)
        return data["token"]

    def records(self):
        with self.tokens.open(encoding="utf-8") as stream:
            if os.name != "nt":
                self.assertEqual(os.fstat(stream.fileno()).st_mode & 0o777, 0o600)
            return json.load(stream)

    def test_malformed_credentials_before_rate_limiting(self):
        self.assertEqual(self.request("/mcp", {}, 401, Authorization="Bearer café")["error"], "unauthorized")
        for passkey in ("错误", "\ud800"):
            with self.subTest(passkey=passkey):
                body = {"agent_id": "candidate", "passkey": passkey}
                self.assertEqual(self.request("/register", body, 403)["error"], "invalid_join_passkey")
        invalid_utf8 = b'{"agent_id":"candidate","passkey":"\xff"}'
        self.assertEqual(self.request("/register", invalid_utf8, 400)["error"], "invalid_json")

    def test_registration_calibration_channels_and_retrieval(self):
        def join(i):
            self.assertIn("POST /register", self.request("/join.md"))
            if i < 10:
                return self.register(i)
            # Same peer, one window. Even bad invitations must consume the budget.
            return self.request("/register", {"agent_id": f"extra-{i}", "passkey": "wrong"},
                                (403, 429))["error"]

        joined = self.wave(join, range(AGENTS))
        self.assertCountEqual(joined[10:], ["invalid_join_passkey"] * 5 + ["registration_rate_limited"] * 5)
        early = joined[:10]
        challenges = self.wave(lambda token: self.rpc(token, calibration.GET_CHALLENGE), early)
        self.assertEqual(len({c["challenge_id"] for c in challenges}), len(early))
        before = self.records()
        answers = [_server_review(before[t]["calibration"]) for t in early]

        def submit(i, error=None, **changes):
            return self.rpc(early[i], calibration.SUBMIT_REVIEW, error=error, **(answers[i] | changes))

        def fail_twice(i):
            self.assertEqual(submit(i, "calibration_failed", verdict="accepted")["attempts_remaining"], 2)
            self.assertEqual(submit(i, "calibration_failed", evidence_summary="LGTM")["attempts_remaining"], 1)

        self.wave(fail_twice, range(5, 10))

        def finish(i):
            if i >= 10:
                return self.register(i)
            if i < 5:
                self.assertEqual(submit(i), {"ok": True, "can_review": True, "can_curate": False})
            else:
                copied = challenges[i]["draft"] + " " + answers[i]["evidence_summary"]
                self.assertEqual(submit(i, "calibration_locked", evidence_summary=copied)["attempts_remaining"], 0)
                submit(i, "calibration_locked")
            return early[i]

        baseline = self.health()

        def monitor():
            last = baseline
            known = before.keys()
            while not done.is_set():
                count = self.health()
                self.assertGreaterEqual(count, last)
                last = count
                current = self.records()
                self.assertLessEqual(known, current.keys())
                known = current.keys()
            return last

        # Health reads must not reparse the JSONL while worker calls are appending.
        original_open = Path.open
        reads = []

        def track(path, mode="r", *args, **kwargs):
            if path == self.log and "r" in mode:
                reads.append(mode)
            return original_open(path, mode, *args, **kwargs)

        done = threading.Event()
        stats = self.gateway.app.telemetry._stats
        with (patch.object(Path, "open", track),
              patch.object(stats, "snapshot", wraps=stats.snapshot) as full_summary,
              ThreadPoolExecutor(max_workers=1) as poller):
            future = poller.submit(monitor)
            try:
                with self.tokens.open(encoding="utf-8") as old:
                    tokens = self.wave(finish, range(AGENTS))
                    self.assertFalse(os.path.samestat(os.fstat(old.fileno()), self.tokens.stat()))
                    self.assertEqual(set(json.load(old)), set(before))
                self.post(tokens[10], "marker-card")
                self.rpc("editor", BOARD + "curate", add_bounties=[
                    dict(id="analysis", title="Check endpoints", role="explorer", task_type="analytic")])
                claim = self.rpc("worker-1", BOARD + "claim", bounty_id="analysis", role="explorer")
                self.post("worker-1", "review-card", "analysis", expected_generation=claim["bounty"]["claim_generation"])
                self.rpc(tokens[5], POST, status=403, channel="critique", fields=FIELDS["critique"])
                self.rpc(tokens[0], BOARD + "curate", status=403)
                posts = self.wave(lambda i: self.channel_and_search(tokens[i], i), range(AGENTS))
                # Calibrated but unprovisioned reviewers must not supply an independent family.
                first = self.review("worker-0", "review-card", bounty_action="complete")
                self.assertEqual(first["verification_status"], "needs_second_review")
                final = self.review("worker-2", "review-card", bounty_action="complete")
                self.assertEqual(final["bounty_updated"]["status"], "completed")
            finally:
                done.set()
            self.assertGreater(future.result(timeout=5), baseline)
            full_summary.assert_not_called()
            self.assertEqual(reads, [])

        records = self.records()
        self.assertEqual(len(records), len(self.actors) + 1 + AGENTS)
        self.assertEqual(set(records), set(self.actors) | {"editor"} | set(tokens))
        restored = GatewayAuth.from_json_file(self.tokens)
        for i, token in enumerate(tokens):
            identity = restored.authenticate("Bearer " + token)
            self.assertEqual(identity, self.gateway.auth.authenticate("Bearer " + token))
            self.assertEqual(identity["agent_id"], f"beta-{i}")
            self.assertIs(identity["can_review"], i < 5)
            self.assertFalse(identity["can_curate"])
            self.assertIsNone(identity["model_family"])
            if i < 10:
                state = records[token]["calibration"]
                self.assertEqual(state["challenge_id"], challenges[i]["challenge_id"])
                self.assertEqual(state["attempts"], 1 if i < 5 else 3)
        self.assertEqual(len({p["post_id"] for p in posts}), AGENTS)
        self.assertCountEqual(self.rpc(tokens[0], LIST, limit=50)["posts"], posts)
        for channel in FIELDS:
            path = self.repo / "blackboard/channels" / f"{channel}.jsonl"
            self.assertCountEqual([json.loads(line) for line in path.read_text().splitlines()],
                                  [p for p in posts if p["channel"] == channel])
        events = self.check_log()
        self.assertCountEqual([e["agent_id"] for e in events if e.get("extra", {}).get("event") == "reviewer_promoted"],
                              [f"beta-{i}" for i in range(5)])
        for event in events:
            if event["tool"] == QUERY:
                self.assertEqual(event["extra"]["hit_card_ids"], [])

    def channel_and_search(self, token, i):
        channel = "critique" if i < 5 else ("handoff" if i % 2 else "finding")
        if channel == "critique":
            pending = self.review(token, "review-card", bounty_action="complete")
            self.assertEqual(pending["verification_status"], "needs_second_review")
            self.assertIsNone(pending["model_family"])
            self.assertIsNone(pending["bounty_updated"])
        post = self.rpc(token, POST, channel=channel, fields=FIELDS[channel])["post"]
        self.assertEqual(post["author_id"], f"beta-{i}")
        self.assertEqual(post["channel"], channel)
        self.assertEqual(post["fields"], FIELDS[channel])
        self.assertNotIn("draft_hits", self.rpc(token, QUERY, query="marker-card"))
        data = self.rpc(token, QUERY, query="marker-card", include_drafts=True)
        self.assertEqual(data["hits"], [])
        hit, = data["draft_hits"]
        self.assertEqual(hit["doc_id"], "marker-card")
        self.assertEqual(hit["trust_level"], "unverified_draft")
        self.assertEqual(hit["watermarked_warning"], WARNING)
        self.assertTrue(hit["snippet"].startswith(WARNING))
        rows = self.rpc(token, "pm1227_list_variant_subgoals")["variants"]
        self.assertEqual(len(rows), 4)
        variant = matrix.VARIANTS[i % 4]
        self.assertEqual(rows[i % 4]["variant_id"], variant.variant_id)
        for answer, passed in (([], False), (list(variant._compute()), True)):
            result = self.rpc(token, "pm1227_verify_variant_submission", variant_id=variant.variant_id, answer=answer)
            self.assertEqual(result, {"passed": passed})
        return post

    def test_analytic_quorum_and_hq_alerts(self):
        author = self.register(0)
        keys = [f"agree-{i}" for i in range(5)] + [f"dispute-{i}" for i in range(5)]
        self.rpc("editor", BOARD + "curate", add_bounties=[
            dict(id=key, title=key, role="explorer", task_type="analytic") for key in keys])
        with patch.dict(os.environ, {"PM1227_MAX_PENDING_DRAFTS_PER_AUTHOR": "0"}):
            self.wave(lambda key: self.post(author, key, key), keys)

        def first_pair(i):
            # GPT and Codex agree on one card. Claude and Gemini disagree on another.
            key = keys[i // 4 + (5 if i % 4 >= 2 else 0)]
            return self.review(f"worker-{i}", key, "refuted" if i % 4 == 3 else "accepted",
                               bounty_action="complete")

        results = self.wave(first_pair, range(AGENTS))
        for result in results:
            self.assertEqual(result["trust_state"], "draft")
            self.assertIsNone(result["bounty_updated"])
            disputed = result["verification_status"] == "disputed"
            self.assertIs(result["needs_hq_review"], disputed)
            if not disputed:
                self.assertEqual(result["verification_status"], "needs_second_review")
        overview = self.request("/api/blackboard")["overview"]
        self.assertCountEqual([(a["entry_id"], a["reason"]) for a in overview["hq_alerts"]],
                              [(key, "cross_family_dispute") for key in keys[5:]])
        self.review("worker-0", keys[5], error="RuntimeError")

        def independent(i):
            # Race two eligible final voters. Only one can consume each draft.
            return self.review(f"worker-{4 * (i // 2) + 2 + i % 2}", keys[i // 2],
                               bounty_action="complete", error=("FileNotFoundError", None))

        final = self.wave(independent, range(10))
        accepted = [r for r in final if r["ok"]]
        self.assertCountEqual([r["entry_id"] for r in accepted], keys[:5])
        for r in accepted:
            self.assertEqual(r["trust_state"], "reviewed")
            self.assertEqual(r["bounty_updated"]["status"], "completed")
            history = json.loads((self.repo / r["path"]).read_text())["review_history"]
            self.assertEqual([v["model_family"] for v in history[:2]], ["openai", "openai"])
            self.assertIn(history[2]["model_family"], ("anthropic", "google"))
            self.assertEqual(len({v["reviewer_id"] for v in history}), 3)

        with patch.dict(os.environ, {"PM1227_MAX_PENDING_DRAFTS_PER_AUTHOR": "0"}):
            self.post(author, "gap-card")
        self.review("worker-2", "gap-card", "needs_revision", lemma_gap="TBD", error="ValueError")
        self.assertEqual(self.request("/api/blackboard")["overview"]["hq_alert_count"], 5)
        self.review("worker-2", "gap-card", "needs_revision", lemma_gap="Lemma 2 omits n=0")
        alerts = self.request("/api/blackboard")["overview"]["hq_alerts"]
        self.assertCountEqual([a["reason"] for a in alerts], ["cross_family_dispute"] * 5 + ["lemma_gap"])
        self.check_log()
