# ProofMesh-Bench-725 独立隔离联网测试服务使用指南

> **为什么单独开一个测试服务？**  
> 本服务纯 Python 标准库实现（`sqlite3` + `ThreadingHTTPServer`），**100% 独立于现有正式服 `proofmesh.goldbach.tech` 与测试服 `proofmesh.dwknowledge.cloud`**，无需 PostgreSQL、不修改生产配置、不影响任何在线成员，同时完整兼容 `/api/v4/projects` 契约与 `contracts/pm-bridge/client.py`。

---

## 1. 一分钟启动（数据目录必须在 Git 工作树之外）

```sh
export PM725_TEST_DIR=/path/outside/git/pm725-online-server

# 1) 初始化独立库、随机多角色令牌文件与公开盲题工单
#    安全硬门：--seed-pack 只接受 pm-blind/public-pack/v1，
#    误传 sealed_bundle.json 或含 answer/salt/proof_body 的文件会被当场拒收！
python3 -m research.swarm.standalone_v4_test_server init \
  --data-dir "$PM725_TEST_DIR" \
  --project-id pm725-online-e1 \
  --seed-pack /path/outside/git/pm725_graded10_public/pack.json \
  --arms arm_a,arm_b,arm_c

# 2) 启动服务（默认仅监听本机回环 127.0.0.1:18787）
python3 -m research.swarm.standalone_v4_test_server serve \
  --data-dir "$PM725_TEST_DIR" \
  --host 127.0.0.1 \
  --port 18787
```

初始化会在 `$PM725_TEST_DIR/tokens.json` 中生成 6 个隔离测试身份（**控制台不打印明文，严禁入 Git 或发公开群**）：
- `planner-lead` / `reviewer-1` / `reviewer-2`（复核者，必须与提交者不同人）
- `prover-arm-a` / `prover-arm-b` / `prover-arm-c`（A/B/C 三臂参测提交者）

---

## 2. 如何让异地协作者联网接入（零侵入三种方式）

1. **同局域网**：启动时将 `--host` 设为内网 IP（如 `192.168.x.x`），不要暴露到无 TLS 的公网端口；
2. **Tailscale 组网（推荐）**：绑定本机 Tailscale IP（`100.x.y.z`），天然加密、仅白名单成员可达；
3. **临时 HTTPS 隧道**：保持 `--host 127.0.0.1 --port 18787`，另开终端运行：
   ```sh
   cloudflared tunnel --url http://127.0.0.1:18787
   ```
   将生成的 `https://*.trycloudflare.com` 地址与对应角色的单一 Token 私发给参测者（`PMBridgeClient` 允许 `https://` 或回环 `http://127.0.0.1`）。

---

## 3. 实时脱敏进度榜与安全不变量

```sh
curl -H "Authorization: Bearer <YOUR_TOKEN>" \
  "http://127.0.0.1:18787/api/v4/scoreboard?project_id=pm725-online-e1"
```

内建硬不变量：
- 全部写操作校验具名 Bearer Token；
- `request_id` 严格幂等（同内容回放原回执，异内容 `409 request_id_conflict`）；
- 租约轮次 `lease_epoch` 并发互斥，过期自动释放回 `OPEN`；
- 交付正文上限 64 KiB（`413 project_body_too_large`）；
- 禁止同人自审（`403 self_review_forbidden`）；
- 人工 `accepted` 后 `verification_status` 始终保持 `unverified`（绝不越权伪造 `verified`）。

---

## 4. 导出 `responses.json` → 冻结 → 保管端离线评分

测试结束后，从独立测试服一键导出各臂作答：

```sh
for arm in arm_a arm_b arm_c; do
  python3 -m research.swarm.standalone_v4_test_server export-responses \
    --data-dir "$PM725_TEST_DIR" \
    --project-id pm725-online-e1 \
    --arm "$arm" \
    --run-id "online-e1-$arm" \
    --system-id "$arm" \
    --out "$PM725_TEST_DIR/export/$arm/responses.json"

  python3 benchmarks/blind/tools/bridge_lint.py \
    --pack /path/outside/git/pm725_graded10_public/pack.json \
    --responses "$PM725_TEST_DIR/export/$arm/responses.json" \
    --strict

  python3 benchmarks/blind/tools/blind.py freeze \
    --responses "$PM725_TEST_DIR/export/$arm/responses.json" \
    --pack /path/outside/git/pm725_graded10_public/pack.json \
    --out "$PM725_TEST_DIR/export/$arm/frozen.json"
done
```

将各臂 `frozen.json` 哈希先公开锁死，再把 `responses.json` + `frozen.json` 交由保管端运行 `blind.py score` 与 `blind.py verify` 出具最终脱敏对比表。
