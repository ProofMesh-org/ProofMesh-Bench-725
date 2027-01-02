# ProofMesh-Bench-LAMPAS 独立隔离 MCP / v4 盲测服务使用指南

> **为什么使用独立 MCP 盲测服？**
> 本服务纯 Python 标准库实现（`sqlite3` + `ThreadingHTTPServer` + `secrets`），**100% 独立于正式服 `proofmesh.goldbach.tech` 与 Staging `proofmesh.dwknowledge.cloud`**，无需 PostgreSQL 或公网隧道，同时提供 **标准 MCP 协议（`mcp-stdio` + HTTP `POST /mcp`）** 与 **`/api/v4/projects` 契约**。

---

## 1. 一分钟初始化（数据目录必须在 Git 工作树之外）

```sh
export PM725_TEST_DIR=/path/outside/git/pm725-mcp-server
export PM725_PACK=/path/outside/git/pm725_graded10_tester_pack/pack.json

# 注意：--seed-pack 只接受纯净公开包 pm-blind/public-pack/v1，
# 严禁向候选方分发含题型计数的 commitment.json，误传 sealed_bundle.json 会被当场拒收！
python3 -m research.swarm.standalone_v4_test_server init \
  --data-dir "$PM725_TEST_DIR" \
  --project-id pm725-online-e1 \
  --seed-pack "$PM725_PACK" \
  --arms arm_a,arm_b,arm_c \
  --blind-window
```

初始化会生成：
- `$PM725_TEST_DIR/state.sqlite3`（WAL + `busy_timeout=5000` + 显式事务 + `claim_to_submit_ms` 服务端实测计时）
- `$PM725_TEST_DIR/tokens.json`（总表，仅限 Host 保管，**严禁入 Git 或给任何参测子代理**）
- `$PM725_TEST_DIR/tokens/<actor_id>.token`（单角色隔离令牌文件：每个参测臂仅挂载自己的那一份）

---

## 2. 推荐模式：MCP `mcp-stdio` 直挂（零隧道）

将对应臂的单角色令牌文件分别挂给 3 个独立上下文的子代理（Codex / Claude Code / Antigravity / Cursor）：

```json
{
  "mcpServers": {
    "pm725-arm-a": {
      "command": "python3",
      "args": [
        "-m", "research.swarm.standalone_v4_test_server", "mcp-stdio",
        "--data-dir", "/path/outside/git/pm725-mcp-server",
        "--project-id", "pm725-online-e1",
        "--token-file", "/path/outside/git/pm725-mcp-server/tokens/prover-arm-a.token",
        "--pack", "/path/outside/git/pm725_graded10_tester_pack/pack.json",
        "--export-dir", "/path/outside/git/pm725-mcp-server/export"
      ]
    }
  }
}
```

提供的 6 个 MCP 工具：
1. `pm725_list_items`：仅列出本臂工单；
2. `pm725_claim_item`：认领工单、启动服务端计时并返回公开题面与裸命题规范；
3. `pm725_lint_response`：无副作用预检（schema + `bridge_lint --strict`）；
4. `pm725_submit_response`：先预检后锁单（格式不合规拒收且**不锁单**；合规后原子写入 `SUBMITTED` 不可重刷）；
5. `pm725_get_arm_status`：仅返回本臂自身进度；
6. `pm725_export_and_freeze_arm`：一键导出 `responses.json`、`timing_audit.json` 与 `frozen.json`（含 SHA-256）。

---

## 3. 可选模式：HTTP `/api/v4/projects` + `POST /mcp`

```sh
python3 -m research.swarm.standalone_v4_test_server serve \
  --data-dir "$PM725_TEST_DIR" \
  --project-id pm725-online-e1 \
  --pack "$PM725_PACK" \
  --host 127.0.0.1 \
  --port 18787
```

健康检查地址为 **`/api/health`**（支持 `GET`/`HEAD`）。所有写操作与 `/mcp` 均校验 `Authorization: Bearer <TOKEN>`（区分大小写）。Windows 上请收紧 `$PM725_TEST_DIR` 目录 ACL（仅 `chmod 0o600` 在 NTFS 上不隔离本地其他账户）。

---

## 4. 安全与盲窗不变量

- `planner` / `reviewer` / `prover-arm-{a,b,c}` 角色严格分离；
- 启用 `--blind-window` 后，`submitting` 阶段禁止 `reviewer` 查阅交付正文或提前发 `needs_revision`；全部冻结后由 `planner` 调用 `POST /api/v4/projects/{p}/phase`（`{"phase":"reviewing"}`）开放复核；
- `claim` / `deliveries` 严格要求 `role == "prover"` 且 `work.arm_id == actor.arm_id`；
- `scoreboard` 对 `prover` 仅返回本臂计数；
- `content` 入库前统一将 `\r\n` 规范化为 `\n` 后计算 `content_sha256`；
- 人工 `accepted` 后 `verification_status` 始终保持 `unverified`（绝不伪造 `verified`）。
