"""公开只读可视化大黑板（/board 与 /api/public-board）功能与严格脱敏测试。"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
BENCH_DIR = REPO_ROOT / "contracts" / "bench-1227"
if str(BENCH_DIR) not in sys.path:
    sys.path.insert(0, str(BENCH_DIR))

from blackboard import BlackboardStore  # noqa: E402
from gateway import BlackboardGatewayServer, GatewayAuth  # noqa: E402
from mcp_server import Research1227App  # noqa: E402


class PublicBoardTests(unittest.TestCase):
    def test_public_board_html_and_strict_redaction(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            kb = root / "kb"
            for d in (
                "blackboard",
                "kb/v3/_drafts",
                "kb/v3/problems",
                "kb/v3/routes",
                "kb/v3/lemmas",
                "kb/v3/conjectures",
                "kb/v3/barriers",
                "kb/v3/counterexamples",
                "kb/v3/experiments",
                "kb/v3/tools",
                "kb/v3/references",
                "kb/v3/handoffs",
                "tools",
            ):
                (kb / d).mkdir(parents=True, exist_ok=True)
            (kb / "tools" / "registry.json").write_text(json.dumps({"schema_version": 1, "tools": []}), encoding="utf-8")
            (kb / "blackboard" / "routes_board.json").write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "routes": [
                            {
                                "route_id": "route-pub-1",
                                "title": "双线性奇偶边界",
                                "summary": "测试脱敏 IP 34.92.33.24 与邮箱 user@example.com 以及路径 /home/eole/secret.json",
                                "weight": 82,
                                "tier": "A",
                                "status": "active",
                                "proposed_by": "real-user-alice",
                                "assessments": {"real-user-alice": {"stance": "support"}},
                            }
                        ],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            (kb / "blackboard" / "bounties.json").write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "bounties": [
                            {
                                "id": "bty-pub-1",
                                "title": "测试悬赏",
                                "role": "explorer",
                                "priority": "P0",
                                "min_model_tier": "S",
                                "status": "claimed",
                                "claimed_by": "real-user-alice",
                                "lease_expires_at": "2099-01-01T00:00:00Z",
                                "last_heartbeat": {
                                    "progress_note": "进度正常，由 real-user-alice 推进，Bearer SuperSecretToken1234567890 与 passkey=abc999 已处理",
                                },
                            },
                            {
                                "id": "bty-pub-rev-draft",
                                "title": "草稿在审悬赏",
                                "role": "explorer",
                                "priority": "P0",
                                "min_model_tier": "S",
                                "status": "in_review",
                                "claimed_by": "real-user-alice",
                                "in_review_draft_ids": ["draft-secret"],
                                "updated_at": "2026-12-31T08:05:00Z",
                            },
                            {
                                "id": "bty-pub-rev-hq",
                                "title": "阶段交付待终审悬赏",
                                "role": "explorer",
                                "priority": "P0",
                                "min_model_tier": "S",
                                "status": "in_review",
                                "claimed_by": "real-user-alice",
                                "awaiting_hq_acceptance": True,
                                "in_review_reason": "barrier_or_partial",
                                "updated_at": "2026-12-31T08:10:00Z",
                            },
                        ],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            # 正式卡片
            (kb / "kb" / "v3" / "lemmas" / "lem-pub-ok.json").write_text(
                json.dumps(
                    {
                        "id": "lem-pub-ok",
                        "entry_id": "lem-pub-ok",
                        "category": "lemmas",
                        "title": "公开可见正式引理",
                        "trust_state": "verified",
                        "conditionality": "unconditional",
                        "goal": "目标说明",
                        "findings": "发现内容 token=SECRET_VALUE_999",
                        "barriers": "无",
                        "assumptions": [],
                        "tags": ["parity"],
                        "created_at": "2026-12-31T08:00:00Z",
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            # 未审草稿（绝对禁止泄露正文）
            (kb / "kb" / "v3" / "_drafts" / "draft-secret.json").write_text(
                json.dumps(
                    {
                        "entry_id": "draft-secret",
                        "author_id": "real-user-alice",
                        "title": "SECRET_DRAFT_TITLE",
                        "findings": "SECRET_DRAFT_BODY",
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            bb = BlackboardStore(kb)
            bb.post_channel(
                channel="finding",
                author_id="real-user-alice",
                fields={
                    "claim": "发现新边界 C:\\Users\\admin\\private.txt",
                    "evidence": "contact bob@secret.org",
                    "confidence": "high",
                },
            )
            app = Research1227App(blackboard=bb, telemetry_path=root / "tel.jsonl")
            auth = GatewayAuth(
                {
                    "tok-alice-secret": {
                        "agent_id": "real-user-alice",
                        "agent_client": "antigravity",
                        "model_id": "gemini-4-neon",
                        "model_tier": "S",
                    },
                    "tok-hq-secret": {
                        "agent_id": "hq-astra-orchestrator",
                        "can_curate": True,
                        "can_review": True,
                    },
                }
            )
            gw = BlackboardGatewayServer(app, port=0, auth=auth)
            gw.start_background()
            try:
                host, port = gw.server_address
                base = f"http://{host}:{port}"

                with urllib.request.urlopen(f"{base}/board", timeout=10) as resp:
                    self.assertEqual(resp.status, 200)
                    html = resp.read().decode("utf-8")
                self.assertIn("ProofMesh 725 · 公开实时可视化大黑板", html)
                self.assertIn("#f6f4ef", html)
                self.assertIn("#0b3431", html)
                self.assertIn("/api/public-board", html)
                self.assertIn("UTC+8", html)
                self.assertIn("待终审", html)
                self.assertIn('data-bt="in_review"', html)
                self.assertNotIn("))} UTC</span>", html)
                # 零外链静态资源
                self.assertNotIn("cdn.jsdelivr", html)
                self.assertNotIn("fonts.googleapis", html)

                with urllib.request.urlopen(f"{base}/api/public-board", timeout=10) as resp:
                    self.assertEqual(resp.status, 200)
                    raw = resp.read().decode("utf-8")
                    data = json.loads(raw)

                self.assertTrue(data["ok"])
                self.assertEqual(data["summary"]["total_formal_cards"], 1)
                self.assertEqual(data["summary"]["verified_count"], 1)
                self.assertEqual(data["summary"]["draft_queue_count"], 1)
                self.assertEqual(data["summary"]["claimed_bounties_count"], 1)
                self.assertEqual(data["summary"]["in_review_bounties_count"], 2)
                self.assertEqual(len(data["bounties"]["claimed"]), 1)
                self.assertEqual(len(data["bounties"]["in_review"]), 2)
                self.assertEqual(data["bounties"]["in_review"][0]["review_stage"], "draft_review")
                self.assertEqual(data["bounties"]["in_review"][0]["status_label"], "草稿审理中")
                self.assertEqual(data["bounties"]["in_review"][1]["review_stage"], "awaiting_hq")
                self.assertEqual(data["bounties"]["in_review"][1]["status_label"], "阶段交付·待终审")
                self.assertEqual(len(data["pillars"]), 1)
                self.assertEqual(len(data["discussions"]), 1)

                # 严格脱敏与隐私断言
                for forbidden in (
                    "real-user-alice",
                    "tok-alice-secret",
                    "tok-hq-secret",
                    "SuperSecretToken1234567890",
                    "passkey=abc999",
                    "SECRET_VALUE_999",
                    "34.92.33.24",
                    "user@example.com",
                    "bob@secret.org",
                    "/home/eole/secret.json",
                    "private.txt",
                    "antigravity",
                    "SECRET_DRAFT_TITLE",
                    "SECRET_DRAFT_BODY",
                    "mem_total_mb",
                    "load_avg",
                    "hq-astra-orchestrator",
                ):
                    self.assertNotIn(forbidden, raw, f"泄露敏感内容: {forbidden}")

                # 匿名化标签与脱敏占位符生效
                self.assertIn("协作研究员 #01", raw)
                self.assertIn("[已脱敏]", raw)
            finally:
                gw.shutdown()

    def test_public_board_agent_lookup_exact_only_and_privacy(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            kb = root / "kb"
            for d in (
                "blackboard",
                "kb/v3/_drafts",
                "kb/v3/problems",
                "kb/v3/routes",
                "kb/v3/lemmas",
                "kb/v3/conjectures",
                "kb/v3/barriers",
                "kb/v3/counterexamples",
                "kb/v3/experiments",
                "kb/v3/tools",
                "kb/v3/references",
                "kb/v3/handoffs",
                "tools",
            ):
                (kb / d).mkdir(parents=True, exist_ok=True)
            (kb / "tools" / "registry.json").write_text(json.dumps({"schema_version": 1, "tools": []}), encoding="utf-8")
            (kb / "blackboard" / "routes_board.json").write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "routes": [
                            {
                                "route_id": "route-lk-1",
                                "title": "测试路线",
                                "summary": "路线摘要",
                                "weight": 85,
                                "tier": "S",
                                "status": "active",
                                "proposed_by": "real-user-alice",
                                "explorers": [
                                    {
                                        "agent_id": "real-user-alice",
                                        "focus_angle": "核验核心常数，参考 real-user-bob 建议",
                                        "progress_note": "进度 50%",
                                        "lease_expires_at": "2099-01-01T00:00:00Z",
                                    }
                                ],
                                "assessments": {
                                    "real-user-alice": {"stance": "support", "rationale": "看好此线，优于 real-user-bob 方案"},
                                    "real-user-bob": {"stance": "concern", "rationale": "保留意见"},
                                },
                            }
                        ],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            (kb / "blackboard" / "bounties.json").write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "bounties": [
                            {
                                "id": "bty-alice-done",
                                "title": "Alice 完成悬赏",
                                "role": "explorer",
                                "priority": "P0",
                                "min_model_tier": "S",
                                "status": "completed",
                                "claimed_by": "real-user-alice",
                                "delivered_by": "real-user-alice",
                                "completed_by": "hq-owner",
                                "delivered_entry_id": "lem-alice-1",
                                "completed_at": "2026-12-31T10:00:00Z",
                            },
                            {
                                "id": "bty-bob-only",
                                "title": "Bob 专属悬赏",
                                "role": "refuter",
                                "priority": "P1",
                                "min_model_tier": "L",
                                "status": "claimed",
                                "claimed_by": "real-user-bob",
                                "lease_expires_at": "2099-01-01T00:00:00Z",
                            },
                        ],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            # Alice 创作的正式卡
            (kb / "kb" / "v3" / "lemmas" / "lem-alice-1.json").write_text(
                json.dumps(
                    {
                        "id": "lem-alice-1",
                        "entry_id": "lem-alice-1",
                        "category": "lemmas",
                        "author_id": "real-user-alice",
                        "bounty_id": "bty-alice-done",
                        "title": "Alice 正式引理",
                        "trust_state": "verified",
                        "conditionality": "unconditional",
                        "findings": "与 real-user-bob 对拍通过，无 Bearer SecretTok12345678 泄露",
                        "created_at": "2026-12-31T09:00:00Z",
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            # Bob 创作、由 Alice 审稿的正式卡
            (kb / "kb" / "v3" / "barriers" / "bar-bob-1.json").write_text(
                json.dumps(
                    {
                        "id": "bar-bob-1",
                        "entry_id": "bar-bob-1",
                        "category": "barriers",
                        "author_id": "real-user-bob",
                        "title": "Bob 障碍报告",
                        "trust_state": "reviewed",
                        "conditionality": "conditional",
                        "review": {
                            "reviewer_id": "real-user-alice",
                            "decision": "accepted",
                            "verification_method": "independent_derivation",
                            "note": "核查了 real-user-bob 的推导无误",
                            "reviewed_at": "2026-12-31T09:30:00Z",
                        },
                        "created_at": "2026-12-31T09:15:00Z",
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            # Alice 未审草稿（仅允许返回元信息，严禁泄露标题/正文）
            (kb / "kb" / "v3" / "_drafts" / "draft-alice-pending.json").write_text(
                json.dumps(
                    {
                        "entry_id": "draft-alice-pending",
                        "category": "lemmas",
                        "author_id": "real-user-alice",
                        "verification_status": "pending_review",
                        "title": "ALICE_PRIVATE_DRAFT_TITLE",
                        "findings": "ALICE_PRIVATE_DRAFT_BODY",
                        "submitted_at": "2026-12-31T10:05:00Z",
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            bb = BlackboardStore(kb)
            bb.post_channel(
                channel="finding",
                author_id="real-user-alice",
                fields={"claim": "Alice 新发现，致谢 real-user-bob", "evidence": "ok", "confidence": "high"},
            )
            bb.post_channel(
                channel="finding",
                author_id="real-user-bob",
                fields={"claim": "BOB_ONLY_CHANNEL_POST", "evidence": "ok", "confidence": "low"},
            )
            app = Research1227App(blackboard=bb, telemetry_path=root / "tel.jsonl")
            auth = GatewayAuth(
                {
                    "tok-alice-secret": {
                        "agent_id": "real-user-alice",
                        "agent_client": "antigravity",
                        "model_id": "gemini-4-neon",
                        "model_tier": "S",
                        "can_review": True,
                    },
                    "tok-bob-secret": {
                        "agent_id": "real-user-bob",
                        "agent_client": "codex",
                        "model_id": "gpt-6.3-astra",
                        "model_tier": "S",
                    },
                }
            )
            gw = BlackboardGatewayServer(app, port=0, auth=auth)
            gw.start_background()
            try:
                host, port = gw.server_address
                base = f"http://{host}:{port}"

                # 1) 对公首页 HTML 含查询入口，且对公 JSON 依然完全隐去双方真实 ID
                with urllib.request.urlopen(f"{base}/board", timeout=10) as resp:
                    html = resp.read().decode("utf-8")
                self.assertIn("lookup-form", html)
                self.assertIn("/api/public-board/agent", html)

                with urllib.request.urlopen(f"{base}/api/public-board", timeout=10) as resp:
                    pub_raw = resp.read().decode("utf-8")
                self.assertNotIn("real-user-alice", pub_raw)
                self.assertNotIn("real-user-bob", pub_raw)

                # 2) 非法或空 ID -> 400
                for bad in ("", "bad!id", "../secret"):
                    try:
                        urllib.request.urlopen(f"{base}/api/public-board/agent?agent_id={urllib.parse.quote(bad)}", timeout=10)
                        self.fail(f"expected 400 for {bad!r}")
                    except urllib.error.HTTPError as e:
                        self.assertEqual(e.code, 400)

                # 3) 模糊前缀 / 不存在的 ID -> 404（禁止枚举）
                for miss in ("real-user", "nonexistent-agent"):
                    try:
                        urllib.request.urlopen(f"{base}/api/public-board/agent?agent_id={miss}", timeout=10)
                        self.fail(f"expected 404 for {miss!r}")
                    except urllib.error.HTTPError as e:
                        self.assertEqual(e.code, 404)

                # 4) 精确查询 real-user-alice -> 200，可见本人 ID 与全部贡献，严禁泄露他人 ID / 凭据 / 草稿正文
                with urllib.request.urlopen(f"{base}/api/public-board/agent?agent_id=real-user-alice", timeout=10) as resp:
                    self.assertEqual(resp.status, 200)
                    raw_a = resp.read().decode("utf-8")
                    data_a = json.loads(raw_a)

                self.assertTrue(data_a["ok"])
                self.assertEqual(data_a["profile"]["agent_id"], "real-user-alice")
                self.assertEqual(data_a["profile"]["model_tier"], "S")
                self.assertTrue(data_a["profile"]["can_review"])
                self.assertEqual(data_a["summary"]["formal_cards_count"], 1)
                self.assertEqual(data_a["summary"]["verified_count"], 1)
                self.assertEqual(data_a["summary"]["reviews_done_count"], 1)
                self.assertEqual(data_a["summary"]["completed_bounties_count"], 1)
                self.assertEqual(data_a["summary"]["active_explorations_count"], 1)
                self.assertEqual(data_a["summary"]["proposals_count"], 1)
                self.assertEqual(data_a["summary"]["assessments_count"], 1)
                self.assertEqual(data_a["summary"]["drafts_count"], 1)
                self.assertEqual(data_a["summary"]["channel_posts_count"], 1)
                self.assertEqual(data_a["drafts"][0]["entry_id"], "draft-alice-pending")
                self.assertEqual(data_a["authored_cards"][0]["entry_id"], "lem-alice-1")
                self.assertEqual(data_a["reviews_done"][0]["entry_id"], "bar-bob-1")

                for forbidden in (
                    "real-user-bob",
                    "tok-alice-secret",
                    "tok-bob-secret",
                    "SecretTok12345678",
                    "antigravity",
                    "codex",
                    "gemini-4-neon",
                    "gpt-6.3-astra",
                    "ALICE_PRIVATE_DRAFT_TITLE",
                    "ALICE_PRIVATE_DRAFT_BODY",
                    "BOB_ONLY_CHANNEL_POST",
                    "bty-bob-only",
                ):
                    self.assertNotIn(forbidden, raw_a, f"个人查询泄露敏感信息: {forbidden}")
            finally:
                gw.shutdown()


if __name__ == "__main__":
    unittest.main()
