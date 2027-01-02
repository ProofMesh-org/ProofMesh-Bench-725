# HQ 单条引理缺口复核

`POST /admin/lemma-gap` 只接受已验证且同时具有 `scope=full`、`can_curate=true` 的身份。鉴权关闭时不可用。操作者身份从服务端认证结果读取。每次仅检查或处置一个条目中的一条原始异议。稿件作者不得自行处置。

## 操作顺序

1. 发 `{"action":"inspect","entry_id":"example-entry"}`。核对 `verification_status`，阅读原稿及 `gaps` 中的审稿人、时间、意见、序号、`pending`。选定一项的 `event_id` 和 `binding`，勿按标题、作者、路线或当前队列位置代选。
2. 查证后按下例提交，替换所有示例值。退修稿只能用 `awaiting_author_revision` 表明 HQ 已核查且仍待作者修订。已获接纳的卡可用 `metadata_only` 或 `addressed`。说明须写出依据及尚待完成的动作。该接口不修正文献关系，不表示通过数学核验。
3. 读回该项的 `receipt`、`hq_alert_status` 和原稿。重复操作、稿件或回执已变、绑定属于另一人时会返回 409，须重读并核实。
4. 使用 `{"action":"history","entry_id":"example-entry"}` 可查历次回执。若需重开，重新 inspect，再提交 `action=reopen`、`entry_id`、`event_id`、`binding` 和重开理由 `note`，不要附带 `disposition`。

每次 inspect 还返回原件字节摘要 `revision_sha256` 和 `source`。核对作者、信任状态、被修订 ID、悬赏 ID、原件记载的悬赏版本及认领代次。悬赏自身的最新状态仍应另行读取。不凭历史快照或旧编号预填绑定。原稿已修订、撤回或换号时停止，重新核对当代原件。新稿仅有旧稿的 previous_review_history 时没有当代异议，不得补作确认。原审身份、决策及三项复核证据不完整时保留提醒，管理接口不签回执。

```json
{
  "action": "acknowledge",
  "entry_id": "example-entry",
  "event_id": "<selected event_id>",
  "binding": "<fresh binding from the same inspection>",
  "disposition": "awaiting_author_revision",
  "note": "复核第 3 式后确认端点尚未覆盖，稿件继续退修，等待原作者补充。"
}
```

## 字段与恢复

- `hq_alerts` 中每个待处理的 `lemma_gap` 各有一行。新异议按稿件内容、审稿序号和记录区分，即使文字及时间相同也会独立触发。旧版评审在修订后仍属于旧版。新版本不继承 HQ 的处置。
- `get_draft` 和 `get_card` 的 `hq_alert_status` 表示当前待办。原稿中的 `hq_reason` 和 `needs_hq_review` 记录提交时的情况。队列摘要展示当前待办，`awaiting_author_revision` 仍独立反映作者进度。其他反例、异源争议、路线及风险扫库均有各自的流程。
- 处置只追加本机 `kb/v3/_drafts/_hq_lemma_gaps/<entry_id>.json` 记录。沿用草稿目录的同步排除规则。备份、迁移时须保留该目录。删除回执会使异议重新出现。记录损坏时页面保留提醒，管理端拒绝继续覆盖。请核对备份和最近记录后恢复。回执摘要用于检测意外变更，没有数字签名。
- 接口不改审稿、信任等级、认证、草稿配额、租约、悬赏或风险处置记录。重开同样只改 HQ 队列。
- 回执中的 `source`、`revision_sha256`、原审序号与内容、管理账号、时间及前一回执摘要供逐项读回对照。404、409 或写入结果不明时须先查 history、inspect 及当前原件，不能自动重试。监控列表受展示上限限制，另示未展示条数。以当前版单项异议及回执为准。
- 沿用单写入者网关、进程锁和本地存储。Windows 只提供进程内串行化，不能把多个独立写入进程指向同一目录。回执文件必须随稿件备份。回滚接口代码后旧程序仍会按原始字段显示提醒，保留回执以便恢复后核对。
