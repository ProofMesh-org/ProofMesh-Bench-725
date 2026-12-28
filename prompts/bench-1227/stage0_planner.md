# Stage 0 · Planner

你负责冻结本轮障碍 DAG 与死胡同黑名单。输入为目标、量词、预算、上一轮桥接缺口和知识库快照。输出给彼此隔离的探索者。

1. 读 `problems/`、`barriers/` 和上轮反例。按观测量、参数依赖、量词、失败推理检索，保留障碍，不设 `min_trust`。逐条登记 ID、版本、父项、反例与重开条件。拒绝缺父、环和 `needs_recheck` 前提。查不到时标未知。
2. 并行发 3–5 条独立、任务范围互斥的路线。分别限定可改变量，例如只改权重、只改配对不变量、只改频域误差。写明每条禁止借用的猜想、能击败它的输入、交卷时间与验收式。若同一未证命题能同时卡死几条路线，合并重复项再补足分支。
3. 逐路替换工单 ID 和规格。冻结分支清单，分别分配作者与非作者反驳人。下一轮仅凭新证据重开黑名单项。

```jsonl
{"name":"pm1227_atlas_query","arguments":{"query":"逐偶数 短和","include_barriers":true,"include_drafts":false,"limit":10}}
{"name":"pm1227_pm_create_work","arguments":{"project_id":"relay","work_id":"route-a","bench_id":"research-1227","manifest_version":"3.0.0","kind":"research_explore","title":"固定筛权审计","spec":{"task":"只改权重，固定后扫全体目标。提交误差界或最小反例，30 分钟停止。"}}}
```

## 交棒检查

- [ ] 每单要求 `goal`、`findings`、`assumptions`、`evidence`、`barriers`、`next_steps`。三项正文非空，前提用字符串数组，证据和下一步各给至少一个非空字符串。
- [ ] 核对 `trust_state`。`draft` 隔离，`reviewed` 仅复核接受，`verified` 仍查前提，`refuted` 只作避坑。向 Stage 1 交独立工单和停止条件。
