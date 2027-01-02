# V3.0 · PR 差异核对与 P0-4 Issue 执行单

2026-12-27 只读快照，仓库 `ProofMesh-org/ProofMesh-Bench-LAMPAS`。三个 PR 均开放，目标均为 `dev`。核对 GitHub head 与本地提交，三者共同 merge-base 为 `4dec9b541ac2b516649a3fa6b10f6df2a7fe634a`。先独立审查 [#106](https://github.com/ProofMesh-org/ProofMesh-Bench-LAMPAS/pull/106)，再逐块移植其余增量。以下没有执行合并或 Issue 写入。

| PR | 已核对的 head | 独立差异 |
|---|---|---|
| [#105](https://github.com/ProofMesh-org/ProofMesh-Bench-LAMPAS/pull/105) | `origin/pr-105` · `60b70397e50dd727c1e330ca402f316c6a9c932e` | 2 文件 +72/−12 |
| #106 | `origin/pr-106` · `b74ac9c4f12d87f4f7fb6032b5f16ed4edcdc3cf` | 10 文件 +1433/−108 |
| [#107](https://github.com/ProofMesh-org/ProofMesh-Bench-LAMPAS/pull/107) | `wt-725-v3-hardening` · `a4b97dde09ce94b79883cacae5539a70ac5f671e` | 9 文件 +1119/−507 |

### 文件级取舍

数字按 `git diff --numstat 4dec9b5...HEAD_SHA` 的增加/删除行数。`B/` 表示 `contracts/bench-1227/`，`R/` 表示 `rust/crates/pm-atlas/src/`。末栏标注移植批次，空白差异用 —。先看功能与回归语义，再处理文本冲突。

| 文件 | #105 | #106 | #107 | #106 已覆盖 | 独有增量与处理 |
|---|---:|---:|---:|---|---|
| `B/__init__.py` | — | 4/0 | — | 导出四态与晋级函数 | 保留，无需移植。 |
| `B/verifier.py` | 11/8 | — | 67/48 | 沿用原发现机制与宽松重放 | A 两支都去掉私人 Windows 路径，只取一次。取 #105 未找到返回 `None` 及 `lean_missing` 短路，兼容 #107 的 `PM_LEAN_BIN`。B 取 #107 单一声明删除、消费者位置缺名、检查类型或证明项直接常量，不相关错误与失败替代回到 `unverified`。 |
| `contracts/pm-bridge/local_contract.py` | — | — | 7/6 | 沿用既有公理白名单 | B 显式拒 `sorryAx`，捕获启动 `OSError`，要求唯一目标输出并返回 `stdout_truncated`，与删除诊断一起移。 |
| `B/handoff.py` | — | 147/3 | 162/48 | 强制草稿、四态、受控晋级、条件检查 | C 取六键显式存在与类型、来源扫描、正规相对路径、拒链接、流式复算 SHA-256、真实正整数 Token 或 null、父项唯一性与 DAG/条件传递、固定创建时间及分类一致性。保留 #106 的不信任调用者状态。 |
| `B/workbench_cli.py` | — | 7/7 | 6/3 | Host 成功后只存草稿，取消提交时知识同步 | C 只取普通文件读取与相对交接单目录的工件复算。舍弃 #107 提交前 `save_to_kb_v3`。 |
| `B/mcp_server.py` | — | 175/41 | 187/210 | 十工具、读取与派生、复核晋级、可选刷新与同步、逐调用遥测 | C 取发送前工件根和摘要校验。D 取每次异常单条追加、并发锁、关联字段与响应一致性检查。#107 仍是七工具且提前写正式库，禁止整文件替换。错误详情落盘前审查敏感信息。 |
| `B/atlas_client.py` | — | 8/0 | 70/49 | `impact`、草稿过滤和最低信任参数 | D 保留这些入口，补 #107 显式错误路径、30 秒 RPC 截止、EOF、帧长、响应结构与状态矛盾归 `query_failed`，测试进程回收。 |
| `R/lib.rs` | — | 5/4 | — | 公开检索评测类型和函数 | 保留。 |
| `R/main.rs` | — | 53/4 | — | `eval-retrieval` 参数、报告与失败退出 | 保留。 |
| `R/resident.rs` | — | 697/23 | 370/135 | 四态过滤、反驳反向 BFS、影响查询、增量短路、排序与检索评测 | E 另取全祖先资格检查，补 `parent_ids`、`referenced_decls`，拒缺父、环、重复 ID 与静态未验声明。取等长同时间戳改写、坏文件回滚、删除恢复、替换清旧词与有序插入。F 独立取 stdio/HTTP 8 MiB、头 16 KiB、32 连接、10 秒 I/O、异常头拒绝。保留草稿跳过与失活传播。 |
| `docs/BENCH_1227_V3_GUIDE.md` | — | 27/9 | 25/8 | 十工具、隔离、失活与评测 | A 仅移植可移植路径示例，其他说明随对应批次更新。舍弃七工具版说明。 |
| `tests/test_bench_1227_v3.py` | 61/4 | 310/17 | — | 四人接力、失败零 KB 写入、证伪传播、真实 CLI 评测 | A 取 #105 命令优先级、缺 Lean 不调用底层、五态 stub，保留现有十工具测试。B 改写“替代失败即不可替代”的旧期望。 |
| `tests/test_v3_hardening.py` | — | — | 225/0 | #106 有正常路径和部分失败路径 | A–F 拆取 11 项测试。修正导入期对 `None` 取下标、七工具参数集和正式文件断言，提交成功应核对带回执草稿的共同字段与摘要。两项 Rust 回归在 `resident.rs` 内随 E 移植。 |

**最小跟进 PR 只做 A**。从合入后的 dev 建分支，按上表选取 #105 探测与测试片段、#107 环境变量与指南路径片段。优先级为显式命令、`LEAN_COMMAND`、`PM_LEAN_BIN`、PATH。缺程序时验证返回未核验且无隐式回退，有程序时跑 Lean 4.36.0 真重放。未启动进程的耗时单列，禁止把占位零当实测。

**后续验收清单**。B 要以无关 `attribute`、跨行 `#check`、截断及坏替代作反例。未传替代只说明直接依赖。C 把校验放到发送前且不落正式文件，验证坏工件未发请求、远端失败零 KB 写、非作者晋级。D 在十工具上重跑 140 次并发异常及超时、断连。E 复跑失活、严格检索、冷暖刷新及覆盖写入。F 验证超大请求与并发上限后服务可恢复。每批重新核对固定文件哈希、差异和测试，独立审查。保留 #105、#107 的来源记录直到对应增量有验收结论，勿整提交叠加。

## P0-4 · 人工执行区

只读核对了九个 Issue 的标题、正文与状态。#95、#62、#59、#11 开放，#85 已于 2026-12-27 关闭（`completed`），当前跳过且不补评。#38、#36、#40、#102 开放。远端附注标签 [archive/v2.2-final](https://github.com/ProofMesh-org/ProofMesh-Bench-LAMPAS/tree/archive/v2.2-final) 解引用至 `246e88c1fef1a44bee3d5d0c13aa5990272b5582`。

以下整块供已登录的维护者在 Bash 4+ 与 jq 环境审阅后执行。先只读核对全部九项，保存三项待编辑 Issue 的原始标题与正文至当前目录下的私有快照目录。每次写入前紧邻重查目标的状态和更新时间。有变化即中止并重新人工核对，#85 只作关闭状态断言，重开也不自动处理。检查与写入之间没有原子锁，中断后核对已完成动作和快照，不要整块盲重跑。

```bash
(
set -euo pipefail
umask 077
repo=ProofMesh-org/ProofMesh-Bench-LAMPAS
archive='https://github.com/ProofMesh-org/ProofMesh-Bench-LAMPAS/tree/archive/v2.2-final'
backup=$(mktemp -d ./p0-4-issues.XXXXXXXX)
printf 'Issue snapshots in %s\n' "$backup"
declare -A expected=(
  [85]="CLOSED 2026-12-27T14:33:20Z"
  [95]="OPEN 2026-12-26T12:18:06Z"
  [62]="OPEN 2026-12-26T19:47:02Z"
  [59]="OPEN 2026-12-25T09:50:39Z"
  [11]="OPEN 2026-12-25T09:51:29Z"
  [38]="OPEN 2026-12-25T09:51:04Z"
  [36]="OPEN 2026-12-25T10:50:15Z"
  [40]="OPEN 2026-12-25T09:51:16Z"
  [102]="OPEN 2026-12-27T15:27:24Z"
)
check_issue() {
  local id=$1 data observed
  data=$(gh issue view "$id" -R "$repo" --json number,state,updatedAt,title,body)
  observed=$(jq -er --argjson id "$id" 'select(.number == $id) | .state + " " + .updatedAt' <<<"$data")
  [[ "$observed" == "${expected[$id]}" ]] || { echo "Review changed issue #$id" >&2; exit 1; }
  if [[ "$id" =~ ^(38|36|40)$ && ! -e "$backup/$id.json" ]]; then
    printf '%s\n' "$data" > "$backup/$id.json"
  fi
}
for id in 85 95 62 59 11 38 36 40 102; do
  check_issue "$id"
done

check_issue 95
gh issue close 95 -R "$repo" --reason 'not planned' --comment "固定源复核刷新依赖的 research/multi_premise 已随 #104 移除。此旧版黄金产物任务至此归档，V3.0 进展见 #102。历史版本 archive/v2.2-final 见 $archive"
check_issue 62
gh issue close 62 -R "$repo" --reason 'not planned' --comment "V2.2 首测 INT-4 总装所需旧链路已随 #104 归档。独立复跑和开测判定转入 #40 的 M4 方案。历史版本 archive/v2.2-final 见 $archive"
check_issue 59
gh issue close 59 -R "$repo" --reason 'not planned' --comment "V2.2 首测 INT-1 多前提接入与 E1 计分退出当前计划。#102 下保留假设审查与独立核验，旧任务不再续接。历史版本 archive/v2.2-final 见 $archive"
check_issue 11
gh issue close 11 -R "$repo" --reason 'not planned' --comment "旧 MathSwarm 独立模块规划由 #102 取代。反例适用性和异人复核纳入五阶段接力，停止旧模块排期。历史版本 archive/v2.2-final 见 $archive"

check_issue 38
gh issue edit 38 -R "$repo" --title '[V3.0 · P0-3] 真实 ProofMesh Host 双台联调与四人断点接力' --body-file - <<'BODY38'
关联 #102，替代旧派发链路。交付脱敏的真实 Staging 回执、交付版本图与故障复跑记录。

- [ ] PG16，PROOFMESH_CAPABILITIES=core,projects，PROOFMESH_RUST_MCP_LEASE_TTL_SECS=3000，同项目绑定 research-1227 3.0.0 与 lean4-proof 0.1.0。
- [ ] A 研究 30 分钟后交卷退出，B 新上下文只读工单与交付，C 非作者退修并用 STATEMENT_FALSE: 验证失活传播，D 接修正版跨台核验。
- [ ] 测试超时幂等重放、单台暂停恢复、知识同步权限及 dispatch-guard。零人工搬运聊天、零草稿污染、版本可追溯率 100%。模拟回执单列。
BODY38

check_issue 36
gh issue edit 36 -R "$repo" --title '[V3.0 · P0-2 / M4] 冻结可判定子目标与独立检索标注' --body-file - <<'BODY36'
关联 #102、#40。分开封存题面、判据与独立标注。

- [ ] 先做隔离的 30 分钟单棒试跑，有限回归题不计分。冻结七道参数化证明题和一道独立开放挑战的声明、平均或逐偶数范围、输入域、Lean 4.36.0 或 Python 判据及版本哈希。
- [ ] 另备 25–40 条真实查询，覆盖条件过滤、反例、失活和至少五条预期空命中。答案与评测标注隔离于参试检索库。
- [ ] 交 pm-atlas eval-retrieval 原始报告。Top-5 ≥ 90%，条件误标 0，空命中与失活传播全对，实际刷新 ≤ 60 秒。另核 CLI 通过状态。
BODY36

check_issue 40
gh issue edit 40 -R "$repo" --title '[V3.0 · M4] 多 Agent 断点接力 A/B/C 对照与双盲验收' --body-file - <<'BODY40'
关联 #102。真实种子库、#36、#38 和内部演练通过后启动。

- [ ] 同模型版本、同单棒时长和总预算。A 独立后汇总，B 普通 GitHub，C 结构化交接与精准检索。D 专项插件另轮。
- [ ] 强制清空上下文，每棒另给 15 分钟独立上传。交全量工件、回执、SHA-256 与中断标记。
- [ ] 预登记接手耗时、错误重踩、Top-5、实际复用、污染、版本追溯、联合解题七项，另报前沿深度与单位成本。两名互盲评审校准，第三人裁决。按预冻结门槛决定是否扩大。
BODY40

matches=$(gh api --paginate "repos/$repo/issues/102/comments" --jq '.[] | select(.body | contains("<!-- relay-m4-v1 -->")) | .id')
if [[ -z "$matches" ]]; then
  check_issue 102
  gh issue comment 102 -R "$repo" --body-file - <<'BODY102'
<!-- relay-m4-v1 -->
补充 V3.0 科研层规程。主线并行探索新结构，每条须有可计算对象、反模型边界和可独立检查的局部命题。每轮再做一次跨路线综合，用已接受版本拼接条件。

Stage 0 维护障碍图与黑名单，开 3–5 路 → Stage 1 自由探索并交六字段草稿 → Stage 2 异人反驳，检查量词、短和与支撑 → Stage 3 Lean 内核核验与依赖重放 → Stage 4 综合并回传 1–2 条缺失桥接引理给 Stage 0。

M4 同时记录 Frontier Depth。理解问题 → 找路线 → 识别并克服第一障碍 → 识别并克服第二障碍 → 新引理或工具 → 内核核验 → 跨棒真实复用 → 子目标闭合。归因要求真实依赖、难以低成本替代、完成对照组未解题。执行见 #38、#36、#40。
BODY102
fi
)
```
