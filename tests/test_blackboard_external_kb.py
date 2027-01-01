"""独立知识大仓（ProofMesh-KB-725-1227）与大黑板 MCP 工具单测。"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "contracts" / "bench-1227"))

from blackboard import BlackboardStore  # noqa: E402
from mcp_server import Research1227App, TOOL_SPECS  # noqa: E402


def _init_fake_kb_repo(base: Path) -> Path:
    (base / "blackboard").mkdir(parents=True, exist_ok=True)
    (base / "tools").mkdir(parents=True, exist_ok=True)
    for cat in ("lemmas", "routes", "barriers", "counterexamples", "_drafts"):
        (base / "kb" / "v3" / cat).mkdir(parents=True, exist_ok=True)

    (base / "kb" / "v3" / "lemmas" / "lemma-demo.json").write_text(
        json.dumps({"entry_id": "lemma-demo", "title": "示例引理", "trust_state": "verified"}, ensure_ascii=False),
        encoding="utf-8",
    )
    (base / "kb" / "v3" / "routes" / "route-demo.json").write_text(
        json.dumps({"entry_id": "route-demo", "title": "示例路线", "trust_state": "reviewed"}, ensure_ascii=False),
        encoding="utf-8",
    )
    (base / "kb" / "v3" / "barriers" / "bar-demo.json").write_text(
        json.dumps({"entry_id": "bar-demo", "title": "示例障碍", "trust_state": "refuted"}, ensure_ascii=False),
        encoding="utf-8",
    )
    (base / "blackboard" / "state.json").write_text(
        json.dumps({"schema_version": 1, "last_curated_at": "2026-12-29T00:00:00Z"}, ensure_ascii=False),
        encoding="utf-8",
    )
    (base / "blackboard" / "bounties.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "bounties": [
                    {
                        "id": "bty-test-1",
                        "title": "测试悬赏",
                        "role": "refuter",
                        "status": "open",
                        "priority": "P0",
                        "claimed_by": None,
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (base / "tools" / "registry.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "tools": [
                    {
                        "id": "tool-a",
                        "name": "Tool A",
                        "category": "verification",
                        "status": "active",
                        "repo_url": "https://github.com/ProofMesh-org/ProofMesh-KB-725-1227/tree/main/tools/a",
                    },
                    {
                        "id": "tool-b",
                        "name": "Tool B",
                        "category": "retrieval",
                        "status": "active",
                        "repo_url": "https://github.com/ProofMesh-org/ProofMesh-KB-725-1227/tree/main/tools/b",
                    },
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return base


class BlackboardExternalKbTests(unittest.TestCase):
    def test_overview_claim_post_curate_and_tools_via_mcp(self) -> None:
        gh = "https://github.com/ProofMesh-org/ProofMesh-KB-725-1227"
        with tempfile.TemporaryDirectory() as td:
            repo = _init_fake_kb_repo(Path(td) / "kb_repo")
            bb = BlackboardStore(repo, github_repo_url=gh)
            app = Research1227App(
                kb_v3_root=repo / "kb" / "v3",
                blackboard=bb,
                telemetry_path=Path(td) / "telemetry.jsonl",
            )

            # 1. MCP tools/list 包含新增 5 个大黑板与工具库接口
            names = {t["name"] for t in TOOL_SPECS}
            for expected in (
                "pm1227_blackboard_overview",
                "pm1227_blackboard_claim",
                "pm1227_blackboard_post",
                "pm1227_blackboard_curate",
                "pm1227_tools_list",
            ):
                self.assertIn(expected, names)

            # 2. overview 只返回核心摘要 + GitHub 链接
            ov_resp = app.handle_jsonrpc(
                {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "pm1227_blackboard_overview", "arguments": {"max_items": 5}}}
            )
            ov = json.loads(ov_resp["result"]["content"][0]["text"])
            self.assertTrue(ov["ok"])
            self.assertEqual(ov["total_formal_cards"], 3)
            self.assertEqual(ov["blackboard_url"], f"{gh}/blob/main/BLACKBOARD.md")
            self.assertEqual(ov["pillars_lemmas"][0]["github_url"], f"{gh}/blob/main/kb/v3/lemmas/lemma-demo.json")
            self.assertEqual(ov["deadend_tombstones"][0]["github_url"], f"{gh}/blob/main/kb/v3/barriers/bar-demo.json")

            # 3. 悬赏异步认领 + 防重复撞单
            c_ok = app.call_tool(
                "pm1227_blackboard_claim",
                {"bounty_id": "bty-test-1", "agent_id": "agent-alpha", "role": "refuter"},
            )
            self.assertFalse(c_ok["isError"])
            c_dup = app.call_tool(
                "pm1227_blackboard_claim",
                {"bounty_id": "bty-test-1", "agent_id": "agent-beta", "role": "explorer"},
            )
            self.assertTrue(c_dup["isError"])

            # 4. 投递新卡片强制落盘 _drafts/ 且状态为 draft
            post_res = app.call_tool(
                "pm1227_blackboard_post",
                {
                    "entry_id": "cand-001",
                    "category": "routes",
                    "author_id": "agent-alpha",
                    "goal": "尝试新分桶上界",
                    "findings": "小规模验证可行",
                    "barriers": "未覆盖无界情形",
                    "assumptions": ["M=30"],
                    "evidence": ["exp.py"],
                    "next_steps": ["寻找反例"],
                    "bounty_id": "bty-test-1",
                    "expected_generation": json.loads(c_ok["content"][0]["text"])["bounty"]["claim_generation"],
                },
            )
            self.assertFalse(post_res["isError"])
            post_data = json.loads(post_res["content"][0]["text"])
            self.assertEqual(post_data["trust_state"], "draft")
            self.assertEqual(post_data["path"], "kb/v3/_drafts/cand-001.json")
            self.assertTrue((repo / "kb" / "v3" / "_drafts" / "cand-001.json").is_file())
            self.assertFalse((repo / "kb" / "v3" / "routes" / "cand-001.json").exists())

            # 5. 编辑部擦黑板生成 BLACKBOARD.md（包含 GitHub 索引链接与待复核草稿计数）
            cur_res = app.call_tool(
                "pm1227_blackboard_curate",
                {"editor_id": "editor-1", "note": "周期修剪"},
            )
            self.assertFalse(cur_res["isError"])
            cur_data = json.loads(cur_res["content"][0]["text"])
            self.assertEqual(cur_data["draft_queue_count"], 1)
            bb_md = (repo / "BLACKBOARD.md").read_text(encoding="utf-8")
            self.assertIn(f"{gh}/blob/main/kb/v3/lemmas/lemma-demo.json", bb_md)
            self.assertIn("agent-alpha", bb_md)
            self.assertIn("周期修剪", bb_md)

            # 6. 工具库按分类过滤
            t_res = app.call_tool("pm1227_tools_list", {"category": "verification"})
            self.assertFalse(t_res["isError"])
            t_data = json.loads(t_res["content"][0]["text"])
            self.assertEqual(t_data["count"], 1)
            self.assertEqual(t_data["tools"][0]["id"], "tool-a")

    def test_post_refuses_overwrite_formal_card(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _init_fake_kb_repo(Path(td) / "kb_repo")
            bb = BlackboardStore(repo)
            with self.assertRaises(FileExistsError):
                bb.post_card(
                    entry_id="lemma-demo",
                    category="lemmas",
                    author_id="agent-x",
                    goal="覆盖测试",
                    findings="不应成功",
                    barriers="无",
                )


if __name__ == "__main__":
    unittest.main()
