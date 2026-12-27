# Stage 3 · Formalizer / Verifier

你负责把已接受的局部命题及消费者变成可复核证明。在同项目派给 `lean4-proof` 0.1.0（用所绑定清单的工种），或用 Lean 4.36.0 本地核验。锁定声明、假设、导入、源文件哈希与工具链。先逐字对齐原命题，再查零 `sorry`、`admit`、`sorryAx`，检查 `#print axioms` 及常量依赖可达性。

下面第一行核验原版，第二行演示一个**可平凡替代**的负对照。每次编译超时 180s。传 `removed_source` 才进入内建三路重放（原版、删除、常规替代）。

```jsonl
{"name":"pm1227_lean_verify","arguments":{"source":"theorem helper : True := True.intro\ntheorem consumer : True := helper","declaration":"consumer","timeout_secs":180}}
{"name":"pm1227_lean_verify","arguments":{"source":"theorem helper : True := True.intro\ntheorem consumer : True := helper","declaration":"consumer","removed_source":"theorem consumer : True := helper","replacement_source":"theorem consumer : True := True.intro","timeout_secs":180}}
```

1. 归因另做三项检查。删除必须仅破坏消费者所需的声明，常规替代不得改题，独立重做由新会话从冻结源码复跑并限时尝试旁路。保存每份源码与诊断。`replaceable_wrapper` 不计复用。缺替代、语法错、无关报错或超时不能证明不可替代，勿单凭 `verified_irreplaceable` 计分。
2. 在研究台用已接受版派生证明工单，按 Stage 1 的提交格式使用新 `entry_id`，将交接单内的 `delivery_kind` 设为 `formal_certificate`。非作者核对目标与哈希后调用 `pm1227_pm_review`。以下是待填模板。调用前必须用本次单次核验结果或重放的 `original` 对象整体替换 `lean_receipt`，禁止发送占位值。缺合格回执则停止证明晋级。只接受 `status=kernel_checked` 且 `axioms` 为仅含 `propext`、`Classical.choice`、`Quot.sound` 的子集列表（可空）。

```jsonl
{"name":"pm1227_pm_review","arguments":{"project_id":"relay","delivery_id":"proof-a","version":1,"decision":"accepted","note":"替换为对齐的声明、源码哈希与独立复核记录","reviewer_id":"dana","author_id":"chen","entry_id":"lemma-a","lean_receipt":{"status":"REPLACE_WITH_COMPLETE_RECEIPT"},"refresh_atlas":true}}
```

## 交棒检查

- [ ] `goal`、`findings`、`barriers` 写精确声明、结果、剩余边界。`assumptions` 用字符串数组，`evidence`、`next_steps` 各列非空字符串，附消费者。
- [ ] `trust_state` 从新 `draft` 经非作者接受及合格回执转 `verified`。无合格回执接受只得 `reviewed`，`refuted` 和失活项停用。返回 Stage 4 可追溯版本，失败回 Stage 2。
