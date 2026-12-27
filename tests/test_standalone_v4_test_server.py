"""端到端单元测试：独立隔离 ProofMesh v4 联网测试服务（纯标准库，0 skip）。"""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from benchmarks.blind.tools import blind as blind_cli
from research.swarm.online_engine_worker import OnlineEngineWorker
from research.swarm import standalone_v4_test_server as srv_mod


def _sample_public_pack() -> dict[str, Any]:
    return {
        "schema": "pm-blind/public-pack/v1",
        "set_id": "srv-unit-pack",
        "split": "calibration",
        "profile": "calibration",
        "include_unqualified": False,
        "commitment_sha256": "a" * 64,
        "item_count": 2,
        "items": [
            {
                "schema": "pm-blind/public-item/v1",
                "item_id": "u-001",
                "license": "MIT",
                "source_version": "unit",
                "task": {
                    "question_id": "bridge-v1",
                    "question": "q",
                    "goal": "4 ≤ N",
                    "context": ["2 ≤ p", "2 ≤ q", "N = p + q", "99 ≤ z_noise"],
                },
            },
            {
                "schema": "pm-blind/public-item/v1",
                "item_id": "u-002",
                "license": "MIT",
                "source_version": "unit",
                "task": {
                    "question_id": "bridge-v1",
                    "question": "q",
                    "goal": "a = c",
                    "context": ["a = b", "b = c", "0 ≤ k_noise"],
                },
            },
        ],
        "pack_sha256": "b" * 64,
    }


def _http_get_json(url: str, token: str) -> tuple[int, dict[str, Any]]:
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}", "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode("utf-8"))


class StandaloneV4ServerTests(unittest.TestCase):
    def test_rejects_sealed_bundle_and_forbidden_keys_on_seed(self) -> None:
        with tempfile.TemporaryDirectory(prefix="pm725-srv-sec-") as td:
            base = Path(td)
            bad = base / "bad.json"
            leaked = _sample_public_pack()
            leaked["items"][0]["answer"] = {"verdict": "derivable"}
            bad.write_text(json.dumps(leaked), encoding="utf-8")
            with self.assertRaises(srv_mod.ServerConfigError):
                srv_mod.init_server_state(
                    data_dir=base / "data",
                    seed_pack_path=bad,
                    allow_in_git=True,
                )

            wrong_schema = base / "sealed.json"
            wrong_schema.write_text(json.dumps({"schema": "pm-blind/sealed-bundle/v1", "items": []}), encoding="utf-8")
            with self.assertRaises(srv_mod.ServerConfigError):
                srv_mod.init_server_state(
                    data_dir=base / "data2",
                    seed_pack_path=wrong_schema,
                    allow_in_git=True,
                )

            # 大小写变体敏感键 + 重复 init 未传 force 拒覆盖
            upper_bad = base / "upper_bad.json"
            u = _sample_public_pack()
            u["items"][0]["task"]["Answer"] = "leak"
            upper_bad.write_text(json.dumps(u), encoding="utf-8")
            with self.assertRaises(srv_mod.ServerConfigError):
                srv_mod.init_server_state(data_dir=base / "data3", seed_pack_path=upper_bad, allow_in_git=True)

            srv_mod.init_server_state(data_dir=base / "data_once", allow_in_git=True)
            with self.assertRaises(srv_mod.ServerConfigError):
                srv_mod.init_server_state(data_dir=base / "data_once", allow_in_git=True)

    def test_refuses_data_dir_inside_git_worktree(self) -> None:
        with self.assertRaises(srv_mod.ServerConfigError):
            srv_mod.assert_not_in_git_dir(ROOT / "tmp_should_fail_in_git")

    def test_full_online_lifecycle_review_scoreboard_and_export(self) -> None:
        with tempfile.TemporaryDirectory(prefix="pm725-srv-e2e-") as td:
            base = Path(td)
            data_dir = base / "srv_data"
            pack_path = base / "pack.json"
            pack_doc = _sample_public_pack()
            # 用真实 blindlib 摘要重算 pack_sha256，确保后续 freeze 能直接通过
            from benchmarks.blind.blindlib.publish import pack_digest
            pack_doc["pack_sha256"] = pack_digest(pack_doc)
            pack_path.write_text(json.dumps(pack_doc, ensure_ascii=False), encoding="utf-8")

            init_info = srv_mod.init_server_state(
                data_dir=data_dir,
                project_id="proj-e2e",
                seed_pack_path=pack_path,
                arms=("arm_a", "arm_c"),
                allow_in_git=True,
            )
            self.assertEqual(init_info["seeded_works"], 4)
            tokens_doc = json.loads((data_dir / "tokens.json").read_text(encoding="utf-8"))
            tok_a = tokens_doc["actors"]["prover-arm-a"]["token"]
            tok_rev = tokens_doc["actors"]["reviewer-1"]["token"]

            app = srv_mod.StandaloneV4App(data_dir / "state.sqlite3")
            httpd = srv_mod.make_http_server(app, host="127.0.0.1", port=0)
            port = httpd.server_address[1]
            url = f"http://127.0.0.1:{port}"
            t = threading.Thread(target=httpd.serve_forever, daemon=True)
            t.start()
            try:
                # 1) 健康检查 & 拉取可认领工单（验证多臂硬隔离：prover-arm-a 只能看见自己的 2 题，不能认领 arm_c）
                st, work_list = _http_get_json(f"{url}/api/v4/projects/proj-e2e/work?claimable=true&limit=10", tok_a)
                self.assertEqual(st, 200)
                self.assertEqual(len(work_list["items"]), 2)
                self.assertTrue(all(w["arm_id"] == "arm_a" for w in work_list["items"]))
                st_iso, _ = _http_get_json(f"{url}/api/v4/projects/proj-e2e/work/arm_c__u-001", tok_a)
                self.assertEqual(st_iso, 404)
                tok_c = tokens_doc["actors"]["prover-arm-c"]["token"]

                # 2) Prover A 用真实 OnlineEngineWorker 完成 u-001 认领 -> 725 求解 -> 投递
                worker_a = OnlineEngineWorker(
                    base_url=url, token=tok_a, actor_id="prover-arm-a", outbox_dir=base / "outbox_a"
                )
                w1 = next(w for w in work_list["items"] if w["work_id"] == "arm_a__u-001")
                run1 = worker_a.run_once(
                    project_id="proj-e2e",
                    work_id=w1["work_id"],
                    work_version=w1["work_version"],
                    expected_epoch=w1["lease_epoch"],
                    request_id="req-a-u001-v1",
                    kind="bridge_candidate",
                    work_spec={"goal": "4 ≤ N", "context": ["2 ≤ p", "2 ≤ q", "N = p + q", "99 ≤ z_noise"]},
                )
                did1 = run1["receipt"]["delivery_id"]
                self.assertEqual(run1["receipt"]["verification_status"], "unverified")

                # 3) 跨臂交付物不可互读（prover-arm-c 读 arm_a 的交付必须返回 404）
                st_cross_del, _ = _http_get_json(f"{url}/api/v4/projects/proj-e2e/deliveries/{did1}", tok_c)
                self.assertEqual(st_cross_del, 404)

                # 4) 幂等重放：resume_outbox 或相同 request_id 不会报错；同人自审必须 403
                with self.assertRaises(worker_a.BridgeError) as self_err:
                    worker_a.peer_review_delivery(project_id="proj-e2e", delivery_id=did1, decision="accepted", note="no")
                self.assertEqual(self_err.exception.error_code, "self_review_forbidden")

                # 4) 异人复核先退回 needs_revision -> work_version 升至 2 -> 重新认领提交 -> accepted
                rev = OnlineEngineWorker(
                    base_url=url, token=tok_rev, actor_id="reviewer-1", outbox_dir=base / "outbox_rev"
                )
                r1 = rev.peer_review_delivery(
                    project_id="proj-e2e", delivery_id=did1, decision="needs_revision",
                    note="请补充说明", expected_content_sha256=run1["receipt"]["content_sha256"],
                )
                self.assertEqual(r1["review_status"], "needs_revision")
                self.assertEqual(r1["verification_status"], "unverified")

                st2, w1_after = _http_get_json(f"{url}/api/v4/projects/proj-e2e/work/arm_a__u-001", tok_a)
                self.assertEqual(st2, 200)
                self.assertEqual(w1_after["status"], "OPEN")
                self.assertEqual(w1_after["work_version"], 2)

                run2 = worker_a.run_once(
                    project_id="proj-e2e",
                    work_id="arm_a__u-001",
                    work_version=w1_after["work_version"],
                    expected_epoch=w1_after["lease_epoch"],
                    request_id="req-a-u001-v2",
                    kind="bridge_candidate",
                    work_spec={"goal": "4 ≤ N", "context": ["2 ≤ p", "2 ≤ q", "N = p + q", "99 ≤ z_noise"]},
                )
                r2 = rev.peer_review_delivery(
                    project_id="proj-e2e", delivery_id=run2["receipt"]["delivery_id"], decision="accepted",
                    note="复核通过", expected_content_sha256=run2["receipt"]["content_sha256"],
                )
                self.assertEqual(r2["review_status"], "accepted")
                self.assertEqual(r2["verification_status"], "unverified")

                # 5) 实时脱敏进度榜
                st_sb, sb = _http_get_json(f"{url}/api/v4/scoreboard?project_id=proj-e2e", tok_rev)
                self.assertEqual(st_sb, 200)
                self.assertEqual(sb["by_arm"]["arm_a"]["accepted"], 1)
                self.assertEqual(sb["by_arm"]["arm_a"]["verified"], 0)

                # 6) 导出 responses.json 并衔接 blind.py freeze
                exp_path = base / "export_a" / "responses.json"
                exp_info = srv_mod.export_arm_responses(
                    db_path=data_dir / "state.sqlite3",
                    project_id="proj-e2e",
                    arm_id="arm_a",
                    run_id="e2e-run-a",
                    system_id="arm_a",
                    out_path=exp_path,
                    model_id="mock-model",
                )
                self.assertEqual(exp_info["count"], 2)
                frozen_path = base / "export_a" / "frozen.json"
                from benchmarks.blind.blindlib.freeze import freeze_responses
                frozen = freeze_responses(
                    json.loads(exp_path.read_text(encoding="utf-8")),
                    pack_doc,
                )
                self.assertEqual(frozen["response_count"], 2)
                frozen_path.write_text(json.dumps(frozen), encoding="utf-8")
            finally:
                httpd.shutdown()
                httpd.server_close()
                app.close()

    def test_mcp_stdio_and_http_blind_window_and_role_isolation(self) -> None:
        import subprocess
        from benchmarks.blind.blindlib.publish import pack_digest

        with tempfile.TemporaryDirectory(prefix="pm725-mcp-e2e-") as td:
            base = Path(td)
            data_dir = base / "srv_data"
            export_dir = base / "export"
            pack_path = base / "pack.json"
            pack_doc = _sample_public_pack()
            pack_doc["pack_sha256"] = pack_digest(pack_doc)
            pack_path.write_text(json.dumps(pack_doc, ensure_ascii=False), encoding="utf-8")

            info = srv_mod.init_server_state(
                data_dir=data_dir,
                project_id="proj-mcp",
                seed_pack_path=pack_path,
                arms=("arm_a", "arm_b", "arm_c"),
                blind_window=True,
                allow_in_git=True,
            )
            self.assertEqual(info["seeded_works"], 6)
            tokens_doc = json.loads((data_dir / "tokens.json").read_text(encoding="utf-8"))
            tok_plan = tokens_doc["actors"]["planner-lead"]["token"]
            tok_rev = tokens_doc["actors"]["reviewer-1"]["token"]
            tok_a = tokens_doc["actors"]["prover-arm-a"]["token"]
            tok_c = tokens_doc["actors"]["prover-arm-c"]["token"]
            self.assertTrue(Path(info["single_token_files"]["prover-arm-c"]).is_file())

            # 1) 角色隔离、禁覆写、盲窗、CRLF 摘要归一化与 scoreboard 作用域
            app = srv_mod.StandaloneV4App(data_dir / "state.sqlite3")
            httpd = srv_mod.make_http_server(
                app, host="127.0.0.1", port=0, project_id="proj-mcp", pack_doc=pack_doc, export_dir=export_dir
            )
            port = httpd.server_address[1]
            url = f"http://127.0.0.1:{port}"
            t = threading.Thread(target=httpd.serve_forever, daemon=True)
            t.start()
            try:
                def post_json(path: str, token: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
                    req = urllib.request.Request(
                        url + path,
                        data=json.dumps(payload).encode("utf-8"),
                        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                        method="POST",
                    )
                    try:
                        with urllib.request.urlopen(req, timeout=10) as r:
                            return r.status, json.loads(r.read().decode("utf-8"))
                    except urllib.error.HTTPError as e:
                        return e.code, json.loads(e.read().decode("utf-8"))

                # 禁止覆写已有项目
                st_ow, ow_err = post_json("/api/v4/projects", tok_plan, {"project_id": "proj-mcp", "title": "hack"})
                self.assertEqual(st_ow, 409)
                self.assertEqual(ow_err["error"], "project_already_exists")

                # reviewer 不能 claim 工单，也不能在 blind_window submitting 期偷看交付
                st_rc, rc_err = post_json("/api/v4/projects/proj-mcp/work/arm_a__u-001/claim", tok_rev, {"work_version": 1, "expected_epoch": 0})
                self.assertEqual(st_rc, 403)
                self.assertEqual(rc_err["error"], "prover_required")
                st_rd, rd_err = _http_get_json(f"{url}/api/v4/projects/proj-mcp/deliveries", tok_rev)
                self.assertEqual(st_rd, 403)
                self.assertEqual(rd_err["error"], "blind_window_active")

                # prover 的 scoreboard 仅包含自己的 arm
                st_sb_a, sb_a = _http_get_json(f"{url}/api/v4/scoreboard?project_id=proj-mcp", tok_a)
                self.assertEqual(st_sb_a, 200)
                self.assertEqual(list(sb_a["by_arm"].keys()), ["arm_a"])
                self.assertEqual(sb_a["total_works"], 2)

                # HTTP /mcp 完整流程：initialize -> claim -> lint 拦截（不锁单）-> submit 合规锁单
                st_init, r_init = post_json("/mcp", tok_c, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}})
                self.assertEqual(st_init, 200)
                self.assertEqual(r_init["result"]["serverInfo"]["name"], srv_mod.MCP_SERVER_NAME)

                st_cl, r_cl = post_json("/mcp", tok_c, {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "pm725_claim_item", "arguments": {"item_id": "u-001"}}})
                self.assertEqual(st_cl, 200)
                self.assertFalse(r_cl["result"]["isError"])

                # 故意传带标签的 premise，应被拦截且工单仍为 LEASED（未锁死）
                bad_resp = {
                    "schema": "pm-blind/response/v1",
                    "item_id": "u-001",
                    "status": "answered",
                    "verdict": "derivable",
                    "bridge": {"premises": ["h_p : 2 ≤ p", "2 ≤ q"], "conclusion": "4 ≤ N"},
                    "reason_code": None,
                    "explanation": "bad label",
                    "usage": {"model_id": "m1", "tokens_used": 100, "tokens_estimated": None, "duration_ms": None},
                }
                _, r_bad = post_json("/mcp", tok_c, {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "pm725_submit_response", "arguments": {"item_id": "u-001", "response": bad_resp}}})
                self.assertTrue(r_bad["result"]["isError"])
                self.assertIn("lint_failed_work_not_locked", r_bad["result"]["content"][0]["text"])

                # 修正为裸命题后再提交 -> 成功锁单，且服务端自动补齐 duration_ms
                good_resp = dict(bad_resp, bridge={"premises": ["2 ≤ p", "2 ≤ q", "N = p + q"], "conclusion": "4 ≤ N"}, explanation="ok")
                _, r_good = post_json("/mcp", tok_c, {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "pm725_submit_response", "arguments": {"item_id": "u-001", "response": good_resp}}})
                self.assertFalse(r_good["result"]["isError"])
                good_body = json.loads(r_good["result"]["content"][0]["text"])
                self.assertTrue(good_body["locked"])

                # 再次提交必须拒收（不可刷分）
                _, r_again = post_json("/mcp", tok_c, {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "pm725_submit_response", "arguments": {"item_id": "u-001", "response": good_resp}}})
                self.assertTrue(r_again["result"]["isError"])

                # 切换到 reviewing 后 reviewer 可读取交付
                st_ph, _ = post_json("/api/v4/projects/proj-mcp/phase", tok_plan, {"phase": "reviewing"})
                self.assertEqual(st_ph, 200)
                st_rd2, rd2 = _http_get_json(f"{url}/api/v4/projects/proj-mcp/deliveries", tok_rev)
                self.assertEqual(st_rd2, 200)
                self.assertEqual(len(rd2["items"]), 1)

                # CRLF 提交应按 LF 归一化计算 content_sha256
                st_ca, ca = post_json("/api/v4/projects/proj-mcp/work/arm_a__u-002/claim", tok_a, {"work_version": 1, "expected_epoch": 0})
                self.assertEqual(st_ca, 200)
                crlf_content = json.dumps({"schema": "pm-blind/response/v1", "item_id": "u-002", "status": "refused", "verdict": None, "bridge": None, "reason_code": None, "explanation": "skip", "usage": {"model_id": "m1", "tokens_used": None, "tokens_estimated": None, "duration_ms": 12}}) + "\r\n"
                st_da, da = post_json(
                    "/api/v4/projects/proj-mcp/work/arm_a__u-002/deliveries",
                    tok_a,
                    {
                        "work_version": ca["work_version"],
                        "lease_epoch": ca["lease_epoch"],
                        "request_id": "req-crlf-1",
                        "kind": "bridge_candidate",
                        "input_fingerprint": "sha256:" + "0" * 64,
                        "config_sha256": "0" * 64,
                        "evidence_level": "mcp_blind_response",
                        "content": crlf_content,
                    },
                )
                self.assertEqual(st_da, 200)
                self.assertEqual(da["content_sha256"], srv_mod._sha256_text(crlf_content.replace("\r\n", "\n")))

                # 2) mcp-stdio 子进程实测：提交 u-002 并一键 export + freeze arm_c
                msgs = [
                    {"jsonrpc": "2.0", "id": 10, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
                    {"jsonrpc": "2.0", "method": "notifications/initialized"},
                    {
                        "jsonrpc": "2.0",
                        "id": 11,
                        "method": "tools/call",
                        "params": {
                            "name": "pm725_submit_response",
                            "arguments": {
                                "item_id": "u-002",
                                "response": {
                                    "schema": "pm-blind/response/v1",
                                    "item_id": "u-002",
                                    "status": "answered",
                                    "verdict": "derivable",
                                    "bridge": {"premises": ["a = b", "b = c"], "conclusion": "a = c"},
                                    "reason_code": None,
                                    "explanation": "transitivity",
                                    "usage": {"model_id": "m1", "tokens_used": 80, "tokens_estimated": None, "duration_ms": 50},
                                },
                            },
                        },
                    },
                    {
                        "jsonrpc": "2.0",
                        "id": 12,
                        "method": "tools/call",
                        "params": {
                            "name": "pm725_export_and_freeze_arm",
                            "arguments": {"run_id": "mcp-run-c", "system_id": "arm-c", "model_id": "m1"},
                        },
                    },
                ]
                proc = subprocess.run(
                    [
                        sys.executable,
                        "-m",
                        "research.swarm.standalone_v4_test_server",
                        "mcp-stdio",
                        "--data-dir",
                        str(data_dir),
                        "--project-id",
                        "proj-mcp",
                        "--token-file",
                        info["single_token_files"]["prover-arm-c"],
                        "--pack",
                        str(pack_path),
                        "--export-dir",
                        str(export_dir),
                    ],
                    cwd=str(ROOT),
                    input="\n".join(json.dumps(m) for m in msgs) + "\n",
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    timeout=20,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                lines = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
                self.assertEqual(len(lines), 3)  # notification 无响应
                exp_payload = json.loads(lines[2]["result"]["content"][0]["text"])
                self.assertEqual(exp_payload["response_count"], 2)
                self.assertTrue(Path(exp_payload["frozen_path"]).is_file())
                self.assertTrue(Path(exp_payload["timing_audit_path"]).is_file())

                # 3) export_arm_responses 对 needs_revision 未重交的旧交付标 timeout、保留 refused
                exp_a = srv_mod.export_arm_responses(
                    db_path=data_dir / "state.sqlite3",
                    project_id="proj-mcp",
                    arm_id="arm_a",
                    run_id="r-a",
                    system_id="arm-a",
                    out_path=export_dir / "arm_a" / "responses.json",
                    allow_in_git=True,
                )
                doc_a = json.loads(Path(exp_a["out_path"]).read_text(encoding="utf-8"))
                by_id = {x["item_id"]: x for x in doc_a["responses"]}
                self.assertEqual(by_id["u-001"]["status"], "timeout")
                self.assertEqual(by_id["u-002"]["status"], "refused")
            finally:
                httpd.shutdown()
                httpd.server_close()
                app.close()


if __name__ == "__main__":
    unittest.main()
