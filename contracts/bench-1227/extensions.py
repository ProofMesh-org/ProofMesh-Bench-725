#!/usr/bin/env python3
"""1227 研究台极简拓展模块接口（纯标准库，零第三方依赖，默认安全关闭）。

设计原则：
- 外部贡献者只需在 `extensions/`（或独立知识大仓 `tools/extensions/`）提交单文件 PR，
  无需改动任何核心文件即可挂载新的 `ext_*` MCP 工具；
- 强制命名空间隔离：扩展工具必须以 `ext_` 开头，禁止覆盖 `pm1227_*` 核心工具；
- 受控上下文 `ExtensionContext`：不暴露 `PM_TOKEN` 或直接写正式 `kb/v3/` 的句柄，
  写入成果一律经 `BlackboardStore.post_card` 强制落入 `kb/v3/_drafts/`（`draft` 门卫）；
- 默认关闭：仅当显式设置 `PM1227_ENABLE_EXTENSIONS=1` 或 `PM1227_EXTENSION_DIRS` 时加载；
- 故障隔离：任一扩展语法错误、导入失败或注册异常只写入 `load_errors`，绝不拖垮主服务。
"""

from __future__ import annotations

import importlib.util
import os
import re
from pathlib import Path
from typing import Any, Callable

from atlas_client import query_atlas
from _public_errors import display_path, redact_paths

EXT_TOOL_PREFIX = "ext_"
# Only the bundled implementations have gateway permissions for registered agents.
CHANNEL_POST = "ext_blackboard_post_channel"
CHANNEL_LIST = "ext_blackboard_list_channel_posts"
CHANNEL_RETRACT = "ext_blackboard_retract_channel_post"
_CHANNEL_PLUGIN = Path(__file__).resolve().parents[2] / "extensions" / "blackboard_channels.py"
_EXT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,63}$")
_EXT_TOOL_RE = re.compile(r"^ext_[a-z0-9][a-z0-9_]{1,63}$")
_REQUIRED_MANIFEST_KEYS = ("id", "name", "version", "description")
_OPTIONAL_MANIFEST_KEYS = ("author", "category", "homepage")


def validate_manifest(manifest: Any) -> dict[str, Any]:
    """校验拓展模块声明（`EXTENSION_MANIFEST`）。"""
    if not isinstance(manifest, dict):
        raise ValueError("EXTENSION_MANIFEST 必须是字典")
    normalized: dict[str, Any] = {}
    for key in _REQUIRED_MANIFEST_KEYS:
        val = manifest.get(key)
        if not isinstance(val, str) or not val.strip():
            raise ValueError(f"EXTENSION_MANIFEST 缺少非空字符串字段：{key}")
        normalized[key] = val.strip()
    if not _EXT_ID_RE.fullmatch(normalized["id"]):
        raise ValueError(
            f"非法扩展 id：{normalized['id']!r}（仅允许小写字母、数字、下划线与连字符，长度 2–64）"
        )
    for key in _OPTIONAL_MANIFEST_KEYS:
        val = manifest.get(key)
        if val is not None:
            if not isinstance(val, str):
                raise ValueError(f"EXTENSION_MANIFEST 可选字段 {key} 必须是字符串")
            normalized[key] = val.strip()
    return normalized


class ExtensionContext:
    """暴露给拓展模块的受控只读 + 草稿门卫上下文（不暴露凭据与正式库写句柄）。"""

    def __init__(
        self,
        *,
        repo_root: Path,
        kb_v3_root: Path,
        blackboard: Any = None,
        atlas_client: Any = None,
    ) -> None:
        self.repo_root = Path(repo_root)
        self.kb_v3_root = Path(kb_v3_root)
        self._blackboard = blackboard
        self._atlas_client = atlas_client

    def blackboard_overview(self, max_items: int = 8) -> dict[str, Any]:
        """只读获取大黑板置顶摘要与悬赏概览。"""
        if self._blackboard is None:
            return {"ok": False, "error": "blackboard_not_configured"}
        return dict(self._blackboard.overview(max_items=max_items))

    def tools_list(self, category: str | None = None) -> dict[str, Any]:
        """只读获取独立知识大仓工具注册表。"""
        if self._blackboard is None:
            return {"ok": False, "error": "blackboard_not_configured"}
        return dict(self._blackboard.list_tools(category=category))

    def atlas_query(
        self,
        query: str,
        *,
        limit: int = 8,
        unconditional_only: bool = False,
        include_drafts: bool = False,
    ) -> dict[str, Any]:
        """只读调用常驻 `pm-atlas` 检索（若已配置）。"""
        if self._atlas_client is None:
            return {"ok": False, "error": "atlas_not_configured"}
        return query_atlas(
            self._atlas_client, self.kb_v3_root, str(query),
            unconditional_only=bool(unconditional_only), include_drafts=include_drafts,
            limit=max(1, min(int(limit), 30)),
        )

    def post_channel(self, *, channel: str, author_id: str, fields: dict[str, str]) -> dict[str, Any]:
        if self._blackboard is None:
            return {"ok": False, "error": "blackboard_not_configured"}
        return self._blackboard.post_channel(channel=channel, author_id=author_id, fields=fields)

    def list_channel_posts(
        self,
        *,
        channel: str | None = None,
        limit: int = 20,
        query: str | None = None,
        author_id: str | None = None,
        include_retracted: bool = False,
    ) -> dict[str, Any]:
        if self._blackboard is None:
            return {"ok": False, "error": "blackboard_not_configured"}
        return self._blackboard.list_channel_posts(
            channel=channel, limit=limit, query=query, author_id=author_id,
            include_retracted=include_retracted,
        )

    def retract_channel_post(
        self,
        *,
        post_id: str,
        author_id: str,
        reason: str = "",
        can_curate: bool = False,
    ) -> dict[str, Any]:
        if self._blackboard is None:
            return {"ok": False, "error": "blackboard_not_configured"}
        return self._blackboard.retract_channel_post(
            post_id=post_id, author_id=author_id, reason=reason, can_curate=can_curate
        )

    def post_draft(
        self,
        *,
        entry_id: str,
        category: str,
        author_id: str,
        goal: str,
        findings: str,
        barriers: str,
        assumptions: list[str] | None = None,
        evidence: list[str] | None = None,
        next_steps: list[str] | None = None,
        title: str | None = None,
        bounty_id: str | None = None,
    ) -> dict[str, Any]:
        """强制经草稿门卫向 `kb/v3/_drafts/` 投递 `draft` 卡片。"""
        if self._blackboard is None:
            return {"ok": False, "error": "blackboard_not_configured"}
        return dict(
            self._blackboard.post_card(
                entry_id=entry_id,
                category=category,
                author_id=author_id,
                goal=goal,
                findings=findings,
                barriers=barriers,
                assumptions=assumptions,
                evidence=evidence,
                next_steps=next_steps,
                title=title,
                bounty_id=bounty_id,
            )
        )


def _validate_tool_entry(entry: Any) -> tuple[dict[str, Any], Callable[..., Any]]:
    if not isinstance(entry, dict):
        raise ValueError("扩展工具定义必须是字典")
    name = entry.get("name")
    if not isinstance(name, str) or not _EXT_TOOL_RE.fullmatch(name):
        raise ValueError(
            f"扩展工具名必须匹配 ^ext_[a-z0-9][a-z0-9_]{{1,63}}$（禁止覆盖核心 pm1227_* 工具），收到：{name!r}"
        )
    description = entry.get("description")
    if not isinstance(description, str) or not description.strip():
        raise ValueError(f"扩展工具 {name} 缺少非空 description")
    input_schema = entry.get("inputSchema")
    if not isinstance(input_schema, dict):
        raise ValueError(f"扩展工具 {name} 缺少 dict 类型 inputSchema")
    handler = entry.get("handler")
    if not callable(handler):
        raise ValueError(f"扩展工具 {name} 的 handler 必须是可调用对象")
    spec = {
        "name": name,
        "description": description.strip(),
        "inputSchema": input_schema,
    }
    return spec, handler


class ExtensionRegistry:
    """拓展模块注册表（支持动态发现、冲突拒绝与故障隔离）。"""

    def __init__(self, *, enabled: bool = False) -> None:
        self.enabled = bool(enabled)
        self.extensions: dict[str, dict[str, Any]] = {}
        self.tools: dict[str, dict[str, Any]] = {}
        self.load_errors: list[dict[str, str]] = []
        self.loaded_dirs: list[str] = []

    def _record_error(self, source: str, error: str) -> None:
        # Raw text is kept (bounded) for operators; describe() redacts before truncating.
        self.load_errors.append({"source": source, "error": str(error)[:2000]})

    def load_file(self, path: Path, ctx: ExtensionContext) -> bool:
        """加载单个扩展 Python 文件，失败仅记录 `load_errors` 不抛异常。"""
        fpath = Path(path).resolve()
        source = str(fpath)
        try:
            module_name = f"pm1227_ext_{fpath.stem}_{abs(hash(source))}"
            spec = importlib.util.spec_from_file_location(module_name, fpath)
            if spec is None or spec.loader is None:
                raise ImportError(f"无法为扩展创建加载器：{fpath}")
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)

            manifest = validate_manifest(getattr(module, "EXTENSION_MANIFEST", None))
            ext_id = manifest["id"]
            if ext_id in self.extensions:
                raise ValueError(f"重复的扩展 id：{ext_id}")

            register_fn = getattr(module, "register", None)
            if callable(register_fn):
                raw_tools = register_fn(ctx)
            elif hasattr(module, "TOOLS"):
                raw_tools = getattr(module, "TOOLS")
            else:
                raise ValueError("扩展必须导出 register(ctx) 函数或 TOOLS 列表")

            if not isinstance(raw_tools, (list, tuple)):
                raise ValueError("register(ctx) / TOOLS 必须返回 list 或 tuple")

            validated: list[tuple[dict[str, Any], Callable[..., Any]]] = []
            seen_local: set[str] = set()
            for item in raw_tools:
                tool_spec, handler = _validate_tool_entry(item)
                tname = tool_spec["name"]
                if tname in (CHANNEL_POST, CHANNEL_LIST, CHANNEL_RETRACT) and fpath != _CHANNEL_PLUGIN:
                    raise ValueError(f"仅内置频道插件可以注册 {tname}")
                if tname in self.tools or tname in seen_local:
                    raise ValueError(f"重复的扩展工具名：{tname}")
                seen_local.add(tname)
                validated.append((tool_spec, handler))

            # 整包通过校验后一次性提交注册，避免半注册污染。
            tool_names: list[str] = []
            for tool_spec, handler in validated:
                tname = tool_spec["name"]
                self.tools[tname] = {
                    "spec": tool_spec,
                    "handler": handler,
                    "extension_id": ext_id,
                }
                tool_names.append(tname)

            self.extensions[ext_id] = {
                **manifest,
                "source": source,
                "tools": tool_names,
            }
            self.enabled = True
            return True
        except Exception as exc:
            self._record_error(source, f"{type(exc).__name__}: {exc}")
            return False

    def load_dir(self, directory: Path, ctx: ExtensionContext) -> int:
        """按排序扫描 `*.py` 与一层子目录 `*/plugin.py`（跳过 `_` 开头项）。"""
        dpath = Path(directory)
        if not dpath.is_dir():
            return 0
        resolved = str(dpath.resolve())
        if resolved not in self.loaded_dirs:
            self.loaded_dirs.append(resolved)
        self.enabled = True

        candidates: list[Path] = []
        for entry in sorted(dpath.iterdir(), key=lambda p: p.name):
            if entry.name.startswith("_"):
                continue
            if entry.is_file() and entry.suffix == ".py":
                candidates.append(entry)
            elif entry.is_dir():
                plugin_py = entry / "plugin.py"
                if plugin_py.is_file():
                    candidates.append(plugin_py)

        loaded = 0
        for cand in candidates:
            if self.load_file(cand, ctx):
                loaded += 1
        return loaded

    def tool_specs(self) -> list[dict[str, Any]]:
        """返回所有已注册扩展工具的 MCP 工具描述列表。"""
        return [self.tools[k]["spec"] for k in sorted(self.tools.keys())]

    def has_tool(self, name: str) -> bool:
        return name in self.tools

    def call(self, name: str, args: dict[str, Any], ctx: ExtensionContext) -> dict[str, Any]:
        """执行指定扩展工具，非 dict 返回值自动包装。"""
        entry = self.tools.get(name)
        if entry is None:
            raise KeyError(f"未注册的扩展工具：{name}")
        result = entry["handler"](dict(args or {}), ctx)
        if isinstance(result, dict):
            return result
        return {"ok": True, "result": result}

    def describe(self) -> dict[str, Any]:
        """返回扩展系统状态摘要（供 `pm1227_extensions_list` 输出）。"""
        # Absolute paths stay internal (dedupe, conflict checks). Clients see repo-relative
        # paths, or "<ext-dir-N>/..." for extension directories outside the repository.
        labels = {d: f"<ext-dir-{i}>" for i, d in enumerate(self.loaded_dirs)}
        return {
            "ok": True,
            "enabled": self.enabled,
            "loaded_dirs": [display_path(d, labels) for d in self.loaded_dirs],
            "extension_count": len(self.extensions),
            "tool_count": len(self.tools),
            "extensions": [
                {**self.extensions[k], "source": display_path(self.extensions[k]["source"], labels)}
                for k in sorted(self.extensions.keys())
            ],
            "load_errors": [
                {"source": display_path(e["source"], labels), "error": redact_paths(e["error"])[:500]}
                for e in self.load_errors
            ],
            "enable_hint": "设置 PM1227_ENABLE_EXTENSIONS=1 或 PM1227_EXTENSION_DIRS=<目录> 启用拓展模块（工具名须以 ext_ 开头）。",
        }


def resolve_extension_dirs(repo_root: Path, kb_repo_dir: Path | None = None) -> list[Path]:
    """解析待加载的拓展目录；默认不启用任何扩展，保证安全基线。"""
    dirs: list[Path] = []
    seen: set[str] = set()

    def _add(path: Path) -> None:
        key = str(path.resolve()) if path.exists() else str(path)
        if key not in seen:
            seen.add(key)
            dirs.append(path)

    raw_dirs = os.environ.get("PM1227_EXTENSION_DIRS", "").strip()
    if raw_dirs:
        normalized = raw_dirs.replace(";", os.pathsep)
        for item in normalized.split(os.pathsep):
            text = item.strip()
            if text:
                _add(Path(text))

    if os.environ.get("PM1227_ENABLE_EXTENSIONS", "0").strip() == "1":
        _add(Path(repo_root) / "extensions")
        if kb_repo_dir is not None:
            kb_ext = Path(kb_repo_dir) / "tools" / "extensions"
            if kb_ext.is_dir():
                _add(kb_ext)

    return dirs
