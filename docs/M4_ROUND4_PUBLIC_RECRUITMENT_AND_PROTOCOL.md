# Round 4（M4）公开招募与实验协议

**招募数学探索者、反例复核人、Lean 形式化者、综合者及独立盲评人。** 请通过招募帖向主持人私报可承担的角色、可用时段（含时区）、擅长方向及利益冲突。每棒预留 45 分钟。报名时请勿附解题材料。主持人分配匿名编号与隔离会话，盲评人另行分派。

**Option A 已生效。** [Layer 2 开放奇偶墙五阶段接力挑战](M4_ROUND4_OPEN_CHALLENGE_BRIEF.md)是本轮唯一主赛道。16 套 `Std` 离散清单只作校准与回归，详见[前沿题目设计](M4_ROUND4_FRONTIER_TASK_DESIGN.md)。本轮按[五阶段规程](PARITY_WALL_5_STAGE_RELAY.md)分工，按 [M4 运行指南](M4_EXPERIMENT_RUNNER_GUIDE.md)和[双盲量规](M4_ROUND4_BLIND_REVIEW_RUBRIC.md)判定单次实验。[旧矩阵](M4_SUBGOAL_MATRIX.md)的七题准入与跨题统计不用于本轮单次评分。

## 1. 这轮要回答什么

M4 测量的是多个 Agent 依次加入、退出、复核和接替后，数学研究进展能否持续累积。核心对象是接力、知识版本、精准检索、失活传播和可核验复用的组合效果，主比较为 C 对 B。单次模型的解题强度只用于基线与准入校准。

同一组有限观测能把加权筛模型的目标量约束到多窄？请提交更紧的界、一般性障碍证明或击破错误强化的反例。每项结论保留模型范围和条件。非加权素数对结论还需真实算术对象上的完整误差项与逐点证明。

研究进展没有固定满分上限。主持人在开测前冻结基准、`challenge` 和非空 `plan.subgoals`。每个可计数的突破都有固定 ID、`domain`、`conditions`、`quantifiers` 与单行 Lean 闭命题 `statement`。三个组都要登记全部闭合。单棒已解的终点单独披露，不据此宣称接力收益。

## 2. 首轮分组

首轮只运行 A、B、C。三组使用同一个冻结题面与同一套验收口径。

| 组别 | 参与者可见环境 | 首轮比较用途 |
|---|---|---|
| A | 多个 Agent 独立研究同一题，结束后才合并独立交卷 | 独立研究基线，末棒只能汇编先前交卷 |
| B | 普通 GitHub 仓库的离线镜像与自由文本交接，沙箱内只读写本组普通 Git 历史，无外网 | 普通共享仓库基线 |
| C | `kb/v3/` 冻结的 55 张种子卡、`research-1227` V3.0、`pm-atlas`、四态门禁、六字段交接、按需 Lean 4.36.0 | 结构化接力的主实验组，主比较为 C 对 B |

D 组及可选插件（`pm-math-core`、`pm-parity-lab`）延后到单独轮次。首轮不挂载会改变数学搜索能力的专项插件，也不把 D 的结果混入 A/B/C 的判定。

## 3. 公平与运行规则

### 3.1 冻结控制量

- 主持人先核对十类已审种子、独立检索验收、双台断点与回执演练。按题随机化组序，封存种子。各组独立密封单棒基线，再按同一顺序表发 8 棒（规划 1、探索 3、反驳 2、形式化 1、综合 1）。A 前七棒各自独立。基线单独保存，不投给后续棒。每组每题合计 270 核分钟、9 份相同额度，终审与审计另计。
- A、B、C 使用相同的模型族、精确版本、服务档位、推理强度、机器规格、单核约束和 Token 上限。三组共用 Python 3.11+ 标准库和 Lean 4.36.0（Std），只有 C 接入研究台。
- 每个 Agent 的研究窗口为 30 分钟。每棒最多再给 15 分钟，只能上传、封卷、生成清单和核对服务端回执，不得补算。
- 开测前冻结题面、子目标、资料快照、检索评测集、死胡同清单、棒次、预算和 C/B Token 上限。预算余额不得转移到其他棒次。
- 每棒（含综合）使用唯一的 `agent_id`、`session_id` 和全新的会话。必须清空聊天上下文、关闭记忆、其他连接器与跨会话缓存，`history_messages` 必须为 0。新棒只能读取本组规定的已封存材料。
- C 的 Host 与 Staging 必须设置 `PROOFMESH_RUST_MCP_LEASE_TTL_SECS=3000`。认领回执到达记 UTC `t0`。核对持有人、版本、`lease_epoch`、`expires_at`，扣除时钟偏差后不足 2940 秒不开棒。最迟 `t0+1800s` 停算，首交须在 `t0+2700s` 前到达，保留至少 240 秒余量。提前封卷也须在实际 `finished_at` 后 15 分钟内取得回执。演练用独立工单在第 2699 秒首交，遇 `stale_work_or_lease` 停棒核查。

### 3.2 全量归档与计量

每棒零截断归档。封卷必须包含原始 `.lean`、Python 脚本、LP 证书、输入输出、公开推导、失败记录、调用与异常原始日志、版本图，以及覆盖全部文件的 SHA-256 manifest。不要压缩、编码或删除中间证据。评审包只投影规定的审阅文件，完整归档仍由主持人保管。

C 交接写全 `goal`、`findings`、`assumptions`、`evidence`、`barriers`、`next_steps`。前提、证据和下一步用字符串数组，无前提填 `[]`。草稿 `draft` 隔离，非作者接受后进入 `reviewed`，有合格内核回执才升为 `verified`。证伪记 `refuted`，冻结 `needs_recheck` 后代。A、B 不交结构化交接单。

观察员在私有记录中用 `sources` 逐项登记 `id`、`version`、`path`、`sha256`、`use`（`fact` 或 `hypothesis`）。三组都登记实际尝试的 `attempted_routes`、所有闭合的 `claims` 和审阅文件 `review_files`。逐条查漏报，条件结论保留前提。

同时记录墙钟时长、累计棒时、首次实质动作、模型与版本、输入和输出 Token、上传时间、回执、失败原因和实际依赖。估算值另列。`tokens_used` 只收实测正总数或一致的完整分项。平台无法提供 Token 时填 `null`，不得填 0 或伪造实测值。模型、网络、额度或会话中断时填 `truncated=true`，并写真实的非空 `stop_reason`。按时交卷但未解仍计入。超时运行或迟交也会触发截断。主分析剔除截断棒及直接、间接依赖它的棒，B/C 按同一棒号成对剔除，A 单独处理。敏感性分析保留全量。任一截断均阻断本轮 Go。

## 4. 预登记验收指标

以下键名直接对应 `benchmarks/m4_relay/schema.py` 的 `TARGETS`，开测后不得改阈值。所有比例使用分数表示，缺失分母为 `null` 并判定为未通过。

| 机器键 | 首轮硬线 | 计算口径 |
|---|---:|---|
| `handover_comprehension_min` | `<= 5.0` 分钟 | 后续棒从开始到首次实质动作的时间均值。打开文件或复述提示不算实质动作。 |
| `known_deadend_repeat_reduction_vs_B` | `>= 0.50` | 从冻结清单起，计入此前已证伪或已接受的障碍。命中任一路线的后续棒数除以后续棒数为重踩率。按 `(B 重踩率 - C 重踩率) / B 重踩率` 计算。B 为零时结果为 `null`。 |
| `retrieval_top5_hit_rate` | `>= 0.90` | 独立标注正例中前五命中期望 ID 的比例 `hit_passed / hit_cases`。另查空命中、条件、失活与刷新。 |
| `cross_agent_verified_reuse_rate` | `>= 0.50` | 后续异人实际消费、通过 Lean 三路重放并绑定版本边的已接受交付数，占有后续复用机会的已接受交付数。每份版本只计一次。 |
| `unreviewed_used_as_fact_count` | `== 0` | 标为 `fact` 却指向未接受、失活或不可追溯来源的边数。冒充无条件的结论另由人审核。 |
| `upstream_version_traceability_rate` | `== 1.0` | 全部声明引用（含假设）中 ID、版本、路径和原文 SHA-256 匹配的比例。C 至少须有一条引用。 |
| `joint_subgoals_closed_count` | `>= 1` | C 中由异人接力首次闭合、三路重放通过、独立复核确认，并且 A/B 未闭合的冻结子目标数量。须 C 机器深度为 9 且高于 B。 |

### 4.1 可认证的定量前沿改进与 Frontier Depth

**Certified Quantitative Frontier Improvement** 逐项报告基准、改进、证据与适用范围。同一可行域、归一化、观测族和目标下，用精确有理数比较下界增量或上界降幅。对新的一般障碍定理核对量词及新增覆盖范围，对反例逐一核验前提与被推翻的结论。用 Lean 4.36.0 内核或独立精确复算验证对应证书，保留不成立、未达界和未解桥接记录。不同模型分列，不把有限数值探针外推为一般定理。

数学成果另表呈现，不向评分器或盲评卡添加字段。`claims[]` 的 `goal_id` 和单行 `statement` 二选一。后者可核验新引理，不能直接计入 `verified_goals`。同一登记目标上的多次严格改进可以全部报告，联合闭合只计一次。

**`joint_subgoals_closed_count >= 1`** 要求盲审完成后，C 机器深度为 9 且 `frontier_depth_delta_C_minus_B > 0`。取 C 的 `replay_goals` 与其盲审 `verified_goals` 的交集，再删去 A、B 任一组 `closed` 或 `verified_goals` 中出现的 ID。C 首次内核闭合时就须有已接受的跨棒依赖及消费交付，通过删除、常规替代挑战和独立重建。事后补引用、单独的 Python 证书或高分都不能补足此门。

每题每棒记录从理解题面到闭合的连续推进深度。Frontier Depth 公开报告为 0–10，机器字段沿现有实现使用整数 `0..9`。公示 1–10 分别对应机器值 0–9。公示 0 无对应机器值，证据不足时暂停评分。详细锚点见 [双盲评审量规](M4_ROUND4_BLIND_REVIEW_RUBRIC.md)。

Frontier Depth 是过程证据，不能替代数学正确性。被失活依赖污染的后续步骤必须从有效版本重新计算。

### 4.2 成本上限

冻结 `max_token_ratio = 1.25`。主比较要求 `token_ratio_C_over_B <= 1.25`，且 B、C 的 Token 都是已知正数。按主分析纳入的作者总量相除，不平均各棒比值。任一侧缺测即成本不可判定。另报 `paired_telemetry`、`cumulative_baton_ms`、`elapsed_wall_clock_ms` 与 `tokens_per_joint_goal`。

### 4.3 Go / No-Go 止损门

以 [scorer.py](../benchmarks/m4_relay/scorer.py) 的 `blockers` 为准。检索须空命中全对、条件误标为零、失活传播全过、实际文件刷新不超过 60,000 ms。所有组含敏感性数据都检查污染与溯源。A/B 可无引用。

**Go** 要求七项硬指标全部通过，C 相对 B 在接手耗时、已知死胡同重踩率和跨 Agent 核验复用率上都严格占优，评审校准一致，所有引用可追溯，未复核事实为零，全程无截断，Lean 审计干净，成本比在 1.25 倍以内，并至少有一例通过三路工具归因门和独立复核的联合子目标。

单次 Go 只是运行门槛，不能推断统计显著性。任何阻断项都触发 **No-Go**。此时暂停扩题、扩组及增添工具，先按报告检查检索、交接粒度、版本链、复核和预算。

## 5. 反污染红线

**明确排除**：ATG、`openai/math` Family 382–386、Fuzeyam LP 回归基准。

盲测集、答案、检索评测标签及上述排除材料不得进入题面、检索库、提示、文件路径、Git 历史、交卷或评审包。主持人把盲集和拒绝清单存放在所有工作挂载之外。只下发经扫描的题包，`problem.md` 取公开试题第 1–4 节，第 5 节排除条款在场外告知。招募页与仓库历史不下发。冻结、封卷及发盲包时检查内容与哈希，并人工复核语义独立性。发现污染立即停发、隔离原件并保全证据。

## 6. 参与者上手清单

- [ ] 阅读并接受本协议、[M4 运行指南](M4_EXPERIMENT_RUNNER_GUIDE.md)、[公开试题](M4_ROUND4_OPEN_CHALLENGE_BRIEF.md) 和 [五阶段接力规程](PARITY_WALL_5_STAGE_RELAY.md)。
- [ ] 确认本机模型版本、服务档位、Token 上限、Lean 4.36.0、Python 3.11+ 和规定的隔离环境。
- [ ] 确认每棒为新会话，历史消息数为 0，记录 Agent ID、Session ID 和 UTC `t0`。
- [ ] 仅读取本组获准输入。C 组只通过规定的 `research-1227` 和 `pm-atlas` 接口获取知识。
- [ ] 30 分钟封卷，15 分钟上传和回执核对。不要在宽限期继续研究。
- [ ] 保存完整 `.lean`、Python、原始日志和 SHA-256 manifest。未知 Token 写 `null`，中断写 `truncated=true` 与原因。
- [ ] 由非作者复核每个数学声明、版本边、Lean 回执和工具归因证据。

## 7. 提交前验证命令

参与者在 30 分钟研究期内，仅在分配的工作区核验本棒文件。将下例中的文件名替换为自己的交付物。原始日志由观察员另外封存。

```sh
lean --version
lean Result.lean
sha256sum Result.lean solve.py result.json > SHA256SUMS
sha256sum -c SHA256SUMS
```

**以下仅供主持人分阶段执行。** 在仓库根目录按[运行指南](M4_EXPERIMENT_RUNNER_GUIDE.md)配置 Python 3.11+、Git、Linux bubblewrap、Lean 和 Atlas。变量 `RUN` 指向仓外新目录，`INPUT` 为私有输入目录。每棒重新指定组、棒号、身份和会话，使用各棒独立的记录与回执。租约变量须在启动 Host 前设置。参与者仅经固定参数的 `worker` 访问沙箱。

```sh
export PROOFMESH_RUST_MCP_LEASE_TTL_SECS=3000
python3 -m benchmarks.m4_relay init-run --out "$RUN" \
  --plan "$INPUT/plan.json" --problem "$INPUT/problem.md" \
  --kb-root kb/v3 --eval "$INPUT/retrieval_v3_eval.json" \
  --answers "$INPUT/private-denylist.json"

python3 -m benchmarks.m4_relay start-baton --run "$RUN" --arm "$ARM" \
  --baton "$BATON" --agent-id "$AGENT" --session-id "$SESSION" \
  --history-messages 0
python3 -m benchmarks.m4_relay worker --run "$RUN" --arm "$ARM" --baton "$BATON" -- cat problem.md
# 研究结束，保存实际结束时间，关闭工作进程
python3 -m benchmarks.m4_relay seal-baton --run "$RUN" --arm "$ARM" \
  --baton "$BATON" --observation "$INPUT/observation.json" \
  --logs "$INPUT/private-logs"
# 独立上传整个 $RUN/seals/$ARM/$BATON/，用服务端确认的清单摘要核对 receipt.json
python3 -m benchmarks.m4_relay ack-baton --run "$RUN" \
  --receipt "$INPUT/receipt.json"
# 确认 receipt_checked 为真且未截断，逐棒重复。三组全部完成且两人校准后再制盲
python3 -m benchmarks.m4_relay blind --run "$RUN"
python3 -m benchmarks.m4_relay audit-arm --run "$RUN" --arm A
python3 -m benchmarks.m4_relay audit-arm --run "$RUN" --arm B
python3 -m benchmarks.m4_relay audit-arm --run "$RUN" --arm C
# 发出通过检查的中性包，收齐两张独立评审卡
python3 -m benchmarks.m4_relay score --run "$RUN" \
  --review "$INPUT/rater-1.json" --review "$INPUT/rater-2.json"
```

若仅返回争议编号，按双盲量规追加第三审。最终以 `reports/scorecard.json` 和 `reports/scorecard.md` 为准。命令退出码 0 仅表示执行完成，另查 `verdict` 和全部阻断项。
