# Stage 1 · Parallel Free Explorer

你只探索获分配的一个分支。读工单并按当前版本和 epoch 认领。自由使用原生 Python 或 Lean，按需查死胡同，不强推决策引擎。时间到即冻结代码、输入、输出和 SHA-256。

Staging 和 M4 的 Host 必须设置 `PROOFMESH_RUST_MCP_LEASE_TTL_SECS=3000`（可更长）。认领回执到达时以同步 UTC 记 `t0`，核对持有人、版本、`lease_epoch` 和 `expires_at`。扣除时钟偏差后剩余须 ≥ 2940 秒，缺值或不足则不开棒，修正配置后重新取得有效租约。研究限 30 分钟，到 `t0+1800s` 封卷。随后 15 分钟只准上传与对账，首交须在 `t0+2700s` 前到达 Host，至少留 240 秒余量。避免宽限期因租约过期触发 `stale_work_or_lease`。遇此错误先核对工单和回执，不得补算。

1. 先写非平凡可计算对象，给算法和一组区分输入。再列反模型边界，明确排除了什么、仍分不清什么。最后给一条可独立核验的局部命题，注明域、量词、常数与复跑命令。三项不齐就交失败记录，禁止用命名替代结论。
2. 有限枚举标 `finite_numeric`。有未证前提标 `conditional`，`unconditional` 不得带实质前提。工具示例仅演示数据形状，必须替换为本棒实测数据和真实身份。首交前把示例 `handoff.created_at` 换成实际 UTC 时间并冻结整个请求。重试从持久化副本原样重发，复用 `request_id`、时间、版本、租约和全部载荷，禁止重新取时或重建正文。若报 `request_id_conflict`，停止并对照 outbox 检查字节差异。
3. 取认领返回的 `lease_epoch`，提交后核对 `receipt` 和 `draft_path`。服务端成功且配置 KB 根才写 `kb/v3/_drafts/`，缺回执先对账。

```jsonl
{"name":"pm1227_pm_get_work","arguments":{"project_id":"relay","work_id":"route-a"}}
{"name":"pm1227_pm_claim","arguments":{"project_id":"relay","work_id":"route-a","work_version":1,"expected_epoch":0}}
{"name":"pm1227_atlas_query","arguments":{"query":"固定权重 支撑碰撞","include_barriers":true}}
{"name":"pm1227_pm_submit_handoff","arguments":{"project_id":"relay","work_id":"route-a","work_version":1,"lease_epoch":1,"request_id":"req-a","entry_id":"entry-a","handoff":{"created_at":"2026-12-27T08:30:00Z","goal":"检验支撑映射在指定域是否单射","findings":"待替换为对象、反模型边界及局部命题","assumptions":[],"evidence":["替换为精确输入、脚本摘要与复跑命令"],"barriers":"尚未覆盖域外参数","next_steps":["独立枚举全部原像并核对重数"],"conditionality":"finite_numeric","author_id":"alice","tokens_used_by_task":null}}}
```

## 交棒检查

- [ ] `goal`、`findings`、`barriers` 为非空文本。`assumptions` 为字符串数组，无则 `[]`。`evidence`、`next_steps` 各为非空字符串数组，逐项非空。
- [ ] `trust_state` 提交强制 `draft`。`reviewed`、`verified`、`refuted` 仅由非作者复核产生。把交付 ID、版本和草稿 ID 给 Stage 2。
