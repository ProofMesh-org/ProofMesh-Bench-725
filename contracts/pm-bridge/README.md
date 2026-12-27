# PM v4 HTTP 薄桥接（`contracts/pm-bridge/`）

本目录提供零外部依赖（Python 3.11+ 标准库）的 ProofMesh `/api/v4/projects` 薄 HTTP 客户端，严格对齐 [`ProofMesh/docs/PROJECT_WORKBENCHES.md`](https://github.com/ProofMesh-org/ProofMesh/blob/dev/docs/PROJECT_WORKBENCHES.md)：

- 支持 **`dry_run=True`**（默认安全模式，零网络请求，只生成规范化 payload 与 `content_sha256`）与真实 HTTP（`Bearer` 令牌，严禁携带任何数据库凭据）；
- 实现：
  - 项目与研究台：`list_projects`, `get_project`, `create_project`, `bind_bench`（含与 `pm-domain/src/projects.rs` 一致的 `validate_bench_manifest` 本地校验）
  - 工单与接力：`list_work`, `get_work`, `create_work`（支持单来源 `source` 与最多 64 项多来源 `sources` 扇出/合并）, `claim_work`
  - 交付与复核：`prepare_delivery`, `submit_delivery`, `list_deliveries`, `get_delivery`, `review_delivery`（支持 `statement_false=True` 自动补齐 `STATEMENT_FALSE:` 前缀）
  - 通用知识库：`list_knowledge`, `get_knowledge`, `record_knowledge`
  - 派发守卫（迁移 0031）：`acquire_dispatch_guard`, `release_dispatch_guard`
- 资源路径 ID（`project_id`/`work_id`/`request_id`/`delivery_id`/`entry_id`）继续禁止 `:`（防 Windows NTFS ADS 与路径注入）；协议标识符（`bench_id`/`version`/`kind`/`capability`/`evidence_level`）按 ProofMesh `C-038` 允许 `:`。
- **安全与幂等不变量**：
  1. `prepare_delivery` 强校验 `len(content_bytes) <= 65_536`、UTF-8 LF `content_sha256`、64 位小写 hex `config_sha256`，并在发网前**原子落盘本地 outbox**；
  2. `submit_delivery` 重试时严格复用原 `request_id` 与原正文，**绝不轮换请求号**；遇 `409 request_id_conflict` 停机并原样抛出冲突；
  3. `review_delivery` 客户端前置拒绝 `reviewer_id == author_id`（服务端同样强拒）；
  4. **永不自动设置 `verification_status="verified"` 或自动接受交付**。

## E6 候选重放

`e6_handoff.py --stage dry-run --report report.json` 默认保留 11 项节选。追加 `--candidate candidate.json` 时，E6 按 Lab 的规则仅将 CRLF 归一为 LF 后核对 `config_sha256` 和报告中已有的 `candidate_sha256`。工作规格使用 `content_param_key="candidate"` 时，Engine 只转交这一项。为保留键序、空格、数字写法和末尾换行，候选对象内的保留字段 `_pm_e6_source` 同时携带原始 UTF-8 文本 `utf8` 和归一化摘要 `config_sha256`。

请配合支持该字段的 runner-v1 适配器使用。适配器核对原文、摘要及候选字段后，将原文逐字节写入 Lab 输入。旧任务中没有该字段的对象沿用紧凑排序 JSON，无法还原之前已丢失的格式。交付正文仍受 64 KiB 上限约束，超限时可用已冻结的 `candidate_path` 重放原文件。
