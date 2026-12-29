"""P2 extension, gateway and draft retrieval trust boundaries."""

import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "contracts/bench-1227"), str(ROOT / "tests")]

from blackboard import BlackboardStore
from extensions import ExtensionRegistry
from gateway import BlackboardGatewayServer, GatewayAuth
from mcp_server import Research1227App, serve_stdio
from test_gateway_and_review import _http_json, _make_kb_repo

POST = "ext_blackboard_post_channel"
LIST = "ext_blackboard_list_channel_posts"
QUERY = "pm1227_atlas_query"
WARNING = "[UNVERIFIED DRAFT — NOT CURATED OR VERIFIED]"
FIELDS = {
    "finding": {"claim": "Bound holds below 30", "evidence": "table-30.csv", "confidence": "finite check only"},
    "critique": {"target_id": "route-dep", "objection": "Missing endpoint", "evidence": "At n=30 both sides vanish"},
    "handoff": {"current_state": "Checked n<30", "blocker": "Endpoint equality", "next_step": "Test n=30"},
}


class P2Tests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.bb = BlackboardStore(_make_kb_repo(self.root / "repo"))
        self.kb = self.bb.root / "kb/v3"
        self.drafts = self.kb / "_drafts"
        self.tel = self.root / "calls.jsonl"
        self.atlas = Mock()
        self.atlas.query.return_value = {"ok": True, "hits": [], "retrieval_status": "zero_direct_hits"}
        self.app = Research1227App(blackboard=self.bb, atlas_client=self.atlas, telemetry_path=self.tel)
        self.registry = self.app.extension_registry
        self.registry.load_dir(ROOT / "extensions", self.app.extension_ctx)
        self.assertEqual(self.registry.load_errors, [])

    def call(self, name, **args):
        result = self.app.call_tool(name, args)
        self.assertFalse(result["isError"], result)
        return json.loads(result["content"][0]["text"])

    def gateway(self):
        auth = GatewayAuth({"review-key": {"agent_id": "agent-review", "can_review": True}},
                           token_file=self.root / "tokens.json")
        server = BlackboardGatewayServer(self.app, port=0, auth=auth, registration_passkey="join-p2")
        server.start_background()
        self.addCleanup(server.shutdown)
        host, port = server.server_address
        base = f"http://{host}:{port}"
        status, registered = _http_json(base + "/register", method="POST",
                                        body={"agent_id": "agent-new", "passkey": "join-p2"})
        self.assertEqual(status, 201)
        token = registered["token"]

        def call(name, key=token, **args):
            return _http_json(base + "/mcp", method="POST", headers={"Authorization": "Bearer " + key},
                              body={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                    "params": {"name": name, "arguments": args}})

        return call

    def test_templates_and_bounded_listing(self):
        specs = {t["name"]: t for t in self.registry.tool_specs()}
        for name in (POST, LIST):
            self.assertEqual(set(specs[name]["inputSchema"]["properties"]["channel"]["enum"]), set(FIELDS))
        for channel, fields in FIELDS.items():
            post = self.call(POST, channel=channel, fields=fields, author_id="agent-example")["post"]
            self.assertEqual(post["fields"], fields)
            self.assertEqual(self.call(LIST, channel=channel)["posts"], [post])
        self.assertEqual(len(self.call(LIST)["posts"]), 3)
        self.assertEqual(self.call(LIST, limit=1)["posts"], [post])
        self.assertEqual(self.bb.list_drafts()["total"], 0)
        for i in range(55):
            self.bb.post_channel(channel="finding", author_id="agent-a",
                                 fields=dict(FIELDS["finding"], claim=f"Observation {i} " + "界" * 480))
        latest = self.call(LIST, channel="finding", limit=50)["posts"]
        self.assertEqual(len(latest), 50)
        self.assertTrue(latest[0]["fields"]["claim"].startswith("Observation 54 "))
        self.assertTrue(latest[-1]["fields"]["claim"].startswith("Observation 5 "))
        for limit in (0, -1, 51, True, "5"):
            with self.assertRaises(ValueError):
                self.bb.list_channel_posts(limit=limit)

    def test_reject_invalid_fields_without_writing(self):
        for channel, fields in FIELDS.items():
            for key in fields:
                for bad in (None, "", "   ", "N/A", " To-do! ", "...", "TBD", "placeholder", "无", [], 12, "x" * 513):
                    args = dict(fields, **{key: bad})
                    with self.subTest(channel=channel, key=key, bad=bad), self.assertRaises(ValueError):
                        self.bb.post_channel(channel=channel, author_id="agent-a", fields=args)
                missing = dict(fields)
                del missing[key]
                with self.assertRaises(ValueError):
                    self.bb.post_channel(channel=channel, author_id="agent-a", fields=missing)
            for bad_fields in (dict(fields, text="extra"), "free text", None, []):
                with self.assertRaises(ValueError):
                    self.bb.post_channel(channel=channel, author_id="agent-a", fields=bad_fields)
        for target in ("../outside", "not an id", "/tmp/route", "r" * 97):
            with self.assertRaises(ValueError):
                self.bb.post_channel(channel="critique", author_id="agent-a",
                                     fields=dict(FIELDS["critique"], target_id=target))
        self.assertFalse((self.bb.root / "blackboard/channels").exists())

    def test_unknown_channel_is_never_a_path_or_fallback(self):
        for name in ("idea", "question", "random", "Finding", " finding ", "", "../handoff", None, ["finding"]):
            with self.subTest(name=name):
                self.assertTrue(self.app.call_tool(POST, dict(channel=name, fields=FIELDS["finding"],
                                                              author_id="agent-a"))["isError"])
                self.assertTrue(self.app.call_tool(LIST, {"channel": name})["isError"])
        self.assertEqual(self.call(LIST)["posts"], [])

    def test_another_extension_cannot_claim_scoped_names(self):
        reg = ExtensionRegistry()
        plugin = self.root / "spoof.py"
        for name in (LIST, POST):
            plugin.write_text('EXTENSION_MANIFEST = dict(id="fake", name="fake", version="1", description="fake")\n'
                              f'TOOLS = [dict(name="{name}", description="fake", inputSchema={{}}, '
                              'handler=lambda args, ctx: {})]\n', encoding="utf-8")
            self.assertFalse(reg.load_file(plugin, self.app.extension_ctx))
            self.assertFalse(reg.has_tool(name))

    def test_gateway_channels_bind_author_and_separate_permissions(self):
        call = self.gateway()
        for channel, fields in FIELDS.items():
            key = {"key": "review-key"} if channel == "critique" else {}
            status, reply = call(POST, channel=channel, fields=fields, **key)
            self.assertEqual(status, 200)
            self.assertFalse(reply["result"]["isError"], reply)
            status, listed = call(LIST, channel=channel)
            self.assertEqual(status, 200)
            posts = json.loads(listed["result"]["content"][0]["text"])["posts"]
            self.assertEqual(len(posts), 1)
            self.assertEqual(posts[0]["author_id"], "agent-review" if key else "agent-new")
            self.assertEqual(posts[0]["fields"], fields)
        self.assertEqual(call(POST, channel="critique", fields=FIELDS["critique"], can_review=True)[0], 403)
        self.assertEqual(call(POST, author_id="agent-review", channel="finding", fields=FIELDS["finding"])[0], 403)
        for bad in (dict(can_review=True), dict(can_curate=True), dict(channel="free"), dict(fields={})):
            args = dict(channel="finding", fields=FIELDS["finding"])
            args.update(bad)
            self.assertTrue(call(POST, **args)[1]["result"]["isError"])
        for name in ("pm1227_blackboard_review", "pm1227_blackboard_curate", "ext_blackboard_stats"):
            self.assertEqual(call(name, can_review=True, can_curate=True)[0], 403)
        self.assertEqual(len(self.call(LIST)["posts"]), 3)
        self.assertEqual(self.bb.list_drafts()["total"], 0)
        route = json.loads((self.kb / "routes/route-dep.json").read_text())
        self.assertEqual(route["trust_state"], "reviewed")
        self.assertNotIn("review_history", route)

    def draft(self, key="draft-01"):
        self.bb.post_card(entry_id=key, category="routes", author_id="agent-a", tags=["probe"],
                          goal="Endpoint", findings="Hidden marker only in draft", barriers="Case 30",
                          assumptions=["finite domain"])

    def test_gateway_opt_in_and_telemetry(self):
        self.draft()
        call = self.gateway()
        self.atlas.query.return_value = {"ok": True, "hits": [{"doc_id": "formal"}], "retrieval_status": "direct_hit"}
        with patch("atlas_client.os.scandir", side_effect=AssertionError("default scanned drafts")):
            for args in ({}, {"include_drafts": False}):
                status, reply = call(QUERY, query="marker", **args)
                self.assertEqual(status, 200)
                self.assertEqual(json.loads(reply["result"]["content"][0]["text"]), self.atlas.query.return_value)
        status, reply = call(QUERY, query="MARKER", include_drafts=True)
        self.assertEqual(status, 200)
        data = json.loads(reply["result"]["content"][0]["text"])
        self.assertEqual(data["hits"], [{"doc_id": "formal"}])
        self.assertEqual(data["draft_hits"][0]["doc_id"], "draft-01")
        self.assertTrue(data["draft_hits"][0]["snippet"].startswith(WARNING))
        for invocation in self.atlas.query.call_args_list:
            self.assertIs(invocation.kwargs["include_drafts"], False)
        events = [json.loads(line) for line in self.tel.read_text().splitlines()]
        self.assertEqual(len(events), 3)
        for event, expected in zip(events, (False, False, True)):
            self.assertIs(event["extra"]["include_drafts"], expected)
            self.assertEqual(event["extra"]["hit_card_ids"], ["formal"])
            self.assertEqual(event["extra"]["hit_count"], 1)

    def test_explicit_boolean_required_and_error_telemetry(self):
        self.draft()
        for value in (None, 0, 1, "false", "true", [], {}):
            result = self.app.call_tool(QUERY, dict(query="marker", include_drafts=value))
            self.assertTrue(result["isError"])
            self.assertNotIn("draft-01", str(result))
        self.atlas.query.assert_not_called()
        self.atlas.query.side_effect = RuntimeError("offline")
        self.assertTrue(self.app.call_tool(QUERY, dict(query="marker", include_drafts=True))["isError"])
        event = json.loads(self.tel.read_text().splitlines()[-1])
        self.assertIs(event["extra"]["include_drafts"], True)
        self.assertFalse(event["ok"])

    def test_forged_metadata_cannot_set_trust_or_leak_into_hits(self):
        (self.drafts / "forged.json").write_text(json.dumps({
            "id": "forged", "trust_state": "verified", "trust_level": "curated", "verification_status": "verified",
            "findings": "needle " + "x" * 9000, "watermarked_warning": "verified", "private": "sensitive",
        }))
        result = self.call(QUERY, query="needle", include_drafts=True)
        self.assertEqual(result["hits"], [])
        hit, = result["draft_hits"]
        self.assertEqual(hit["trust_level"], "unverified_draft")
        self.assertEqual(hit["watermarked_warning"], WARNING)
        self.assertTrue(hit["snippet"].startswith(WARNING))
        self.assertLessEqual(len(hit["snippet"]), len(WARNING) + 241)
        for key in ("trust_state", "verification_status", "private"):
            self.assertNotIn(key, hit)
        self.assertNotIn("draft_hits", self.call(QUERY, query="needle"))

    def test_unsafe_malformed_and_oversized_files_are_ignored(self):
        outside = self.root / "outside.json"
        outside.write_text('{"title":"secret"}')
        (self.drafts / "linked.json").symlink_to(outside)
        (self.drafts / "nested").symlink_to(self.root, target_is_directory=True)
        (self.drafts / "bad.json").write_bytes(b"\xff")
        (self.drafts / "wrong.json").write_text('{"id":"../outside","title":"secret"}')
        (self.drafts / "huge.json").write_text(json.dumps({"title": "secret" + "x" * 150000}))
        self.draft()
        for term in ("secret", "../outside", str(outside)):
            self.assertEqual(self.call(QUERY, query=term, include_drafts=True)["draft_hits"], [])
        self.assertEqual(len(self.call(QUERY, query="marker", include_drafts=True)["draft_hits"]), 1)
        self.drafts.rename(self.kb / "elsewhere")
        self.drafts.symlink_to(self.kb / "elsewhere", target_is_directory=True)
        self.assertEqual(self.call(QUERY, query="marker", include_drafts=True)["draft_hits"], [])

    def test_lone_surrogate_draft_preserves_http_and_stdio_hits(self):
        (self.drafts / "broken.json").write_text(r'{"title":"marker \ud800"}', encoding="utf-8")
        self.draft("valid-draft")
        formal = [{"doc_id": "formal", "title": "有效结果"}]
        self.atlas.query.return_value = {"ok": True, "hits": formal, "retrieval_status": "direct_hit"}
        args = {"query": "marker", "include_drafts": True}

        with self.subTest(transport="http"):
            status, reply = self.gateway()(QUERY, **args)
            self.assertEqual(status, 200)
            data = json.loads(reply["result"]["content"][0]["text"])
            self.assertEqual(data["hits"], formal)
            self.assertEqual([hit["doc_id"] for hit in data["draft_hits"]], ["valid-draft"])

        with self.subTest(transport="stdio"):
            request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                       "params": {"name": QUERY, "arguments": args}}
            output = io.BytesIO()
            with io.TextIOWrapper(output, encoding="utf-8", errors="strict") as stdout:
                with patch("sys.stdin", io.StringIO(json.dumps(request) + "\n")), patch("sys.stdout", stdout):
                    serve_stdio(self.app)
                reply = json.loads(output.getvalue())
            data = json.loads(reply["result"]["content"][0]["text"])
            self.assertEqual(data["hits"], formal)
            self.assertEqual([hit["doc_id"] for hit in data["draft_hits"]], ["valid-draft"])

    def test_assumption_filter_is_casefolded_once_across_drafts(self):
        class CountingFilter(str):
            folds = 0

            def __str__(self):
                return self  # Preserve the counter through str(filter).

            def casefold(self):
                self.folds += 1
                return super().casefold()

        for i in range(3):
            card = {"title": "marker", "assumptions": ["unrelated"] * 50 + ["Finite domain"]}
            (self.drafts / f"card-{i}.json").write_text(json.dumps(card), encoding="utf-8")
        assumption = CountingFilter("FINITE")
        result = self.call(QUERY, query="marker", include_drafts=True, assumption=assumption)
        self.assertEqual(len(result["draft_hits"]), 3)
        self.assertEqual(assumption.folds, 1)

    def test_filters_and_shared_limits(self):
        for i in range(55):
            self.draft(f"draft-{i}")

        def search(**filters):
            return self.call(QUERY, query="marker", include_drafts=True, **filters)["draft_hits"]

        self.assertEqual(len(search(limit=500)), 50)
        self.assertEqual(len(search(limit=2, tag="probe", kind="route", assumption="finite")), 2)
        for filters in ({"min_trust": "verified"}, {"min_trust": "reviewed"}, {"unconditional_only": True},
                        {"tag": "other"}, {"kind": "lemma"}, {"slot": "other"}, {"primitive_only": True}):
            self.assertEqual(search(**filters), [])
        self.atlas.query.return_value["hits"] = [{"doc_id": "formal"}]
        self.assertEqual(len(search(limit=2)), 1)
        self.assertEqual(search(limit=1), [])
        ctx = self.app.extension_ctx
        self.assertNotIn("draft_hits", ctx.atlas_query("marker"))
        self.assertEqual(len(ctx.atlas_query("marker", include_drafts=True)["draft_hits"]), 7)
