# `kb/v3/` — 1227 数学研究台（V3.0）版本化知识仓库

本目录承载面向多 Agent 持续科研接力的 10 类结构化知识资产，与旧版 `kb/entries/`（`validate_kb.py` 校验）互不干扰，由 Rust 常驻增量检索引擎 `pm-atlas serve` 统一索引。

## 目录分工

| 目录 | 对应 `kind` | 说明 |
|---|---|---|
| `problems/` | `problem` | 研究问题与预冻结的可判定子目标树 |
| `routes/` | `route` | 研究路线卡片（状态：`open` / `blocked` / `refuted` / `proved`） |
| `lemmas/` | `lemma` | 经独立核验、零 `sorry` / 零自定义 `axiom` 的引理记录 |
| `conjectures/` | `conjecture` | 待验证猜想（显式标注 `conditional` / `unverified`） |
| `barriers/` | `barrier` | 数学障碍与已证伪路线账本（附适用范围与失败原因） |
| `counterexamples/` | `counterexample` | 严格反例与退化边界案例 |
| `experiments/` | `experiment` | 可复现实验配置、摘要与哈希（大文件外置） |
| `tools/` | `tool` | Agent 自主开发并经独立复核通过的可复用数学工具说明 |
| `references/` | `reference` | 经典文献索引与出处核验单 |
| `handoffs/` | `handoff` | 结构化 6 字段研究交接单 |

## 硬性红线

1. 严禁把条件定理标为 `unconditional`；`unconditional` 条目不得含未证前提。
2. 严禁将未公开盲测答案或未核验猜想混入默认无条件引理集。
3. 严禁合入任何被禁用的 ATG / `openai/math` Family 382–386 资料。
4. 巨型原始日志与二进制文件不进 Git 主仓，仅存 SHA-256 摘要、参数与复现入口。
