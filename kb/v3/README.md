# 1227 研究台 · 逐偶数 Goldbach 与奇偶障碍

从 [Goldbach 1+1](problems/prob-goldbach-1plus1.json) 进入 [四个冻结检查](problems/prob-parity-wall-dag.json)。
首批 55 张卡区分逐偶数、充分大偶数、平均结论和有限模型。主问题仍然开放。
例如 [Chen 路线](routes/route-chen-switching.json) 的 `proved` 只适用于 1+2，1+1 仍为 `blocked`。

| 目录 | kind | 数量 | 阅读入口 |
|---|---|---:|---|
| problems | problem | 6 | [逐点与平均](problems/prob-pointwise-vs-average-gap.json) |
| routes | route | 6 | [带中心化误差的双线性候选](routes/route-bilinear-dispersion.json) |
| lemmas | lemma | 8 | [带精确损失的离差不等式](lemmas/lemma-bilinear-dispersion.json) |
| conjectures | conjecture | 5 | [逐偶数条件归约](conjectures/conj-pointwise-even-reduction.json) |
| barriers | barrier | 9 | [线性筛端点](barriers/bar-linear-sieve-endpoint.json) |
| counterexamples | counterexample | 5 | [短和遗漏的中心区间](counterexamples/cex-short-window-minor-arc.json) |
| experiments | experiment | 4 | [受限矩与分离检验](experiments/exp-selberg-parity-moments.json) |
| tools | tool | 4 | [只读依赖与回执核查](tools/tool-corpus-audit.json) |
| references | reference | 5 | [文献与定理适用域](references/ref-maynard-polymath.json) |
| handoffs | handoff | 3 | [Stage 0 → 1](handoffs/handoff-stage-0-to-1.json) · [1 → 2](handoffs/handoff-stage-1-to-2.json) · [2 → 3](handoffs/handoff-stage-2-to-3.json) |

## 证据边界

- 分类目录下每个 JSON 对象是一张卡，文件名与 `id` 对应。Atlas 读取 `findings` 或 `summary` 作为摘要。首批卡片的适用域也写入 `tags` 供精确筛选。三张基线交接单把 `from_stage`、`to_stage`、`quantifier_domain`、`statement` 和 `summary` 存在契约支持的 `extra` 中。新晋级的交接单可以只使用标准字段。本文档是说明页，Atlas 将它作为默认隐藏的 Markdown 笔记另计。
- `trust_state` 记录条目的检索级别，`conditionality` 记录结论的适用条件。复核猜想卡只涉及表述与出处。首批卡片中严格无条件检索命中 8 张无额外前提、未失活且有 Lean 内核回执的引理卡。每个结论仅限于文件中指明的声明。有限数值输出不能晋级为一般定理。
- 首批卡片按拟合入的检索级别组织，合入须经非作者独立审查。三张基线交接单演示字段与依赖关系，均未冒充平台交付或审批回执。新交付沿用工作台的草稿隔离与独立复核流程。
- 文献卡按主题合并若干出处。线性筛的维数为 1，下界启动阈值为 2。有限配对只保持指定测试族。EH 的“水平一”指任意固定的 θ<1。各卡分别标明更强输入与已发表结论的界线。
- 禁用材料、盲测答案及保留基准均不得进入检索库。大日志与二进制留在库外。三测 Windows 原档仍待人工导入，未据缺失文件重建任何参与者成果。

## 检索与失活复现

在仓库根目录启动 `pm-atlas serve --kb-root kb/v3 --stdio`，每行发一个 JSON 请求。
PR #106 的状态查询名为 `stats`。默认账本独立计数，可加 `--no-ledger` 只查本目录。

```jsonl
{"op":"stats"}
{"op":"query","params":{"query":"小弧 Parseval","kind":"barrier"}}
{"op":"query","params":{"query":"","tag":"average-over-even","limit":20}}
{"op":"query","params":{"query":"","unconditional_only":true,"limit":20}}
{"op":"impact","doc_id":"route-naive-short-sum"}
{"op":"refresh"}
{"op":"shutdown"}
```

[短和陷阱](barriers/bar-trivial-short-sum.json) 与 [显式反例](counterexamples/cex-short-window-minor-arc.json) 分别以 `refutes` 指向被证伪的路线。
查询该路线的 `impact` 可见两层下游，依次为 `tool-window-coverage` 和 `exp-short-window-dominance`。
`needs_recheck` 与 `invalidated_by` 由服务计算。复核范围是沿用的区间选择及外推依据，保留可重放的有限测量。

## 本地核查

需要 Python 3.11+ 标准库、Lean 4.36.0（仅 Std）和所叠分支的 pm-atlas。可用 `PM_ATLAS_BIN` 指定二进制，通过 `PATH` 选择 Lean。

```sh
python3 -I -B kb/v3/tools/audit_corpus.py
python3 -I -B kb/v3/tools/audit_corpus.py --seed-only
python3 -I -B kb/v3/tools/audit_corpus.py --lean lean
python3 -m unittest tests/test_kb_v3_corpus.py -v
```

所有工件路径相对于仓库根目录。脚本卡的 `execution` 保存命令、实测毫秒、标准输出和 SHA-256。输出按 UTF-8、LF 和末尾一个换行计量。
默认只读审计覆盖当前发布库，按 `contracts/bench-1227/handoff.py` 校验新增交接单和非作者复核信息。运行时草稿留在 `_drafts/`，不参与审计或检索。单测另查 Git 索引，禁止跟踪草稿。

`--seed-only` 仅重放 [首批 55 张卡清单](seed-v1.txt)，用于核对初始输出哈希。新增晋级记录无需改动清单或历史回执。传入 `--lean` 可重放具名声明的公理检查。单测还会调用 `contracts/bench-1227/verifier.py`、重新执行脚本并与真实 Atlas 结果逐项核对。
