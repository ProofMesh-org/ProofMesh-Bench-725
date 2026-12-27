# `legacy/v2/` — V2.2 遗留模块与原型归档

根据 [#102 (`725-1227 修正案 · v3.0`)](https://github.com/ProofMesh-org/ProofMesh-Bench-725/issues/102) 轻量化重构决策，V2.2 时期预组装决策型推理引擎、与 ProofMesh 主仓重叠的旧版守护进程及历史单次实验原型统一迁入本目录。

> **归档原则**：采用 `git mv` 无损迁移，完整保留全部 Git 历史，不暴力删除历史研究成果；但本目录**不参与 V3.0 默认构建、默认运行链路与主 CI 快检**。

## 迁入清单

| 原路径 | 新路径 | 迁出原因 |
| --- | --- | --- |
| `rust/crates/pm-parity-daemon` | `legacy/v2/rust/crates/pm-parity-daemon` | 与 ProofMesh 主仓工单/租约/调度机制重叠 |
| `rust/crates/pm-success-miner` | `legacy/v2/rust/crates/pm-success-miner` | 离线研究分析工具，退出默认工作区 |
| `research/`（11 个子目录） | `legacy/v2/research/` | 预组装路线/桥接/评分/盲测原型，退出默认底座 |
| `contracts/runner-v1` | `legacy/v2/contracts/runner-v1` | 旧版 `runner-v1` 适配器与 V2.2 引擎作业示例 |
| `examples/feedback_gap_demo.py` | `legacy/v2/examples/feedback_gap_demo.py` | 依赖 `research.amplifier` / `research.feedback_run` |
| `tests/test_*.py`（41 份遗留测试） | `legacy/v2/tests/` | 仅服务 V2.2 遗留模块；活跃核心仅留 5 份快检测试 |

## 仍在活跃仓库中保留的 Goldbach 可选插件

- `rust/crates/pm-math-core` — 数值算核插件（按需构建，不在 `default-members`）
- `rust/crates/pm-parity-lab` — 奇偶墙数值探针插件（维持根目录 `bench.json` 跨仓兼容性）

## 历史回溯

使用 `git log --follow -- legacy/v2/<path>` 可随时追溯迁入前的完整提交历史；如需复跑旧版原型，请在隔离环境中显式引用本目录。
