# 1227 奇偶墙接力操作卡

每棒只发一张角色卡和本轮输入。先替换示例 ID、时间、版本、租约、数学内容、源码与证据，再逐行按需调用。`jsonl` 每行是 MCP `tools/call` 的 `params`，互斥分支只选一项。`spec` 里是本轮研究指令。核对返回的 `isError` 并解析 `content[0].text` 中的 JSON，未拿到回执不推断成功。开始前确认 Host、outbox、共享 KB 根和常驻索引均已配置。

| 卡片 | 必须提供 | 交卷 |
|---|---|---|
| [0 Planner](stage0_planner.md) | 目标、范围、预算、上一轮缺口 | DAG、黑名单、3–5 个独立工单 |
| [1 Explorer](stage1_explorer.md) | 单条路线、租约、禁区 | 六字段草稿、代码、复现入口 |
| [2 Refuter](stage2_refuter.md) | 交付 ID、版本、作者与草稿 ID | 反例或逐项审查回执 |
| [3 Formalizer](stage3_formalizer.md) | 已接受命题、精确声明与消费者 | 新证明交付、独立核验与重放包 |
| [4 Synthesizer](stage4_synthesizer.md) | 不同路线的已接受版本、依赖图 | 综合交付与下一轮工单规格 |

```jsonl
{"name":"pm1227_pm_list_work","arguments":{"project_id":"relay","claimable":true,"limit":10}}
{"name":"pm1227_pm_get_work","arguments":{"project_id":"relay","work_id":"route-a"}}
{"name":"pm1227_pm_get_delivery","arguments":{"project_id":"relay","delivery_id":"up-a"}}
{"name":"pm1227_atlas_refresh","arguments":{}}
```

## 交接检查

- [ ] 六字段 `goal`、`findings`、`assumptions`、`evidence`、`barriers`、`next_steps`。目标、发现和阻碍各写非空文本。前提用字符串数组，无前提写 `[]`。证据与下一步各用非空字符串数组，逐项写实。`unconditional` 禁带实质前提。
- [ ] `trust_state` 仅 `draft`、`reviewed`、`verified`、`refuted`。提交只能是草稿。非作者接受、凭合格内核回执接受、确认命题假分别进入后三态。普通退修留草稿。失活标记独立于四态。
- [ ] 仅用本组允许的媒介。冻结版本、SHA-256、实际计时与日志，未知 Token 记 `null`。断点重开禁止读聊天。详见[完整规程](../../docs/PARITY_WALL_5_STAGE_RELAY.md)与[验收表](../../docs/M4_SUBGOAL_MATRIX.md)。
