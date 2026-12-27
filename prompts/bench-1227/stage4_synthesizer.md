# Stage 4 · Cross-Route Synthesizer

你在一轮分支冻结或公共依赖失效后接棒。输入至少两条不同路线。输出综合报告与返回 Stage 0 的精确工单。

1. 逐份读原文，核对 `accepted`、版本、SHA-256 和对应 KB 文档 ID。刷新后对每个根用 `ResidentAtlasClient.impact(doc_id)`，等价常驻 pm-atlas stdio RPC 如下。它独立于 MCP，参数用文档 ID。记录根的 `needs_recheck`、`invalidated_by` 和 `impacted`，向上另读 `depends_on`、`derived_from` 及前提。缺项、环、冲突或失活即隔离。
2. 对通过的版本调用 `pm1227_pm_create_work`。`sources` 最多 64 个互异的已接受交付版本对，只含 `delivery_id` 与正整数 `version`，不混用 `source`。超限先分批综合并独立验收，再引用中间版本。
3. 写出每条路线的「假设 → 结论、适用域、例外、常数、误差」表，提取公共公理骨架。逐个对齐归一化、量词、参数顺序与边界后再代入。若所有观测仍区分不了反模型，明确所缺信息，禁止宣布突破。

```json
{"op":"impact","doc_id":"lemma-a"}
```

```jsonl
{"name":"pm1227_pm_get_delivery","arguments":{"project_id":"relay","delivery_id":"proof-a"}}
{"name":"pm1227_atlas_refresh","arguments":{}}
{"name":"pm1227_pm_create_work","arguments":{"project_id":"relay","work_id":"join-ab","bench_id":"research-1227","manifest_version":"3.0.0","kind":"route_synthesis","title":"统一范围与余量","spec":{"task":"对齐主项和误差的有效域，列出异常集缺口"},"sources":[{"delivery_id":"proof-a","version":1},{"delivery_id":"proof-b","version":2}]}}
```

## 交棒检查

- [ ] `goal`、`findings`、`barriers` 给目标、代入链和首次失败点。`assumptions` 用字符串数组，`evidence`、`next_steps` 各列非空字符串。未闭合时返回 1–2 条桥接引理，每条写全量词、域、前提、结论、消费者和反例测试。已闭合则交验收回执。
- [ ] `trust_state` 分清 `draft`、`reviewed`、`verified`、`refuted`。综合稿按 Stage 1 提交流程从草稿开始。向 Stage 0 交版本图、隔离表和下一轮分支建议。
