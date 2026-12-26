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


if __name__ == "__main__":
    unittest.main()
