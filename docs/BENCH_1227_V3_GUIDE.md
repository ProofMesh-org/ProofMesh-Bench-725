# 1227 数学研究台（V3.0）轻量化接入指南

> 适用分支：`dev`（与旧版 `parity-725` 根 `bench.json` 及证明台 `lean4-proof` 完全隔离，可挂载在同一个 ProofMesh v4 项目下并行协同）。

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
从仓库根目录运行 `cargo build --release --locked --manifest-path rust/Cargo.toml -p pm-atlas`。将产物路径写入 `PM_ATLAS_BIN`，或把产物所在目录加入 `PATH`。以下示例中的 `<repo-root>` 和 `<toolchain-bin>` 分别替换为本机仓库根目录和工具链可执行文件目录。

若 Windows 上存在链接器冲突，可使用 GNU 工具链和 ASCII 构建路径。
```powershell
$env:PATH = "<toolchain-bin>;" + $env:PATH
$env:CARGO_TARGET_DIR = "$env:TEMP\pm725_v3_target"
cargo +stable-x86_64-pc-windows-gnu build --release --locked --manifest-path rust/Cargo.toml -p pm-atlas
```
常驻模式（二选一）：
- **长连接 stdio（推荐用于 MCP / 本地嵌入）**：
  `pm-atlas serve --kb-root kb/v3 --stdio`
- **仅回环 HTTP（拒绝非 `127.0.0.1` / `[::1]` 地址）**：
  `pm-atlas serve --kb-root kb/v3 --http 127.0.0.1:18790`

### 4. Agent MCP 接入配置示例（7 个轻量核心工具）
```json
{
  "mcpServers": {
    "proofmesh-research-1227": {
      "command": "python",
      "args": ["<repo-root>/contracts/bench-1227/mcp_server.py"],
      "env": {
        "PM_BASE_URL": "https://<proofmesh-host>",
        "PM_TOKEN": "<member-bearer-token>",
        "PM1227_ARTIFACT_ROOT": "<repo-root>/artifacts",
        "PM1227_KB_V3_ROOT": "<repo-root>/kb/v3",
        "PM1227_TELEMETRY_PATH": "<repo-root>/.pm1227_telemetry_calls.jsonl"
      }
    }
  }
}
```

暴露工具清单：
1. `pm1227_atlas_query` — 常驻倒排检索（返回四态 + 严格条件标签 + 1 跳邻居障碍）
2. `pm1227_atlas_refresh` — 增量刷新 `kb/v3/` 与 Lean 语料
3. `pm1227_pm_list_work` — 读取 ProofMesh 工单
4. `pm1227_pm_claim` — 认领租约
5. `pm1227_pm_submit_handoff` — 校验 6 字段交接单 → 本地 outbox + `kb/v3/` → 提交 PM 交付 → 可选同步 `/knowledge`
6. `pm1227_pm_review` — 非作者独立复核（支持 `statement_false=true` 自动补齐 `STATEMENT_FALSE:` 前缀）
7. `pm1227_lean_verify` — 按需 Lean 4.36.0 单测（默认 180s）或三路重放依赖归因

---

## 三、极简 6 字段研究交接单

| 字段 | 说明 | 硬约束 |
|---|---|---|
| `goal` | 本棒要解决的精确数学子问题 | 非空 |
| `findings` | 核心成果、局部引理、反例或工具 | 非空 |
| `assumptions` | 全部依赖前提与参数范围 | 当 `conditionality="unconditional"` 时严禁含实质前提 |
| `evidence` | Lean 声明、复现脚本、输出摘要、引用 | 非空列表 |
| `barriers` | 当前卡死原因与失败边界 | 非空 |
| `next_steps` | 给下一棒的可执行切入点 | 非空列表 |

未知的 `tokens_used_by_task` 保持 `null`。有实测值时填写正整数。提交时请按以下规则准备工件和父项。

- CLI 以交接单 JSON 所在目录为工件根目录。MCP 使用服务端的 `PM1227_ARTIFACT_ROOT`，缺省使用 KB 根目录。路径用 `/` 分隔，禁止绝对路径、点段和链接。提交前按原始字节复算 SHA-256，已有摘要必须一致。
- 交接单及工件不得引用 ATG 或 `openai/math` Family 382–386，包括快照中 ABC 和 ExtendedRiemannHypothesis 的路径和 Lean 模块。
- `parent_ids` 必须指向本地 KB 中唯一的父项，不能成环。无条件交接单的所有祖先都必须已核验且无条件。

## 四、核验与检索结果

Lean 命令按显式参数、`LEAN_COMMAND`、`PM_LEAN_BIN`、`PATH` 的顺序选择。三路重放要求只删除一个声明，缺名诊断必须落在目标声明中，且 Lean 必须能在原声明的类型或证明项中找到直接引用。命令报错、超时或无法确认的替代均保留为 `unverified`。未提供替代时，`verified_irreplaceable` 仅表示本次删除验证了直接依赖，不能据此排除所有其他证明。

`unconditional_only=true` 要求命中项及其 `depends_on`、`parent_ids`、`referenced_decls` 和 `derived_from` 祖先均为 `verified` 且无条件。缺失父项、循环依赖和仅经静态解析的声明均不入选。坏 JSON 会使刷新失败，旧快照继续服务。

查询返回 `direct_hit`、`zero_direct_hits`、`kb_empty` 或 `query_failed`。客户端默认 RPC 超时 30 秒。服务不可达、超时或响应矛盾时返回 `query_failed`。七个工具均可传入 `challenge_id` 和 `artifact_path` 供 JSONL 遥测关联。非检索调用的 `retrieval_status` 为 `null`。

常驻进程将 stdio 单帧（含换行）和 HTTP 请求体限制为 8 MiB。回环 HTTP 最多同时处理 32 个连接，请求头上限 16 KiB，读写超时 10 秒。
