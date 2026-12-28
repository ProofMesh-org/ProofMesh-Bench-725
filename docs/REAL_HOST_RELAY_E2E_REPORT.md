# P0-3 · PG16 上的双台接力实测

**通过。** 2026-12-27（UTC），在私有项目 `parity-relay` 内同时启用 `research-1227@3.0.0` 与 `lean4-proof@0.1.0`。本次工作叠加在 PR #106（`b74ac9c`）上。两份清单、Host、Atlas、Lean、Verifier 和 Worker 均使用真实实现。每轮从空库开始，隔离目录随进程退出清除，仅保留脱敏证据。

## 验收结果

| 验收项 | 结果 | 检查依据 |
|---|---|---|
| 跨账号、零聊天记录 | 通过 | 4 个独立模型会话各用一个成员身份。B 从一个 work ID 开始，只用 3 种读取工具。另有全自动进程级重放 |
| 未复核内容进入正式 KB 或 `/knowledge` | 0 | 自动回归 10 份交付，9 份有复核记录的正式文档，1 份普通退修只留在 `_drafts`。模型实测分别为 6、5、1 |
| 版本、交付和工件 | 100% | 自动回归 11/11 条来源（跨台 5/5）、10/10 份交付、18/18 个工件。独立模型实测 4/4 条来源（跨台 1/1）、6/6 份交付、10/10 个工件 |
| 证伪失活 | 通过 | 同一常驻 Atlas 在刷新前后分别返回 `false → true`，两跳下游均标出反驳来源 |
| Lean 晋级 | 通过 | D 本地内核及三路重放、Host 受信 L1 回执、C 独立重编和非作者接受均成功。复核前 L1 成功仍不发布 |
| 故障与隔离 | 通过 | 提交响应断开、跨秒重放、两台分别停启、权限拒绝、守卫重放及释放、异常清理均实测 |

三轮各自使用独立数据库。**模型会话轮**验证实际接棒，**自动回归轮**固定输入和期望，**30 分钟轮**给自动回归中的 A 留足实际研究时间。下文分别记录，避免混用不同运行生成的 UUID。复核者为独立测试账号，实验没有发布真实科研条目或替代人工审稿。

## 复现条件

合入 `dev` 的 #113 后，当前脚本用带随机标记的 Lean 前端独立复核 Host 叶子。三路重放在原始 `roughSquare` 源码后追加消费者 `sieveWindow`，只删除完整的 `roughSquare` 声明，再核对消费者的缺名诊断和替代证明的类型等价性。`replay.json` 保存追加的源码和组合文件的哈希。下文删除局部 `have` 的记录属于合并前的历史运行。

2026-12-28 UTC 的合并联测中，两份 L1 正例均为 `verified`，原始叶子源码哈希保持不变，消费者重放均为 `replaceable_wrapper`。失败叶子及伪造复核回执只能得到 `reviewed`。M4 离线演练单独按草稿工件哈希重编受托管的 Lean 文件，不能用这条路径晋级 PM 交付。

Linux x86_64，Python 3.14.10（代码要求 3.11+），Podman 5.8.9。PG16 容器使用本地缓存镜像 `docker.io/library/postgres:16`，实测 `16.16 (Debian 16.16-1.pgdg13+1)`，镜像摘要 `sha256:e8a7960781a4aeb21928aa4565124f0e469bd27e0bcc4321d8b9102145312f84`。

| 输入 | 版本与内容指纹 |
|---|---|
| Host `GET /api/runtime` | `4.3.1`，提交 `c062dadebe8aab4d7cefba676f073f5025aa2ff8`，`database_backend=postgresql`，`backend=lean` |
| `pm-host` SHA-256 | `b0920a3a47ae66e1f8d01befd8d4d8cfd2aff11fe83001116f1fa891225814ed` |
| `pm-atlas` SHA-256 | `fe71d16630e8edb35da1de0f1d8932abd2bc499caabbffc0e2648908e6934235` |
| `pm-verifier-server` SHA-256 | `0bb0e6e6e4af95f25da53d7171385f96c458e6d9b91bd5306b7e97cd29db852a` |
| `pm-worker` SHA-256 | `60a866022f1001aa4b229cc7ee8d90daba8460c932a52f593646f30f0473d754` |
| Lean | `4.36.0` Release，提交 `611c117bfaf7b7ae1cfcf246ce6fba31e8f509e9` |
| 研究台清单 SHA-256 | `c1593e67bd2e4608da04e2f69f10d68c5c1ae51ac0523490d57e97c5c4611dc2` |
| 证明台清单 SHA-256 | `121a585cdb378a2e12ceca8f25d62edcf9e48e889b6b3518299f67572c65de27` |

`ProofMesh-Verifier/examples/lean4-proof.json` 是验证请求样例，含 `manifest_version` 和 `capability`。绑定使用 ProofMesh 的 `tests/cross_repo/workbenches-v1.json` 锁定的完整清单 `rust/crates/pm-host/tests/fixtures/bench-lean4.json`。脚本先校验文件原始 SHA-256，再与请求样例交叉核对 `lean4-proof`、`0.1.0` 和 `leaf_proof → lean4:l1`。Host 二进制版本以运行时返回值为准，清单来自只读参考检出 `81179bd5`。

### 运行方式

在本仓根目录执行。先将 `PM_ROOT` 和 `PM_VERIFIER_ROOT` 指向已有的 Host 与 Verifier 工作树。下例按默认构建路径配置，预制二进制在其他位置时可直接指定绝对路径。Verifier 目录需含请求样例与 `target/debug/{pm-verifier-server,pm-worker}`。使用已安装的 Lean 和同目录 Lake，Worker 保持上游默认沙箱策略。

```bash
export PM_ROOT="$HOME/src/ProofMesh"
export PM_VERIFIER_ROOT="$HOME/src/ProofMesh-Verifier"
export PM_HOST_BIN="$PM_ROOT/rust/target/debug/pm-host"
export PM_LEAN_MANIFEST="$PM_ROOT/rust/crates/pm-host/tests/fixtures/bench-lean4.json"
export PM_ATLAS_BIN="$PWD/rust/target/release/pm-atlas"
export LEAN_BIN="$HOME/.elan/toolchains/leanprover--lean4---v4.36.0/bin/lean"
export LEAN_COMMAND="$LEAN_BIN --stdin"
export PM_RELAY_SCRATCH="$HOME/.cache/pm725-relay"
mkdir -p "$PM_RELAY_SCRATCH"
export TMPDIR="$PM_RELAY_SCRATCH"

python3 scripts/run_real_host_relay_e2e.py
python3 scripts/run_real_host_relay_e2e.py --study-seconds 1800 > "$PM_RELAY_SCRATCH/relay.jsonl"
python3 -m unittest tests/test_real_host_relay_e2e.py -v
python3 -m unittest tests/test_bench_1227_v3.py tests/test_v3_base_hygiene.py -v
python3 -m unittest discover -s tests -p 'test_*.py' -v
```

默认运行仍执行全部故障、双台、独立复核、内核及受信 L1 检查，仅将 A 的枚举截在 `N=1000`。标准输出为脱敏 JSONL，最后一行 `PASS` 在清理成功后写出。没有 `PM_HOST_BIN` 或缺少本地 PG16 镜像时，unittest 只跳过在线类，离线回归照跑。直接运行脚本会报出缺失条件。没有连接现有数据库或降级为模拟服务的选项。

### 环境与身份

- Podman 使用 `--pull=never --network=none`。PG 数据目录为内存文件系统，`listen_addresses` 为空，只共享本次测试目录里的 Unix 套接字。`pm-host --migrate` 与 `pm-host --check-migrations` 均退出 0。迁移台账 45 行，最高版本 47。测试观察者用容器内只读 `psql` 核对版本与 L1 台账，所有业务操作经 v4 HTTP。
- Host 使用 `PROOFMESH_CAPABILITIES=core,projects`、`PROOFMESH_RUST_BIND=127.0.0.1:<空闲端口>`、`PROOFMESH_RUST_BACKEND=lean`、`PROOFMESH_RUST_BACKGROUND_TASKS=1`、`PROOFMESH_RUST_PLANNER_CAN_CREATE_TASKS=true`、`PROOFMESH_RUST_MCP_LEASE_TTL_SECS=3600`。长租约覆盖 30 分钟研究及提交时间。
- `PROOFMESH_RUST_MEMBER_TOKENS` 为各账号独立生成随机令牌。`project-admin` 建项目并管理绑定。A、B、C、D 分别为 `agent-a` 至 `agent-d`，主角色均为 planner，以便实测作者身份拒绝、派生工单与复核。另设项目内 prover `reader` 和项目外 planner `outsider`。
- `PM_VERIFY_DELIVERY_LANES=L1` 限定本项目，队列只监听回环，环境 `lean436:l1`、Worker `relay-l1`。用 `lake update` 在临时空工程生成实际清单，Worker 对照工具链、版本与清单哈希。提交凭据、Worker 凭据、回执密钥分别生成，Agent 只接收本账号令牌。
- 使用 `workbench_cli.py bind` 和 `workbench_cli.py mcp`（`mcp_server.py` 的 stdio JSON-RPC），各账号的 HOME、outbox、遥测独立。共享区只有本次 `kb/v3`。建项目、权限负测、只读审计与守卫通过 `PMBridgeClient`。自审负测直接经桥的 HTTP 层发送作者身份，确保请求到达服务端。

## 独立模型会话实测

四个会话均从空上下文启动，各自使用一个常驻 MCP 进程。协调端只指定角色、步骤和工单定位符，通过本地 Unix 套接字转交工具参数与返回值，按原始 UTF-8 字节计算工件哈希。下一棒没有收到上一棒的聊天、交付正文或工具输出副本。B 从 `origin` 自行取回证据，D 从 `revision` 自行取回修正后的命题。A/B/C/D 分别成功调用 4、36、47、24 次工具。耗用 token 未提供，字段为 `null`。

以下为 2026-12-27 UTC 实际调用摘录。`P` 表示 `/api/v4/projects/parity-relay`，省略请求头、临时端口和目录。

| UTC | 操作 | 读回结果 |
|---|---|---|
| 15:50:58 | 管理员 `PUT P/benches/{bench_id}` 两次 | 两台均为 revision 1，enabled |
| 15:51:26–40 | A `pm1227_pm_claim`、`pm1227_pm_submit_handoff` | 试填 verified 被剥离。`originstudy` 为 draft，正文记录根 2、3、4、5 与平方 4、9、16、25 |
| 15:51:53 | 作者 `POST P/deliveries/{id}/review` | 403 `self_review_forbidden`。`/knowledge` 为空，随后终止 A 的 MCP 进程 |
| 15:52:21–31 | C 查 Atlas、核算样本、`pm1227_pm_review` | 初始 `kb_empty`，接受后 `handoffs/originstudy.json` 可检索 |
| 15:52:52–15:54:12 | B 仅用 `pm1227_pm_get_work`、`pm1227_pm_get_delivery`、`pm1227_atlas_query` 读取，再建单、认领、提交 | `edgetest`、`downstream`、`revision` 均引用已接受的 `origin@1`。下游仅作为有前提的推论 |
| 15:54:51 | C 普通 `needs_revision` | 区间端点含糊，`_drafts/revision.json` 保留，无知识写入 |
| 15:55:13–51 | C 接受条件推论，再以 `STATEMENT_FALSE:` 退回 `edgetest` | `k=5`、`gcd(5,6)=1`、`5²=25` 反驳了严格大于 25 的断言。`barriers/edgetest.json` 为 refuted |
| 15:55:24 → 15:56:04 | `impact("edgetest")` 前后对照 | `downstream.needs_recheck` 从 false 变 true，`invalidated_by` 从 `[]` 变为 `["edgetest"]` |
| 15:56:10–15:57:00 | B 由工单事件读取旧交付与退修意见，再认领并提交。C 复核 | `revision@2` 的 `revisedbound` 为 reviewed。旧版仍可追溯 |
| 15:57:46–15:58:29 | D 建 `formal`、认领、`pm1227_lean_verify`、提交 `leaf_proof` | `sources[]` 精确指向 `revision@2`。原文及三路重放可复核 |
| 15:58:40–15:59:23 | Host 核验 L1 回执，C 单独重编并接受 | C 重编 431 ms，`lemmas/formalbound.json` 为 verified，`unconditional_only=true` 命中 |
| 15:59:33–56 | 检查来源、复核、知识、守卫、回收 | 5 张工单，6 份交付，5 条知识，1 份普通退修草稿。队列、Host、PG16、临时目录均已回收 |

### 模型会话的版本链

| 条目 | 交付版 | 本地状态 | delivery_id | 交付正文 SHA-256 |
|---|---|---|---|---|
| `originstudy` | `1` | `reviewed` | `257c270e-b9dd-436a-8339-7075027f6638` | `43a4b5ee534d292775f42d65c99ffe16c970fe7e2f6c1fa5b4c535d674e0d9f3` |
| `edgetest` | `1` | `refuted` | `3d685b6c-f511-4803-8955-58f7755b4ac1` | `e9c8ef21bcb5fdaedacbeea79ca5bc8e3c8c626eabfa3870ffb001b2d044f3fc` |
| `downstream` | `1` | `reviewed` | `aba8fe74-e7e4-47a1-a23b-57a043655f6f` | `ba674c2eb0bc002febef2f08f093cd466f513641bf20492479b80c9aa4117f94` |
| `revision` | `1` | `draft` | `bf95c067-fb65-4353-8a79-7ac22da02e93` | `fd31514ab6d887ff0fa75c3050372dc8913feeb532a762039b874d9b40f30e28` |
| `revisedbound` | `2` | `reviewed` | `27c4757f-8ee6-489c-adfb-081d104b7c0c` | `846caaedfd296ff26beb69db313859ad1ea669eda99e58b37e12597145ca7ab9` |
| `formalbound` | `1` | `verified` | `2f4716b4-01cc-4633-949f-43d2f58d0421` | `657b9e5e018fb078399359bbb51735cf0f6f9cdec5a173a899cf12b162a4739d` |

D 实际交付的原始 Lean 源码如下，UTF-8、LF、末尾保留一个换行。它只证明给定筛选条件下的局部平方界。数值探针没有被标为已证明的奇偶墙结论。

```lean
import Init
section
theorem sieve_square_bound (n k : Nat) (hn : n < 25) (hk : 1 < k) (hc : Nat.gcd k 6 = 1) : n < k ^ 2 :=
  by
    have hmin : 5 ≤ k := by
      by_cases h : 5 ≤ k
      · exact h
      have cases_k : k = 2 ∨ k = 3 ∨ k = 4 := by omega
      rcases cases_k with rfl | rfl | rfl <;> revert hc <;> decide
    exact Nat.lt_of_lt_of_le hn (Nat.pow_le_pow_left hmin 2)
end
```

| 验证 | 实测结果 |
|---|---|
| D 的 `#print axioms sieve_square_bound` | `[propext, Quot.sound]`，退出 0，460 ms，无占位证明 |
| 三路重放 | 原版 415 ms 通过。删除 `hmin` 后 347 ms 退出 1，报 `Unknown identifier hmin`。内联替代 349 ms 通过。判定 `replaceable_wrapper`，不主张此依赖不可替代 |
| Host L1 请求 | `v4-dbe651c7f6611ee891114182d6f47a1e17736e480d346aae`，Worker 用时 564 ms，`trusted=true`、`passed`、`verified` |
| Host 组装源码、D 原件、C 回执三者 SHA-256 | `15d26e79c2028c852ba0abf4da90214005615374a13a3f3a40b44ead9dee3e0d` |
| 删除版与替代版 SHA-256 | `10187066d8c336823ad15a2284447e31f9a313ac1df34e60ff9bb00c536b8427` 和 `8306d446d1f40db13e0a58303419f7e007147616a02d737ee5212d3f0798f5e6` |
| D 的内核回执与三路结果 SHA-256 | `8afc1bccee19baaca20ad32baebb0cd0a2a99f7af5f4fb2abfd3f57c91d214e9` 和 `0ec3b1dd65cf70b89b9bb8765c442fc096ead8edcde8f0bfb0bf4cd8230d6327` |

## 自动回归与故障注入

以下摘录来自默认运行，UTC 16:07:59–16:08:17，含建库与清理共 18,357 ms。脚本固定角色操作，可逐条复跑，不需要模型服务。A 枚举 `10 ≤ N ≤ 1000` 的偶数，统计 `5 ≤ k ≤ N−k` 且两数都不被 2、3 整除的无序数对。得到 27,556 对候选，其中 8,054 对均为素数。B 在新解释器、空工作目录、关闭标准输入的条件下，从交付内工件重建数据，按另一种计数方法对每个较小加数二分查找可用伙伴上界。

| UTC | HTTP 或 MCP 步骤 | 断言 |
|---|---|---|
| 16:08:01–03 | `--migrate`、`--check-migrations`、`GET /api/runtime`、`POST /api/v4/projects`、双 `PUT`、`GET P` | 回读两份完整清单均与原文件匹配 |
| 16:08:03 | A `POST P/work/survey/deliveries` | 回环转发器收到真实 Host 200，读取完整回执后丢弃 TCP 响应。MCP 报网络错误并被强制终止。Host 已存 pending，outbox 为 prepared，KB 零文件 |
| 16:08:03–04 | 作者自审、同键异文、重启后跨秒同键同文重放 | 分别为 403、409 `request_id_conflict`、原回执。改正文在本地 outbox 也被拒绝。交付列表和事件各只有一次提交 |
| 16:08:04 | 检查 `goal/findings/assumptions/evidence/barriers/next_steps`、文件及 Atlas | 服务端和草稿均为 `draft/unverified`。仅有 `_drafts/roughsurvey.json`，刷新后即使 `include_drafts=true` 仍不可见 |
| 16:08:04 | `POST P/knowledge` 与 `GET P/knowledge` | 项目内 prover 写入 403 `planner role required`，非成员 planner 读写均 404 `project_resource_not_found`。待审来源建单被拒 |
| 16:08:05 | 错配交付与另一草稿的复核、普通退修、条件复核、仅用保留前缀证伪 | 错配被客户端在提交复核前拒绝，原交付仍 pending。`repair@1` 留在草稿。Host 列表仅给 `squareedge@1` 标记 `STATEMENT_FALSE` |
| 16:08:05–06 | `impact`、重新认领 `repair`、提交 v2，C 接受 | 两跳失活见下。引用正确交付 ID 但版本填 1 时，Host 返回 `accepted_source_version_required` |
| 16:08:06–10 | 暂停研究台，D 在证明台建单、认领、交付，C 接受 | 研究台 revision 2，建单与认领均 `bench_paused`。历史来源可读。证明台 `leaf` 完成 L1 和独立复核 |
| 16:08:10 | `POST P/work/leaf/dispatch-guard` 及 `/release` | 见下方守卫记录 |
| 16:08:11 | 研究台恢复至 revision 3，证明台暂停至 revision 2 | 证明台建单与认领均 `bench_paused`。研究台原等待项 `backlink` 和新建项 `merge` 均获首个租约并交付、接受 |
| 16:08:11–16 | 证明台恢复至 revision 3 | `replayleaf` 保留原版本，成功认领、交付、L1 验证与复核。两台清单未变 |
| 16:08:17 | 重读所有工单、交付、来源、outbox、KB、知识详情 | 11 条来源全匹配，待审列表为空。清理成功后输出 `PASS` |

`/knowledge` 是通用的规划角色写接口。草稿隔离由 1227 的提交与复核流程实现，Host 按身份和项目范围授权。已授权的规划者若自行直接调用通用接口，Host 不负责判断任意正文是否为研究草稿。

### 反驳与派发守卫

已接受 PM 版本不能改判。测试让 C 先接受两条明确依赖假设的条件推论，另保留一份可证伪的待审命题。PM 的 `source` 始终指向已接受版本。Atlas 的 `depends_on` 和 `derived_from` 则表达数学依赖。`pm1227_pm_review(refresh_atlas=true)` 触发刷新。独立观察进程在同一条常驻 stdio 连接上刷新并调用 `impact`，没有手工写入失活字段。

```text
impact squareedge    before                             after
oddomega depends_on  needs_recheck=false, by=[]         true, invalidated_by=["squareedge"]
pairrule derived_from needs_recheck=false, by=[]         true, invalidated_by=["squareedge"]
impacted_count       2                                  2
```

守卫使用**工单种类** `theorem_node`，并绑定 delivery ID、work version、lease epoch、manifest version、bench ID、交付内容哈希、证据等级及 120 秒 TTL。普通研究交付、L1 通过但仍待审的叶子、错哈希均获 409 `dispatch_target_not_current`。已接受且已核验的叶子获取成功，同参重放保持同一到期时间，工单详情可回读。活动守卫阻止暂停，返回 409 `dispatch_guard_active`。释放两次均 `active=false`，原 ID 再获取返回 409 `dispatch_guard_id_reused`。先释放新 ID 再获取则为 409 `dispatch_guard_id_released`。

### 自动回归的完整交付账本

| 条目 | 交付版 | 本地状态 | delivery_id | 交付正文 SHA-256 |
|---|---|---|---|---|
| `roughsurvey` | `1` | `reviewed` | `8861f4ff-0f3c-4610-98ca-02828bfb4525` | `1bcfde5feebf41f018b30bd67605b40de1cc4c8f56de4b528257ba5e80d6008d` |
| `squareedge` | `1` | `refuted` | `86223d1b-7b8d-40dc-ae3b-84bccb7d4f8e` | `f0feb3b712d13ba2c772ad45eb28db34ddcbee5d473a9d45ee5370fbc00e4654` |
| `oddomega` | `1` | `reviewed` | `adb09b76-772e-4406-a09e-dd8e6aec5d0d` | `68ccf0871cab114bc93eff7770c95b3d2ac9d0ceb3399d6a6a015f08d78723db` |
| `pairrule` | `1` | `reviewed` | `0d52b47d-b1d0-4bd7-9dc0-80bb55e947b1` | `0da1ffb320d74a068b87b3870d8dcc8aaffba8dc9577b7d58a19070c686b3eba` |
| `repair` | `1` | `draft` | `36138044-d790-40f1-b037-affc8821b894` | `eb4d465945d5c2070b8af7e6d578c95f3e8bc14628fb5419ad879b40250bce3a` |
| `strictwindow` | `2` | `reviewed` | `c87947d7-d66b-40fb-9a49-167d20c6f1a1` | `79b364bfe06f7330e71aaad97820b5b69bf658a990f34be6d6c76d8256c07ca8` |
| `leaf` | `1` | `verified` | `fe1ca463-62a1-46cd-b987-97dd503a820b` | `b968d34d76828bff0f097c3b31ec8f174f17ed0bc9a22d4c84e309f4eb443b03` |
| `backlink` | `1` | `reviewed` | `22f766fc-28d4-426b-84d3-459838a6f847` | `6fa456b3170e88d048c25586475b44113076906ae89381d085a5414c9a4c1d9c` |
| `merge` | `1` | `reviewed` | `3efc7389-7ede-4184-bcb9-1936455612d1` | `6626e6397dccf4265362d5692024907748d7e8e622d7a0a6307217cbac01b667` |
| `replayleaf` | `1` | `verified` | `b8526578-86c9-40f4-9155-3313280da247` | `cd984290e4c1d1fd74702f2107256f44e110d96e9477e3ed717df920e7a6d693` |

`source` 等于 Host 排序后 `sources[]` 的首项，空来源时为 null。`squareedge`、`oddomega`、`pairrule`、`repair` 各引用 `survey@1`，`backlink` 引用 `repair@2`，两个 Lean 工单各合并 `survey@1` 与 `repair@2`，`merge` 合并 `leaf@1` 与 `repair@2`。逐条检查摘要、详情、提交事件、复核者及版本。两份历史退修版均保留。

`content_sha256` 覆盖含末尾 LF 的交付 JSON。`config_sha256` 覆盖排序后的紧凑 JSON，`input_fingerprint` 等于 `sha256:<config_sha256>`。每个工件的原始 UTF-8 字节与交付内嵌副本、`artifact_hashes`、本地文件以及已发布条目中的副本相符。L1 请求的 `content_sha256` 单独覆盖 Host 从冻结命题和 `proof_body` 组装的 Lean 源码。校验器逐项核对 11 个请求字段、受信 Worker、租约、轮次及结果。

| 工单 | Verifier request_id | Worker 用时 | Host 状态 |
|---|---|---|---|
| `leaf` | `v4-ba25a9941abfb01560b984dfa3d9ade1dd6bea75daaa195d` | `682 ms` | `verified` |
| `replayleaf` | `v4-b37334fa879d0f208c952b872c384987dc3924ddae0121b9` | `632 ms` | `verified` |

自动回归的 `roughSquare` 证明 `p ≤ k → ¬ k*k < p*p`。两次原文哈希均为 `bd15ac0bd048ec246c779904dbcf6758e422b4bebac079fc201a5deb86f09223`，公理列表为空，删除 `floorBound` 报错，内联替代成功。重跑时交付 UUID、时间和含计时的工件哈希会变化，脚本按本次实际字节重算。

<details>
<summary>默认运行的 18 个工件 SHA-256</summary>

| 工件 | SHA-256 |
|---|---|
| `backlink/finding.txt` | `dfe25dc17e5e3f2acc2ea346da1e15d8b9dab02e06893351f79a319990d76bea` |
| `leaf/kernel.json` | `1750f5f2db93d904b43bdc02f00d1cb325685337d1d5fb666547b2f73ce52ce1` |
| `leaf/original.lean` | `bd15ac0bd048ec246c779904dbcf6758e422b4bebac079fc201a5deb86f09223` |
| `leaf/removed.lean` | `fedb8b941c6f1846e33a3f6602fd44aaebf0679d6f028331c6af7379beda9ebd` |
| `leaf/replacement.lean` | `1463683a28f0dbe41d163dff5b07d7736f04fcb57dda06b824998c19e5f8ceb4` |
| `leaf/replay.json` | `5d3593d1a74d50753225cab68da9e0d4a41939ef898b317f98fca65629b80d9e` |
| `merge/finding.txt` | `8dd55f5001218a3539ae0d8a353828fd90f13ddcc6d22b9411b7d8f4320811ab` |
| `oddomega/finding.txt` | `0bcfd034e79037c599b31930b9c1207a39dd6e611fdb4edab9dae207ba53176c` |
| `pairrule/finding.txt` | `285e2f5c25145ea3bcce023db54acb4ad76eec971dcaba35ea798689bcfa4884` |
| `repair/finding.txt` | `0b09bab99dfad02ba212ccf7cb67db13109336d074e27cccae14ed5509cbb69c` |
| `replayleaf/kernel.json` | `a1a6cabc80924c55c1b9e7462c4369be3d9b60f8138ca612971a841c9511fcd9` |
| `replayleaf/original.lean` | `bd15ac0bd048ec246c779904dbcf6758e422b4bebac079fc201a5deb86f09223` |
| `replayleaf/removed.lean` | `fedb8b941c6f1846e33a3f6602fd44aaebf0679d6f028331c6af7379beda9ebd` |
| `replayleaf/replacement.lean` | `1463683a28f0dbe41d163dff5b07d7736f04fcb57dda06b824998c19e5f8ceb4` |
| `replayleaf/replay.json` | `941552e05fc3dec5c8af826785c0df491dab30aac436624c6aa23a3be05ff36c` |
| `roughsurvey/survey.json` | `da141c04c660640ce80f1b71962bdcd9f7d356e2d9f6b62eab6af57d44b9166e` |
| `squareedge/finding.txt` | `8f0800c6398d147d2a167a40a9aaeed8624dcba63ace3bd94b5f3caca03026e9` |
| `strictwindow/statement.lean` | `f92ac8d43affacf7cae6b1888925c8bb69a9767032089b552c8bcef70e4cbcd2` |

</details>

### 30 分钟研究时段

UTC 15:48:59.897 启动枚举，16:18:59.925 完成，A 实际研究 1,800,023 ms。枚举在 lite 范围内按输入顺序推进，按时结束当前偶数后提交。每一行都是从 10 到该上限的累计无序对数，较小加数至少为 5。

| 累计秒数 | 偶数上限 | 筛后候选对 | 实为素数对 |
|---|---|---|---|
| `300` | `202224` | `1135925912` | `90466706` |
| `600` | `275498` | `2108256098` | `158576739` |
| `900` | `342932` | `3266665447` | `236160996` |
| `1200` | `392572` | `4280823184` | `302131823` |
| `1500` | `436730` | `5298056550` | `366935270` |
| `1800` | `479304` | `6381373572` | `434821762` |

丢弃响应后，重启 A 以同键 `submit-roughsurvey` 取回交付 `b6c49d24-644e-49ad-87c7-6f6687f06874`，正文 SHA-256 为 `79b6deda65ca98d11b05ebf5299fc8f288512bd01d76074cf1b338be52a64cd4`。B 通过 PM 取回数据并独立复算。该轮全程 1,816,134 ms，包含 9 张工单、10 份交付、11 条来源、18 个工件及最后的资源回收。

## 实测暴露的问题与回归

| 现象 | 最小修复与验证 |
|---|---|
| `formal_certificate` 提交到真实 Lean 台返回 409 `unsupported_delivery_kind`，原 1227 又拒绝 `leaf_proof` | `handoff.py` 允许 `leaf_proof`，要求非空顶层 `proof_body`，默认进 `lemmas`。冻结命题与允许的导入仍来自工单。真实 L1 路径同时验证线上正文格式 |
| 跨秒重试隐式生成新的 `created_at`，同一输入在本地触发 `request_id_conflict` | MCP 和 CLI 共用提交准备逻辑。仅在时间未提供时从原 outbox 读取，仍严格比对全部字段。真实丢响应后重放，另测显式改时间与改正文 |
| 复核正确的交付却填错 `entry_id`，旧版能把另一份 pending 草稿晋级并同步 | 复核前 GET 真实交付，核对正文、SHA-256、作者、编号、版本和回执。晋级时复查快照及 Host 复核回执。错配、改文和复核中途更换均被拒绝 |
| 仅发送 `STATEMENT_FALSE:` 前缀时，Host 列表已标证伪，本地仍为 draft | MCP 识别 Host 的大小写敏感前缀和单独的 `STATEMENT_FALSE`。重测得到 `refuted` 和对应知识条目。正文中间提及该词不会触发 |
| Python 3.14 在真实 403、404、409 后报告未关闭的 HTTPError | 桥在读取有界错误体后关闭响应。在线负测同时检查状态、错误码和响应已关闭 |

自动化入口见 [runner](../scripts/run_real_host_relay_e2e.py) 和 [unittest](../tests/test_real_host_relay_e2e.py)。测试同时覆盖异常退出清理。另对研究阶段的独立运行发送 SIGTERM，确认该轮 PG16 容器、队列、Host、MCP 和临时目录均已退出或移除。根 `bench.json` 的 SHA-256 保持 `83a88e4efb9beff87cf95e81f02116edd6c0e79c30c6b7c9b9293247d71c3a05`，`examples/request.json` 与 Rust 固定夹具未改动。


## 本地检查

| 检查 | 实测 |
|---|---|
| `tests/test_real_host_relay_e2e.py` | 7/7，含 5 项离线检查、完整实测和中断清理，零跳过 |
| `tests/test_bench_1227_v3.py` 与 `tests/test_v3_base_hygiene.py` | 12/12，零跳过 |
| 全仓 Python 发现 | 39/39，零跳过 |
| 缺少 Host 或 PG16 的两次独立检查 | 5 项离线检查均运行，在线测试类明确跳过 |
| CLI 与 MCP 共用 outbox | 另用 CLI → MCP → CLI 跨秒重放同一请求，只有一份交付，正文及整份回执一致 |
| 并发重试 | 独立丢响应探针中，8 个 MCP 进程并发重试，8/8 回执一致，1 个提交事件，1 份草稿 |
| Rust 核心 | `cargo fmt`、`clippy -D warnings`、`pm-atlas` 与 `pm-barrier-ledger` 共 66 项测试通过 |
| 只读 KB | `validate_kb.py --git-base origin/dev`、严格审计与 Lean kit 静态检查通过。V3 已移除 `contracts/runner-v1`，基座卫生测试继续检查该目录不存在 |

## Audit Remediation (Round 1)

上文为 `a9f78d5` 的历史实测。以下记录针对该版审计指出的 8 项问题。验证使用相同的 PG16、Host、Atlas、Lean 4.36.0 与受信 L1 服务，自动接力使用 `--study-seconds 0`。30 分钟枚举保留原始记录。

### 核验边界

`pm1227_pm_review` 兼容旧请求中的 `lean_receipt`，忽略调用方提供的核验结论。晋级路径首先核对 Host 原文的 SHA-256、交付回执和本地草稿。只有已获 Host L1 验证的 `lean4-proof/leaf_proof` 才尝试本地重编，工单必须仍指向同一版本、交付、租约和清单。使用工单冻结的命题与导入、交付正文的证明体，并检查编译退出码和传递公理。保存的内核回执绑定交付 ID、版本、正文哈希与源码哈希。

当前本地重建支持无附加前导代码和辅助声明的具名根定理。无法确定源码、缺少 Lean、核验失败、非标准公理及仅离线复核的交付最多为 `reviewed`。原模拟测试中用自报 JSON 晋级的断言已改为检查普通检索和无条件检索之间的隔离。

| 2026-12-27 UTC | 输入和观察结果 |
|---|---|
| 16:54:10 | 负例 `theorem harmless : True := by exact False.elim`。交付 `b4feab27-b8b3-4c83-8610-c6b41d2f9c68`，实际组装源码 SHA-256 为 `747068f5355b0860717172072ee503e7e7d954a761db4a61517e4dbc6de9562a`。L1 返回 `failed / proof_rejected / unverified`，本地 Lean 也拒绝 |
| 同轮负例 | C 携带 `{"status":"kernel_checked","axioms":[]}` 接受失败记录。本地、知识正文与元数据、Atlas 都只得到 `reviewed`，无条件检索零命中 |
| 16:54:18、16:54:24 | 正例 `leaf`、`replayleaf` 均为 `passed / verified`，晋级时独立重编得到的源码哈希与两次 L1 回执相同。快速接力 21,659 ms，10 份交付、11 条来源、18 个工件核对通过 |

### 恢复和隔离

| 审计项 | 回归检查 |
|---|---|
| P1-1 旧稿 | 旧版无标记的研究草稿仅允许有效的本地分类与种类配对、相对原文晚 1 秒的 UTC 时间，或两者同时存在。核对原始字节与回执后按 Host 正文重建。新稿带本地格式标记，对这些差异同样拒绝 |
| P1-2 并发首发 | 每个请求键从选取时间戳到比较、写入都持锁。测试覆盖 POSIX 文件锁、排他创建回退、相邻秒时钟和两个实际 MCP 进程同时首发后丢失一次响应，只有一份交付 |
| P1-3 同 ID | 提交、保存和晋级共用条目锁。其他交付争用同一 ID 时在提交前拒绝。删除草稿前再次核对快照。重放已接受交付不会重新创建草稿 |
| P1-4 知识同步 | 复核前校验即将发布的知识请求。129 字节标签保持 pending。正式文档原子保存交付与复核回执，作为恢复记录。分别在知识请求送达前、成功响应返回前断开连接。用相同的交付 ID、版本、复核者、决定和说明重试，Host 重新认证并幂等返回。只产生一次接受事件和一条知识 |
| P1-5 中断 | 在线夹具暂时接管 SIGTERM 和 SIGINT，退出恢复原处理器。监督进程实发 SIGTERM，检查 Host、Verifier、MCP、Atlas 的 PID、PG16 容器与临时目录均已清理 |
| P2-1 标志 | 字符串 `"false"`、数字和 null 被拒绝，未发送复核 POST |
| P2-2 预览 | CLI `--dry-run` 和 MCP `PM_DRY_RUN=1` 不读取或写入真实 outbox，也不创建或覆盖草稿 |
