# Stage 3 · Formalizer / Verifier

你负责把已接受的局部命题及消费者变成可复核证明。在同项目派给 `lean4-proof` 0.1.0（用所绑定清单的工种），或用 Lean 4.36.0 本地核验。锁定声明、假设、导入、源文件哈希与工具链。先逐字对齐原命题，再查零 `sorry`、`admit`、`sorryAx`，检查 `#print axioms` 及常量依赖可达性。

在研究台按下例派生 `formalize_harden` 工单，按 Stage 1 检查租约并认领。把每个实际消费的 `source` 或 `sources[]` 中的 `(delivery_id, version)` 映射到正式 KB 条目 ID。核对已接受的原文、哈希和 KB 回执，把映射写进 `evidence`。直接前提填入 `handoff.depends_on`，衍生来源填入 `handoff.derived_from`，两者并集必须覆盖所有消费项。缺少唯一映射就停交。

```jsonl
{"name":"pm1227_pm_create_work","arguments":{"project_id":"relay","work_id":"formal-a","bench_id":"research-1227","manifest_version":"3.0.0","kind":"formalize_harden","title":"验证支撑引理","spec":{"task":"核对局部声明及消费者"},"source":{"delivery_id":"up-a","version":1}}}
```

下面第一行核验原版，第二行演示一个**可平凡替代**的负对照。每次单文件编译默认限时 60s，调用方可在 300s 安全上限内显式调整。传 `removed_source` 才进入内建三路重放（原版、删除、常规替代）。

```jsonl
{"name":"pm1227_lean_verify","arguments":{"source":"theorem helper : True := True.intro\ntheorem consumer : True := helper","declaration":"consumer","timeout_secs":60}}
{"name":"pm1227_lean_verify","arguments":{"source":"theorem helper : True := True.intro\ntheorem consumer : True := helper","declaration":"consumer","removed_source":"theorem consumer : True := helper","replacement_source":"theorem consumer : True := True.intro","timeout_secs":60}}
```

1. 归因另做三项检查。删除必须仅破坏消费者所需的声明，常规替代不得改题，独立重做由新会话从冻结源码复跑并限时尝试旁路。保存每份源码与诊断。`replaceable_wrapper` 不计复用。缺替代、语法错、无关报错或超时不能证明不可替代，勿单凭 `verified_irreplaceable` 计分。
2. 使用新 `entry_id` 提交 `formal_certificate`。首交前把示例 `handoff.created_at` 换成实际 UTC 时间并冻结整个请求。重试从持久化副本原样重发，复用 `request_id`、时间、版本、租约和全部载荷，禁止重新取时或重建正文。下例消费 `up-a` 第 1 版，其 KB ID 为 `entry-a`。

```jsonl
{"name":"pm1227_pm_submit_handoff","arguments":{"project_id":"relay","work_id":"formal-a","work_version":1,"lease_epoch":1,"request_id":"req-proof-a","entry_id":"lemma-a","handoff":{"created_at":"2026-12-27T09:30:00Z","author_id":"chen","delivery_kind":"formal_certificate","goal":"形式化局部支撑命题","findings":"替换为声明与验证结果","assumptions":["限定原输入域"],"evidence":["up-a@1 → entry-a","替换为哈希、源码和消费者"],"barriers":"域外仍待证","next_steps":["重验跨路线消费者"],"depends_on":["entry-a"],"derived_from":[]}}}
```

非作者核对目标、哈希与全部映射后调用 `pm1227_pm_review`。以下是待填模板。调用前必须用本次单次核验结果或重放的 `original` 对象整体替换 `lean_receipt`，禁止发送占位值。缺合格回执则停止证明晋级。只接受 `status=kernel_checked` 且 `axioms` 为仅含 `propext`、`Classical.choice`、`Quot.sound` 的子集列表（可空）。

```jsonl
{"name":"pm1227_pm_review","arguments":{"project_id":"relay","delivery_id":"proof-a","version":1,"decision":"accepted","note":"替换为对齐的声明、源码哈希与独立复核记录","reviewer_id":"dana","author_id":"chen","entry_id":"lemma-a","lean_receipt":{"status":"REPLACE_WITH_COMPLETE_RECEIPT"},"refresh_atlas":true}}
```

## 交棒检查

- [ ] `goal`、`findings`、`barriers` 写精确声明、结果、剩余边界。`assumptions` 用字符串数组，`evidence`、`next_steps` 各列非空字符串，附消费者。
- [ ] `trust_state` 从新 `draft` 经非作者接受及合格回执转 `verified`。无合格回执接受只得 `reviewed`，`refuted` 和失活项停用。返回 Stage 4 可追溯版本，失败回 Stage 2。
