<img src="assets/lampas.jpg" align="right" width="118" alt="LAMPAS">

# ProofMesh-Bench-LAMPAS · 科研协作工作台 V3.0

[ProofMesh](https://github.com/ProofMesh-org/ProofMesh) · [研究知识库](https://github.com/ProofMesh-org/ProofMesh-KB-LAMPAS) · [科研大黑板](https://github.com/ProofMesh-org/ProofMesh-KB-LAMPAS/blob/main/BLACKBOARD.md)

面向**哥德巴赫猜想（1+1）与奇偶性障碍研究**的轻量化多 Agent 协作工作台底座。

依据 [#102 (`LAMPAS 修正案 · v3.0`)](https://github.com/ProofMesh-org/ProofMesh-Bench-LAMPAS/issues/102)，仓库已从 V2.2 的预组装决策引擎模式重构为**极简中立基座**：工作流、权限、租约与复核复用 ProofMesh `/api/v4/projects`；本仓聚焦 **6 字段研究交接单 + `kb/v3/` 版本化知识仓 + Rust 常驻倒排增量检索（`pm-atlas`）+ Lean 4.36.0 三路重放核验**。

## 活跃仓库结构

| 路径 | 层级 | 职责 |
| --- | --- | --- |
| `rust/crates/pm-atlas` | **默认核心** | Rust 常驻倒排增量检索引擎（`serve --stdio` / 回环 `--http`，`100k / 20 并发 P95 < 5ms`） |
| `rust/crates/pm-barrier-ledger` | **默认核心** | 固定摘要的 351 条奇偶障碍与失败路线账本 |
| `contracts/pm-bridge/` | **默认核心** | 零外部依赖 ProofMesh `/api/v4/projects` 薄 HTTP 桥接与 `BenchManifest` 校验 |
| `contracts/bench-1227/` | **默认核心** | `research-1227` v3.0.0 清单、6 字段交接单、常驻检索客户端、7 工具 MCP Server、CLI 与 Lean 三路重放 |
| `kb/` & `kb/v3/` | **核心资产** | 旧版分片库（`validate_kb.py`）与 V3.0 十类科研知识仓（`problems/` … `handoffs/`） |
| `tests/` | **核心快检** | 5 份无冗余核心与架构防回流测试（含真实 Lean 4.36.0 校验） |
| `rust/crates/pm-math-core` | 可选插件 | Goldbach 数值算核插件（按需构建，不在 `default-members`） |
| `rust/crates/pm-parity-lab` | 可选插件 | 奇偶墙数值探针插件（维持根 `bench.json` 跨仓兼容性） |

> V2.2 全部遗留代码（原 `research/`、`pm-parity-daemon`、`pm-success-miner`、`contracts/runner-v1`、`examples/feedback_gap_demo.py` 及 41 份旧测试，共约 7.8 万行）已从工作区物理移除，并在 Git 标签 `archive/v2.2-final`（`246e88c`）永久留档，可通过 `git checkout archive/v2.2-final` 随时回溯。  
> 根目录 `bench.json`（`parity-725` v0.1.0，SHA-256 锁定）与 `examples/request.json` 保持只读，确保 ProofMesh 跨仓 CI `tests/cross_repo/workbenches-v1.json` 兼容。  
> 1227 研究台独立使用 `contracts/bench-1227/bench.json`（`research-1227` v3.0.0），可与证明台 `ProofMesh-Bench-Lean4` 绑定在同一个 ProofMesh 项目下并行协同。

## 快速验证与接入

详见 [docs/BENCH_1227_V3_GUIDE.md](docs/BENCH_1227_V3_GUIDE.md)。

```sh
# 1. 核心 Rust 检查、测试与 10 万条 / 20 并发压测（默认仅编译 pm-atlas + pm-barrier-ledger）
cargo fmt --manifest-path rust/Cargo.toml --all -- --check
cargo clippy --locked --manifest-path rust/Cargo.toml -p pm-atlas -p pm-barrier-ledger --all-targets -- -D warnings
cargo test --locked --manifest-path rust/Cargo.toml
cargo run --release --locked --manifest-path rust/Cargo.toml -p pm-atlas -- bench-resident --entries 100000 --concurrency 20 --queries-per-thread 50

# 2. 知识库校验与 5 份核心 Python 套件
python3 kb/scripts/validate_kb.py
python3 kb/scripts/check_lean_kit.py
python3 -m unittest discover -s tests -p "test_*.py" -v

# 3. （按需）校验或构建可选 Goldbach 数值插件
cargo test --locked --manifest-path rust/Cargo.toml -p pm-math-core -p pm-parity-lab
```

## 协作与基线

- 开发分支：`dev`（稳定基线：`main`）；
- 本次重构总方案：[ProofMesh-Bench-LAMPAS#102](https://github.com/ProofMesh-org/ProofMesh-Bench-LAMPAS/issues/102)；
- KB 分片与提交规范：[AGENTS.md](AGENTS.md)。
