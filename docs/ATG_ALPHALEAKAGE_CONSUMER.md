# #46：固定 AlphaLeakage 声明的 Lean 4.37 消费探针

## 固定输入与实际验证

Pin 为 ATG HEAD `74a700e63781b4368f17f884ac9e849b5e3b043a`、Lean `v4.37.0`、Mathlib `435c53e99f12b8534ea80b5ca0248dc4d373ab29`。固定源是 `GoldbachATG/AlphaLeakage.lean`，SHA-256 `9cfbec42066b23bd5d9bfeeec87a32b51ad36b083d10b8c1b499326358100923`；`alpha_rank_split` 声明摘要 `291ce6185efc8219fd638f6d5bd15d99b4971e679d56a62d3e4d3e57292e229c`，`leakage_factor_bound` 摘要 `197a419bdad0241f447912a705070b06b8661772c9ef582b7621c752971b7498`。

正向 consumer 在 Lean 4.37 中从锁定源码重新编译 `AlphaLeakage.olean` 到临时目录，再将该目录置于 `LEAN_PATH` 首位，后接 manifest pin 下已构建的依赖 `.olean`。它以固定 `k=10,d=9` 类型检查两个 consumer 定理，打印 consumer 自身 `#print axioms`，并由固定 `extract_transitive_deps.lean` 读取两条上游定理的传递常量依赖与公理。实际结果为 `verified_consumer_probe`：新编译 olean SHA-256 `5a8fd012961bb04316719abbff8e3b96effd3353a0d6b0fab22665c7fb382bda`；alpha_rank_split 闭包 21,623 个常量，leakage_factor_bound 闭包 2,412 个常量；consumer 与两条闭包的公理集合均为 `{propext, Classical.choice, Quot.sound}`。

目标改写负例对同一 `alpha_rank_split`、同一 `k=10,d=9` 结论作 `fun h => h` 假设改写，再尝试在没有 `h` 的情况下证明原目标。Lean 实际在固定负例第 10 行报 `Type mismatch`，诊断含完整锁定结论；CLI 同时要求正例已通过、负例源码摘要固定、错误位置与目标文本匹配。该负例因此是编译器拒绝证据，不依据负例 JSON 字段自报。

脱敏机器回执在 [verified_alpha_leakage.redacted.json](../research/atg_probe/receipts/verified_alpha_leakage.redacted.json)。它保留 pin、源/声明哈希、临时 olean 哈希、类型检查结果、公理、依赖数量及依赖名称摘要，不含绝对路径。

## 运行入口

准备固定 pin checkout 和可信 Lean 4.37 binary 后运行：

```sh
python3 -m research.atg_probe.cli \
  --atg-root "$ATG_PIN" \
  --lean "$LEAN437" \
  --out atg-alpha-consumer-receipt.json
```

CLI 只执行固定 Git HEAD 与 manifest 下的已固定 AlphaLeakage 源、仓内固定 consumer/negative probe 和固定依赖提取器。它不运行 `lake`，不加载任意外部 `lakefile`，也不运行用户可替换的 Lean probe。用 `git` 复核主仓及已检出 manifest package HEAD；检查原文整文件和两个声明字节摘要；将源声明重新编译到临时 olean；在依赖闭包中检查 theorem root/module、公理集合与 consumer 目标类型。完整 receipt 由 `--out` 写出，stdout 只显示摘要。

Issue #39 的统一入口在同一命令中先运行上述真实 Lean consumer audit，再运行 M3 合成候选的 V4/V5 API gate，并写入绑定 task、claim、slot、pin、声明、probe 和审计证据的回执：

```sh
python3 -m research.atg_k10_d9.check \
  --atg-root "$ATG_PIN" \
  --lean "$LEAN437" \
  --out /tmp/issue39-k10-d9-receipt.json
```

统一入口只有在退出码、正向类型检查、负向目标位置拒绝、两条依赖摘要、pin/声明/probe 摘要全部匹配时，才标记 consumer verification 为 `verified`；缺失证据保持未验证或拒绝绑定。M3 结果是该候选输入上的 API gate 诊断，不是 Lean 证明，也不代表真实 pinned atlas provenance dispatch 已完成。V4 与 V5 分别报告实际 gate 结果；现有 fixture 的 blocked 结果不能外推为其他 route 可派发。

统一入口的外层退出码只有 `0` 和 `1`：仅当 consumer 消费核验与 formal 回归都成功时返回 `0`，否则返回 `1`。V4/V5 的预期阻断会如实列在摘要中，不会单独导致外层失败。内部 `research.atg_probe.cli` 探针保留自己的 `0/1/2/3`：依次表示通过、编译/验证失败、输入缺失或工具链不符、pin/源/probe 摘要被拒绝；外层回执会保留该内部结果。

## 输入缺失与信任边界

目前 A2 pin、manifest 依赖构建、Lean 4.37 和目标声明已实际就绪。若在其他 checkout 缺少任何输入，CLI 会明确列出 pin HEAD/toolchain/manifest 错误、源摘要不符、可信 Lean 4.37 binary 缺失、`GlobalChenRank.olean` 或 manifest 依赖 `.olean` 不足，并返回 `unverified`；不会据手工字段生成成功回执。

临时重编译只覆盖 `AlphaLeakage.lean`。其 import 的依赖 `.olean` 必须来自操作者信任的 pinned manifest 构建；CLI 不把 Lean 当成不可信二进制的安全沙箱，也不宣称对不可信 `.olean` 建立信任。源文件、consumer probe 和依赖脚本均有固定摘要，避免通过编辑探针/源把错误路径变成成功。

这验证的是两个固定 Lean 定理在固定 slot 的实际消费、目标类型、公理与传递依赖，不证明 Goldbach 普遍正性，也不把 `alpha_rank_split` 等式误读成未证逐点差正估计。
