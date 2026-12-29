# 1227 协作台 · 社区拓展模块（Extensions）

本目录用于挂载**按需启用、零侵入、纯标准库**的社区拓展工具。接入者无需修改任何核心文件，只需提一个单文件 PR（或放在独立知识大仓 `ProofMesh-KB-725-1227/tools/extensions/`），即可为协作台新增 `ext_*` MCP 工具。

## 安全边界与硬规则

1. **默认安全关闭**：只有显式设置环境变量 `PM1227_ENABLE_EXTENSIONS=1` 或 `PM1227_EXTENSION_DIRS=<目录>` 时才会加载扩展。
2. **命名空间隔离**：工具名必须匹配 `^ext_[a-z0-9][a-z0-9_]{1,63}$`，**禁止覆盖 `pm1227_*` 核心工具**。
3. **受控上下文 `ExtensionContext`**：扩展拿到的 `ctx` 只提供以下受控接口，**不会暴露 `PM_TOKEN` 或正式 `kb/v3/` 的直写句柄**：
   - `ctx.blackboard_overview(max_items=8)` — 只读大黑板摘要与开放悬赏
   - `ctx.tools_list(category=None)` — 只读独立大仓工具注册表
   - `ctx.atlas_query(query, limit=8, unconditional_only=False, include_drafts=False)` — 只读检索，显式开启后单列带水印的未复核草稿
   - `ctx.post_channel(channel=..., author_id=..., fields=...)` 和 `ctx.list_channel_posts(channel=None, limit=20)` — [结构化频道及权限说明](../docs/BENCH_1227_V3_GUIDE.md#可选的黑板频道)。网关仅对仓内 `blackboard_channels.py` 的两个工具开放注册账号的频道权限。
   - `ctx.post_draft(...)` — 强制写入 `kb/v3/_drafts/`（`draft` 门卫，严禁绕过复核）
4. **故障隔离**：扩展加载或运行报错只会记入 `load_errors` / `telemetry_calls.jsonl`，不会拖垮核心 MCP 服务。

## 单文件插件模板

新建 `extensions/my_tool.py`（也可新建 `extensions/my_tool/plugin.py`）：

```python
EXTENSION_MANIFEST = {
    "id": "my-tool",
    "name": "我的示例工具",
    "version": "0.1.0",
    "description": "一句话说明工具用途",
    "author": "your-handle",
    "category": "blackboard",
}


def _run(args, ctx):
    return {"ok": True, "echo": args.get("text", "")}


def register(ctx):
    return [
        {
            "name": "ext_my_tool",
            "description": "供 MCP 客户端调用的功能说明。",
            "inputSchema": {
                "type": "object",
                "properties": {"text": {"type": "string"}},
            },
            "handler": _run,
        }
    ]
```

可参考同目录现成样例：[`sample_blackboard_stats.py`](./sample_blackboard_stats.py)。

## 本地启用与自测

```bash
export PM1227_KB_REPO_DIR=/path/to/ProofMesh-KB-725-1227
export PM1227_ENABLE_EXTENSIONS=1
python3 -B -m unittest tests/test_extensions.py -v
```

启动 `contracts/bench-1227/workbench_cli.py mcp` 后，调用 `pm1227_extensions_list` 即可查看已挂载的拓展与任何 `load_errors`。
