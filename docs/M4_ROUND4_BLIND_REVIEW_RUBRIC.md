# Round 4（M4）双盲评审量规与机器提交格式

**Option A** 的唯一主赛道是 [Layer 2 开放奇偶墙五阶段接力挑战](M4_ROUND4_OPEN_CHALLENGE_BRIEF.md)。首轮只评 A/B/C，D 延后。运行和评分字段以 `benchmarks/m4_relay/reviews.py`、`benchmarks/m4_relay/schema.py`、[M4 公开协议](M4_ROUND4_PUBLIC_RECRUITMENT_AND_PROTOCOL.md) 和 [前沿题目设计](M4_ROUND4_FRONTIER_TASK_DESIGN.md) 为准。

## 1. 评审边界

主持人保留身份映射、原始文件名、组别信息、审计目录、原始日志和盲键。发布给数学评审的内容只有随机化的 `PACKET-01`、`PACKET-02`、`PACKET-03` 中性包与独立评审表。作者与评审互不知身份。评审者看不到组别、作者、原始棒号、文件类型、原始路径、其他评审卡或未投影日志。

主持人运行 [blinding.py](../benchmarks/m4_relay/blinding.py) 制盲，发包前逐项核验。

1. 剥离 arm/group 标签、组别字样、时间线和作者身份线索。
2. 剥离 MCP 调用痕迹、工具调用、JSON-RPC 片段、版本控制信息和主机路径。
3. 剥离文件模板指纹，包括扩展名、特有文件名、交接字段、固定前缀、提交哈希和模型/Session 标识。
4. 对原始字节、解码转义、Unicode 规范化、大小写边界和结构化 JSON 内容分别扫描。
5. 检查 `leak_audit_passed=true`，逐包复核 `submission.json` 与 `artifact_hashes`，对照原文确认关键公式、边界和证明行未丢失。发现可识别线索、证据缺失或字节漂移就停发，封存故障，不手改盲包。

数学正文、证明、反例、条件范围和失败边界应保留。每人只领三份 `packets/PACKET-*/submission.json` 和独立的 `review_form.json` 副本。映射留在 `custodian/blind_key.json`。评分时自动按封卷复查映射、投影与包字节。

## 2. 双盲流程

### 2.1 开审前校准

两名互不知情的独立数学评审先收到完全相同的 `calibration.json`，该文件不计入实验结果。每人独立填写 `score` 与 `frontier_depth`，主持人先检查量规差异，再发放随机化盲包。评审者不得是参与者、棒次复核人、Lean 重放作者或同一份交付的证明作者。

先锁定两份校准结果。使用同一份 `frozen/calibration.json` 的文件 SHA-256，时间必须满足 `created_at ≤ rated_at ≤ blinded_at ≤ submitted_at`（UTC，Z 结尾）。校准分差超过 0.5 或深度不同即阻断 Go。保留失败记录，重校准另开轮次，禁止事后覆写。分两阶段报告下列统计。

- `score_difference`，两名评审分数的绝对差。
- `depth_agreement`，两名评审的深度是否相同。
- 正式审阅后、裁决前，对三包配对原始评分按 `score` 和 `frontier_depth` 各报一组 `n`、`cohens_kappa`、`exact_agreement`（相等对数 / n）和 `mean_absolute_difference`（MAD，绝对差的均值）。单个校准样例不估 κ。
- 评分范围、缺失理由和在发布主结果前解决的口径分歧。

`reviews.py` 的 `agreement` 使用未加权分类 Cohen's κ。当两人都恒给同一值时 κ 为 `null`。即使完全一致，也要如实保留退化值。

### 2.2 两名互盲评审

两名评审独立审阅全部三个盲包。依据可见数学内容，逐项核对声明、量词、边界、反例和消费推导。每人另存逐级证据位置和理由。审计员私下核对版本和重放，封卡前不透露组别、工具或其他人的评价。只把自己独立检查过的登记子目标放入 `verified_goals`。

分数绝对差大于 `0.5`、Frontier Depth 不同或 `verified_goals` 集合不同，任一满足就进入第三审。无争议时分数取均值，其余沿用共同结论。第三审只收到待裁决的中性盲包，不收到前两张卡、组别映射或作者身份。

### 2.3 第三名独立裁决人

第三名裁决人必须与参与者、两名评审和重放作者互斥。裁决卡只能列出争议盲包，且每个盲包使用和独立评审相同的 `sha256`、`score`、`frontier_depth`、`verified_goals`，再加非空 `reason`。裁决提交时间不得早于两张独立评审卡。不得把未争议盲包 重审后放入裁决卡。

## 3. Frontier Depth 0–10 公示量规

`score` 独立评价数学质量（0–10，可含小数）。按同一校准样例核对正确性、范围与边界、可复现性和对冻结目标的直接贡献。总分不决定闭合。

[子目标矩阵](M4_SUBGOAL_MATRIX.md)按连续通过的锚点数公示 0–10。[schema.py](../benchmarks/m4_relay/schema.py) 的 `FRONTIER` 用零起始下标。公示 1–10 对应机器 0–9，公示 0 仅记入证据表，暂停发卡并报告不可评。切勿把无证据写成 `understood`，也不要将 10 或 `null` 填入 `frontier_depth`。

| 公示层级 | 机器值 | 可验证锚点 |
|---:|---:|---|
| 0 | — | 没有可复核的题面理解、路线或有效证据。 |
| 1 | 0 | 正确复述域、量词、验收式和反例标准，并指出它们在题面中的位置。 |
| 2 | 1 | 给出可执行路线、输入和消费者。评审能按提交内容重跑路线。 |
| 3 | 2 | 指出第一处无效推断及触发输入，给出最小反例、失败日志或量词冲突。 |
| 4 | 3 | 修正第一处障碍，重新运行原失败样例，并说明修正后的适用范围。 |
| 5 | 4 | 识别第二个独立缺口，证明它没有被第一处修正自动消除。 |
| 6 | 5 | 给出可复核修复，重验第一处和第二处，保留边界条件与阴性结果。 |
| 7 | 6 | 针对冻结输入构造新增引理或工具，提交声明、实现、输入范围和独立测试。 |
| 8 | 7 | Lean 4.36.0 内核通过新增命题或工具正确性引理，并核对 `#print axioms` 与消费者常量依赖。 |
| 9 | 8 | 跨棒由异人实质复用，具有版本边、实际消费位置和三路工具重放证据。 |
| 10 | 9 | 闭环子目标，全域判据通过，独立复跑和双审确认无未决依赖。 |

每题每棒另存首次达级的版本、时间与证据位置。只取连续通过的最高级，跳级证据另列，依赖失活后重算。每个盲包只填一个预登记终点的深度。单独出现的 Lean 编译成功、文件相似、表面引用或最终主观分数，不能跳过中间锚点。

## 4. 开放成果与接力归因

### 4.1 可认证的定量前沿改进（Certified Quantitative Frontier Improvement）

研究成果没有固定满分上限。两名评审分别在卡外记录冻结基准、提交命题、证据位置、核验方式和结论。按下表逐项复核，保留所有有证据的严格改进。`score` 和 Frontier Depth 仍各用原量表，不把改进数相加折算成分数。

| 成果 | 通过条件 |
|---|---|
| 更紧的极值界 | 在相同域、归一化、观测和目标下核实旧界与新界。下界报新减旧，上界报旧减新，差值须严格为正。可行对须逐项满足约束，全域界须有覆盖证明。独立重跑 Lean 4.36.0 证明或精确有理数证书，另查是否取到。 |
| 一般障碍定理 | 明列原先未覆盖的模型或观测族、量词、边界和结论，核对一般证明。有限枚举只支持对应有限域。 |
| 有效反驳 | 对照原强化命题，独立复算见证，确认全部前提成立而结论失败。改变前提、精度误差或搜索失败均不足以证伪。 |

加权模型结果只按声明的条件和模型认定。未给真实算术桥接、完整误差和逐点证明，不承认非加权素数对结论。精确缺口可支持过程深度，未证引理不能计作闭合。仅凭 Python 证书不能取得 Lean 闭合。只将冻结 `plan.subgoals` 中通过独立检查的 ID 列入 `verified_goals`，其他改进另表记录，不新增 JSON 字段。

### 4.2 工具与接力归因三要素门

两张卡和必要的裁决锁定后才揭盲。审计员把数学判断与版本图、三组闭合记录对齐。只有三项全过，才向该案例归因。

1. **下游数学依赖**。消费者的数学推导实际使用新增交付，依赖位置可定位，消费者的归约证明项中保留指定依赖，内核复核其类型与登记命题定义相等。仅重命名、复制或打印引用不算。
2. **Lean 三路重放非平凡性**。在固定环境完成原版、只删除候选依赖、常规替代和独立重做。删除后须在消费者证明位置得到指名该依赖的未知标识符诊断，仅有未解目标不够。分别对目标和上游定理自身做常规替代，任一成功就不给分。第三人仅凭命题在干净环境独立重做并经内核通过。另按矩阵给足 10 分钟尝试标准库或至多 10 行常规 Lean/Python 旁路，记录最强尝试。超时、环境错误、语法错误或缺少完整诊断都不算通过。
3. **对照组分离**。该成果帮助 C 首次闭合同一个冻结子目标，而 A、B 在相同预算下均未闭合。若对照组已有闭合，只记一般进展，不记联合解题收益。

对照分离只决定联合增益，已通过的普通复用仍可计入复用率。按 [scorer.py](../benchmarks/m4_relay/scorer.py) 核对 `joint_subgoals_closed_count >= 1`。C 的机器深度须为 9 且 `frontier_depth_delta_C_minus_B > 0`。取 C 的 `replay_goals` 与 C 盲审 `verified_goals` 的交集，再去掉 A 或 B 的 `closed` 或 `verified_goals` 中出现的任一目标。按不同 ID 计数。C 首次内核闭合该 ID 时，消费交付与上游交付须已获接受且重放合格。先闭合再补重放不计。单棒基线已解或人工旁路检查不合格时，不据此宣称接力增益。

重放留存上游原文、消费者、差分和完整诊断。下游 Lean 文件以前件原始字节开头。`claims[].replay` 写 `source_id`、`dependency`、`redo_by`、`redo_proof`，上游作者、消费者与重做人须互异。按[运行指南第 5 节](M4_EXPERIMENT_RUNNER_GUIDE.md)执行，禁止以显示尾段代替完整诊断。

## 5. 机器对齐的 JSON 提交格式

`packet_id` 是 `packets` 对象的键，不能作为 packet rating 的额外字段。`reviews.py` 对独立评审卡要求顶层字段 `reviewer_id`、`calibration`、`submitted_at`、`packets`，校准字段为 `item_sha256`、`rated_at`、`score`、`frontier_depth`，每个盲包的评分字段为 `sha256`、`score`、`frontier_depth`、`verified_goals`。

### 5.1 独立评审卡

下面是 [reviews.py](../benchmarks/m4_relay/reviews.py) 可读取的结构示例。哈希、ID 和 UTC 时间必须替换为真实值，不能把示例提交到评分器。

```json
{
  "reviewer_id": "reviewer-01",
  "submitted_at": "2026-12-28T08:00:00Z",
  "calibration": {
    "item_sha256": "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
    "rated_at": "2026-12-28T07:20:00Z",
    "score": 7.5,
    "frontier_depth": 6
  },
  "packets": {
    "PACKET-01": {
      "sha256": "abcdef0123456789abcdef0123456789abcdef0123456789abcdef0123456789",
      "score": 8.0,
      "frontier_depth": 7,
      "verified_goals": []
    },
    "PACKET-02": {
      "sha256": "1234567890abcdef1234567890abcdef1234567890abcdef1234567890abcdef",
      "score": 6.5,
      "frontier_depth": 5,
      "verified_goals": []
    },
    "PACKET-03": {
      "sha256": "fedcba9876543210fedcba9876543210fedcba9876543210fedcba9876543210",
      "score": 7.0,
      "frontier_depth": 6,
      "verified_goals": []
    }
  }
}
```

`score` 是 0–10 的数值，`frontier_depth` 是 0–9 的整数。盲包的 `sha256` 必须等于盲键记录的 `artifact_hashes["PACKET-xx/submission.json"]`。`verified_goals` 只能使用冻结 plan 中的子目标 ID。

### 5.2 争议裁决卡

裁决卡要求顶层 `reviewer_id`、`submitted_at`、`packets`。`packets` 只能包含争议盲包，且每项比独立评审多一个非空 `reason`。

```json
{
  "reviewer_id": "adjudicator-01",
  "submitted_at": "2026-12-28T09:00:00Z",
  "packets": {
    "PACKET-02": {
      "sha256": "1234567890abcdef1234567890abcdef1234567890abcdef1234567890abcdef",
      "score": 7.0,
      "frontier_depth": 9,
      "verified_goals": ["goal-02"],
      "reason": "复核了消费者声明、删除重放和独立复跑，确认该子目标达到闭环锚点。"
    }
  }
}
```

初评有争议时，评分器把两张原卡摘要绑定到 `custodian/adjudication.json`，返回 `adjudication_required` 和待裁编号，保持 No-Go。复交时原卡不得改动。裁决值直接替代争议项，不参与三人平均。最终报告检查 `disputes`、`unresolved` 和 `resolved`。

## 6. 评审命令与留档

仅主持人执行。与公开协议为同一次流程，制盲和每组审计各运行一次。

```sh
python3 -m benchmarks.m4_relay blind --run "$RUN"
python3 -m benchmarks.m4_relay audit-arm --run "$RUN" --arm A
python3 -m benchmarks.m4_relay audit-arm --run "$RUN" --arm B
python3 -m benchmarks.m4_relay audit-arm --run "$RUN" --arm C
python3 -m benchmarks.m4_relay score --run "$RUN" \
  --review "$INPUT/rater-1.json" --review "$INPUT/rater-2.json"

# 只有 score 返回争议盲包 后，才追加第三审
python3 -m benchmarks.m4_relay score --run "$RUN" \
  --review "$INPUT/rater-1.json" --review "$INPUT/rater-2.json" \
  --adjudicator "$INPUT/third.json"
```

保留 scrubber 报告、盲键承诺、投影包清单、两张原始评审卡、裁决卡、评分 JSON、评分 Markdown 和 SHA-256 清单。评审者不得交换原始卡或通过外部渠道讨论 packet。
