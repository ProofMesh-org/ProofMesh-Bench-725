# 1227 数学研究台（V3.0）轻量化接入指南

> 适用分支：`bench/1227-research-v3`（与旧版 `parity-725` 根 `bench.json` 及证明台 `lean4-proof` 完全隔离，可挂载在同一个 ProofMesh v4 项目下并行协同）。

---

## 一、定位与职责边界

| 工作台 | `bench_id` | 清单路径 | 核心职责 |
|---|---|---|---|
| 旧版基线（跨仓 CI 锁定） | `parity-725` (`0.1.0`) | `bench.json`（**只读勿动**） | 维持 ProofMesh `workbenches-v1.json` 回归兼容 |
| 证明台（ProofMesh-Bench-Lean4） | `lean4-proof` (`0.1.0`) | 独立仓库 | 叶子定理形式化与分解胶水证明 |
| **1227 研究台（V3.0）** | **`research-1227` (`3.0.0`)** | `contracts/bench-1227/bench.json` | 轻量化多 Agent 科研接力、障碍账本、知识检索与跨台交接 |

**同一项目并存方式**：在 ProofMesh `/api/v4/projects/{project_id}` 下分别调用 `PUT /benches/research-1227` 和 `PUT /benches/lean4-proof` 绑定即可；两个工作台互相独立启停，并可通过 `source` / `sources[]` 引用彼此**已接受（`accepted`）**的交付版本。

---

## 二、快速启动与接入

### 1. 本地校验清单
```powershell
python contracts/bench-1227/workbench_cli.py validate-manifest contracts/bench-1227/bench.json --bench-id research-1227
```

### 2. 绑定到 ProofMesh v4 项目（先 `dry-run` 预演）
```powershell
$env:PM_BASE_URL = "https://<proofmesh-host>"
$env:PM_TOKEN    = "<member-bearer-token>"
python contracts/bench-1227/workbench_cli.py bind --project alpha --dry-run
```
确认输出无误后去掉 `--dry-run` 正式绑定。

### 3. 编译并启动 Rust 常驻检索引擎 `pm-atlas`
下例中的 `<toolchain-bin>` 和 `<repo-root>` 分别替换为本机工具链目录和仓库根目录。

Windows 本机需使用 `gnu` 工具链 + ASCII `CARGO_TARGET_DIR`（避免 `hermes/git/usr/bin/link.exe` 冲突与非 ASCII 路径报错）：
```powershell
$env:PATH = "<toolchain-bin>;" + $env:PATH
$env:CARGO_TARGET_DIR = "$env:TEMP\pm725_v3_target"
cargo +stable-x86_64-pc-windows-gnu build --release --manifest-path rust/Cargo.toml -p pm-atlas
```
常驻模式（二选一）：
- **长连接 stdio（推荐用于 MCP / 本地嵌入）**：
  `pm-atlas serve --kb-root kb/v3 --stdio`
- **仅回环 HTTP（拒绝非 `127.0.0.1` / `[::1]` 地址）**：
  `pm-atlas serve --kb-root kb/v3 --http 127.0.0.1:18790`

### 4. Agent MCP 接入配置示例（10 个轻量核心工具）
```json
{
  "mcpServers": {
    "proofmesh-research-1227": {
      "command": "python",
      "args": ["<repo-root>/contracts/bench-1227/mcp_server.py"],
      "env": {
        "PM_BASE_URL": "https://<proofmesh-host>",
        "PM_TOKEN": "<member-bearer-token>",
        "PM1227_KB_V3_ROOT": "<repo-root>/kb/v3",
        "PM1227_TELEMETRY_PATH": "<repo-root>/.pm1227_telemetry_calls.jsonl"
      }
    }
  }
}
```

暴露工具清单（10 个轻量核心工具，零重型引擎依赖）：
1. `pm1227_atlas_query` — 常驻倒排检索（返回四态可信度、`needs_recheck` 失活标记与 1 跳邻居障碍，默认屏蔽草稿）
2. `pm1227_atlas_refresh` — 增量刷新 `kb/v3/` 与 Lean 语料（跳过 `_drafts/`，无变更短路，返回真实端到端耗时）
3. `pm1227_pm_list_work` — 读取 ProofMesh 工单列表
4. `pm1227_pm_get_work` — 读取工单完整详情（含 `spec` / `source` / `sources[]` / `events`）
5. `pm1227_pm_get_delivery` — 读取上游交付原文与复核状态（支持零聊天记录接棒）
6. `pm1227_pm_create_work` — 创建或派生工单（支持单来源或最多 64 项 `sources[]` 多合一，可跨研究台/证明台）
7. `pm1227_pm_claim` — 认领租约
8. `pm1227_pm_submit_handoff` — 校验 6 字段交接单（强制 `draft`），**先提交 ProofMesh 成功后落盘 `kb/v3/_drafts/`**，严禁未复核写入正式知识库
9. `pm1227_pm_review` — 非作者独立复核；传入 `entry_id` 时按复核/Lean 标准公理回执晋级为 `reviewed` / `verified` / `refuted` 入正式 `kb/v3/`
10. `pm1227_lean_verify` — 按需 Lean 4.36.0 单测（默认 180s）或三路重放依赖归因

Lean 命令依次取显式参数、`LEAN_COMMAND`（完整命令，如 `lake env lean --stdin`）、`PM_LEAN_BIN`（可执行文件路径，可含空格）和 `PATH` 中的 `lean`。后两项自动附加 `--stdin`。未找到时返回 `unverified` 和 `lean_missing`，不启动子进程。

三路重放只在删除单个声明、缺名诊断位于目标声明内、且 Lean 确认目标类型或证明项直接引用该常量时归因。未提供替代时，`verified_irreplaceable` 仅确认这次直接依赖，不能排除其他证明。提供的替代通过核验才返回 `replaceable_wrapper`。替代失败、删除诊断截断或出现无关错误均返回 `unverified`。

---

## 三、四态可信度隔离与依赖失活传播

| 状态 (`trust_state`) | 产生来源 | 默认可否检索 | 可否满足 `unconditional_only` |
| --- | --- | :---: | :---: |
| `draft` | Agent 经 ProofMesh 提交后暂存 `_drafts/` | ❌ | ❌ |
| `reviewed` | 非作者人工复核接受（无 Lean 内核回执） | ✅ | ❌ |
| `verified` | 非作者接受 + Lean `kernel_checked`（仅标准公理） | ✅ | ✅（且未失活、无前提） |
| `refuted` | 经 `STATEMENT_FALSE:` 退回或被确认反驳 | ✅（作避坑资料） | ❌ |

- **依赖失活传播**：上游节点变为 `refuted` 或被已复核/已核验文档的 `refutes` 边指向时，`pm-atlas` 后台自动沿 `depends_on` / `derived_from` 反向传递标记下游 `needs_recheck=true` 并附 `invalidated_by`（也可通过 `impact` RPC / `POST /impact` 精确排查受影响子树）。
- **检索准确度评测**：构建完真实标注集后执行：
  `pm-atlas eval-retrieval --kb-root kb/v3 --eval <eval_suite.json>`

---

## 四、极简 6 字段研究交接单

| 字段 | 说明 | 硬约束 |
|---|---|---|
| `goal` | 本棒要解决的精确数学子问题 | 非空 |
| `findings` | 核心成果、局部引理、反例或工具 | 非空 |
| `assumptions` | 全部依赖前提与参数范围 | 当 `conditionality="unconditional"` 时严禁含实质前提 |
| `evidence` | Lean 声明、复现脚本、输出摘要、引用 | 非空列表 |
| `barriers` | 当前卡死原因与失败边界 | 非空 |
| `next_steps` | 给下一棒的可执行切入点 | 非空列表 |

其余元数据（`artifact_hashes`、`author_id`、`model_id`、`wall_clock_ms`、`tokens_used_by_task` 等）自动记录；未知 Token 严格保持 `null`。
