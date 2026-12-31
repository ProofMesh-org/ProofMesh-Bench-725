#!/usr/bin/env python3
"""1227 数学研究台（V3.0）轻量化命令行入口（零重型决策引擎依赖）。

子命令：
- `validate-manifest` : 本地校验 `bench.json`（对齐 ProofMesh `BenchManifest::validate_for`）
- `bind`              : 向 ProofMesh v4 项目绑定 `research-1227` 清单
- `list-work`         : 查询项目工单
- `claim`             : 认领工单租约
- `submit-handoff`    : 提交 6 字段交接单（outbox + kb/v3 + PM 交付）
- `review`            : 非作者独立复核
- `query`             : 调用常驻 `pm-atlas` 检索
- `refresh`           : 增量刷新 `pm-atlas`
- `verify-lean`       : Lean 4.36.0 单文件或三路重放校验
- `mcp`               : 启动 stdio MCP 服务
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

_THIS_DIR = Path(__file__).resolve().parent
_PM_BRIDGE_DIR = _THIS_DIR.parent / "pm-bridge"
for _p in (str(_THIS_DIR), str(_PM_BRIDGE_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import client as pm_bridge  # noqa: E402
from atlas_client import ResidentAtlasClient  # noqa: E402
from blackboard import BlackboardStore, resolve_kb_repo_dir  # noqa: E402
from gateway import BlackboardGatewayServer, GatewayAuth, GitSyncWorker  # noqa: E402
from handoff import handoff_from_dict  # noqa: E402
from mcp_server import build_app_from_env, serve_stdio  # noqa: E402


def _default_kb_v3_root() -> str:
    env_v3 = os.environ.get("PM1227_KB_V3_ROOT", "").strip()
    if env_v3:
        return env_v3
    repo_dir = resolve_kb_repo_dir(_THIS_DIR.parents[1])
    if repo_dir is not None:
        return str(repo_dir / "kb" / "v3")
    return str(_THIS_DIR.parents[1] / "kb" / "v3")
from verifier import DEFAULT_LEAN_TIMEOUT_SECS, three_way_replay, verify_lean_source  # noqa: E402


def _print_json(data: Any) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


def _make_pm_client(args: argparse.Namespace) -> pm_bridge.PMBridgeClient:
    base_url = args.host or os.environ.get("PM_BASE_URL", "")
    if not base_url:
        raise SystemExit("错误：请通过 --host 或 PM_BASE_URL 指定 ProofMesh Host 地址")
    token = os.environ.get("PM_TOKEN", "").strip() or None
    outbox = Path(args.outbox) if getattr(args, "outbox", None) else Path(".pm1227_outbox")
    return pm_bridge.PMBridgeClient(
        base_url=base_url,
        token=token,
        outbox_dir=outbox,
        dry_run=bool(getattr(args, "dry_run", False)),
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="1227 数学研究台 (V3.0) CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_val = sub.add_parser("validate-manifest", help="校验研究台 bench.json 清单")
    p_val.add_argument("manifest", help="清单 JSON 路径")
    p_val.add_argument("--bench-id", default="research-1227")

    p_bind = sub.add_parser("bind", help="向 ProofMesh 项目绑定研究台")
    p_bind.add_argument("--host", default="")
    p_bind.add_argument("--project", required=True)
    p_bind.add_argument("--bench-id", default="research-1227")
    p_bind.add_argument("--manifest", default=str(_THIS_DIR / "bench.json"))
    p_bind.add_argument("--expected-revision", type=int, default=0)
    p_bind.add_argument("--disable", action="store_true")
    p_bind.add_argument("--dry-run", action="store_true")

    p_lw = sub.add_parser("list-work", help="查询项目工单")
    p_lw.add_argument("--host", default="")
    p_lw.add_argument("--project", required=True)
    p_lw.add_argument("--claimable", action="store_true")
    p_lw.add_argument("--limit", type=int, default=20)
    p_lw.add_argument("--dry-run", action="store_true")

    p_cl = sub.add_parser("claim", help="认领工单租约")
    p_cl.add_argument("--host", default="")
    p_cl.add_argument("--project", required=True)
    p_cl.add_argument("--work", required=True)
    p_cl.add_argument("--work-version", type=int, required=True)
    p_cl.add_argument("--expected-epoch", type=int, required=True)
    p_cl.add_argument("--dry-run", action="store_true")

    p_sh = sub.add_parser("submit-handoff", help="提交 6 字段研究交接单")
    p_sh.add_argument("--host", default="")
    p_sh.add_argument("--project", required=True)
    p_sh.add_argument("--work", required=True)
    p_sh.add_argument("--work-version", type=int, required=True)
    p_sh.add_argument("--lease-epoch", type=int, required=True)
    p_sh.add_argument("--request-id", required=True)
    p_sh.add_argument("--entry-id", required=True)
    p_sh.add_argument("--handoff-json", required=True)
    p_sh.add_argument("--kb-v3-root", default=_default_kb_v3_root())
    p_sh.add_argument("--outbox", default=".pm1227_outbox")
    p_sh.add_argument("--sync-knowledge", action="store_true")
    p_sh.add_argument("--dry-run", action="store_true")

    p_rv = sub.add_parser("review", help="非作者独立复核")
    p_rv.add_argument("--host", default="")
    p_rv.add_argument("--project", required=True)
    p_rv.add_argument("--delivery", required=True)
    p_rv.add_argument("--version", type=int, required=True)
    p_rv.add_argument("--decision", choices=("accepted", "needs_revision"), required=True)
    p_rv.add_argument("--note", required=True)
    p_rv.add_argument("--reviewer", required=True)
    p_rv.add_argument("--author", required=True)
    p_rv.add_argument("--statement-false", action="store_true")
    p_rv.add_argument("--dry-run", action="store_true")

    p_q = sub.add_parser("query", help="调用常驻 pm-atlas 检索")
    p_q.add_argument("query")
    p_q.add_argument("--kb-root", action="append", default=[])
    p_q.add_argument("--lean-root", action="append", default=[])
    p_q.add_argument("--unconditional-only", action="store_true")
    p_q.add_argument("--no-barriers", action="store_true")
    p_q.add_argument("--limit", type=int, default=10)

    p_rf = sub.add_parser("refresh", help="触发 pm-atlas 增量刷新")
    p_rf.add_argument("--kb-root", action="append", default=[])
    p_rf.add_argument("--lean-root", action="append", default=[])

    p_vl = sub.add_parser("verify-lean", help="Lean 4.36.0 单文件或三路重放校验")
    p_vl.add_argument("--source", required=True)
    p_vl.add_argument("--declaration", required=True)
    p_vl.add_argument("--removed")
    p_vl.add_argument("--replacement")
    p_vl.add_argument("--timeout", type=float, default=DEFAULT_LEAN_TIMEOUT_SECS)

    sub.add_parser("mcp", help="启动 stdio MCP 服务")

    p_bbo = sub.add_parser("bb-overview", help="查看大黑板精简总览")
    p_bbo.add_argument("--kb-repo", default="")
    p_bbo.add_argument("--max-items", type=int, default=8)

    p_bbd = sub.add_parser("bb-drafts", help="查看待审草稿队列")
    p_bbd.add_argument("--kb-repo", default="")
    p_bbd.add_argument("--limit", type=int, default=30)

    p_bbr = sub.add_parser("bb-review", help="纯黑板非作者复核晋级/证伪")
    p_bbr.add_argument("--kb-repo", default="")
    p_bbr.add_argument("--entry-id", required=True)
    p_bbr.add_argument("--reviewer", required=True)
    p_bbr.add_argument("--decision", choices=("accepted", "needs_revision", "refuted"), required=True)
    p_bbr.add_argument("--note", required=True)
    p_bbr.add_argument("--model-id", required=True)
    p_bbr.add_argument("--verification-method", required=True)
    p_bbr.add_argument("--evidence-summary", required=True)
    p_bbr.add_argument("--target-category")
    p_bbr.add_argument("--refutes-entry-id")
    p_bbr.add_argument("--bounty-action", choices=("complete", "reopen"))

    p_bbc = sub.add_parser("bb-curate", help="编辑部擦黑板刷新 BLACKBOARD.md")
    p_bbc.add_argument("--kb-repo", default="")
    p_bbc.add_argument("--editor", required=True)
    p_bbc.add_argument("--note", default="")

    p_gw = sub.add_parser("gateway", help="启动单写入者 HTTP/MCP 网关与 /monitor 实时监工台")
    p_gw.add_argument("--host", default="127.0.0.1")
    p_gw.add_argument("--port", type=int, default=8765)
    p_gw.add_argument("--tokens-file", default="")
    p_gw.add_argument("--git-sync", action="store_true")
    p_gw.add_argument("--auto-push", action="store_true")
    p_gw.add_argument("--git-branch", default="main")
    p_gw.add_argument("--git-interval", type=float, default=30.0)
    p_gw.add_argument("--public-url", default="", help="公开 HTTPS 反代域名（用于 GET /join.md）")
    p_gw.add_argument("--double-review", action="store_true", help="强制开启跨家族双审模式（默认单人非作者审核）")
    p_gw.add_argument("--freeform-models", action="store_true", help="关闭严格 PM 模型目录选择（默认强制从 GET /models 选择）")
    p_gw.add_argument("--allow-unauthenticated", action="store_true", help="显式允许回环地址无令牌启动（仅限本地离线调试，严禁反代）")
    p_gw.add_argument("--allow-unsandboxed-lean", action="store_true", help="显式允许在无 bwrap 沙盒时运行 Lean（不推荐）")
    p_gw.add_argument("--disable-lean-verified", action="store_true", help="应急关闭 Lean verified 晋级与 pm1227_lean_verify")

    args = parser.parse_args(argv)

    if args.cmd == "validate-manifest":
        manifest = json.loads(Path(args.manifest).read_text(encoding="utf-8"))
        pm_bridge.validate_bench_manifest(manifest, args.bench_id)
        _print_json({"ok": True, "bench_id": manifest["bench_id"], "version": manifest["version"]})
        return 0

    if args.cmd == "bind":
        pm = _make_pm_client(args)
        manifest = json.loads(Path(args.manifest).read_text(encoding="utf-8")) if args.manifest else None
        res = pm.bind_bench(
            project_id=args.project,
            bench_id=args.bench_id,
            expected_revision=args.expected_revision,
            enabled=not args.disable,
            manifest=manifest,
        )
        _print_json(res)
        return 0

    if args.cmd == "list-work":
        _print_json(_make_pm_client(args).list_work(args.project, claimable=args.claimable, limit=args.limit))
        return 0

    if args.cmd == "claim":
        _print_json(
            _make_pm_client(args).claim_work(
                args.project,
                args.work,
                work_version=args.work_version,
                expected_epoch=args.expected_epoch,
            )
        )
        return 0

    if args.cmd == "submit-handoff":
        pm = _make_pm_client(args)
        handoff = handoff_from_dict(
            json.loads(Path(args.handoff_json).read_text(encoding="utf-8")),
            allow_trusted_state=False,
        )
        rec = handoff.prepare_pm_delivery(
            pm,
            entry_id=args.entry_id,
            project_id=args.project,
            work_id=args.work,
            work_version=args.work_version,
            lease_epoch=args.lease_epoch,
            request_id=args.request_id,
        )
        # 安全顺序：先提交 ProofMesh 成功后落盘 `_drafts/`，严禁未复核写入正式 `kb/v3/` 或 `/knowledge`。
        receipt, path = handoff.submit_pm_delivery(pm, rec, args.kb_v3_root)
        _print_json({"ok": True, "trust_state": "draft", "draft_path": str(path) if path else None, "receipt": receipt})
        return 0

    if args.cmd == "review":
        res = _make_pm_client(args).review_delivery(
            project_id=args.project,
            delivery_id=args.delivery,
            version=args.version,
            decision=args.decision,
            note=args.note,
            reviewer_id=args.reviewer,
            author_id=args.author,
            statement_false=args.statement_false,
        )
        _print_json(res)
        return 0

    if args.cmd == "query":
        kb_roots = args.kb_root or [_default_kb_v3_root()]
        with ResidentAtlasClient(kb_roots=kb_roots, lean_roots=args.lean_root) as atlas:
            res = atlas.query(
                args.query,
                unconditional_only=args.unconditional_only,
                include_barriers=not args.no_barriers,
                limit=args.limit,
            )
        _print_json(res)
        return 0 if res.get("ok") else 1

    if args.cmd == "refresh":
        kb_roots = args.kb_root or [_default_kb_v3_root()]
        with ResidentAtlasClient(kb_roots=kb_roots, lean_roots=args.lean_root) as atlas:
            res = atlas.refresh()
        _print_json(res)
        return 0 if res.get("ok") else 1

    if args.cmd == "verify-lean":
        src = Path(args.source).read_text(encoding="utf-8")
        if args.removed:
            rem = Path(args.removed).read_text(encoding="utf-8")
            rep = Path(args.replacement).read_text(encoding="utf-8") if args.replacement else None
            res = three_way_replay(src, rem, rep, declaration=args.declaration, timeout=args.timeout)
            _print_json(res)
            return 0 if res["verdict"] in ("verified_irreplaceable", "replaceable_wrapper") else 1
        res = verify_lean_source(src, declaration=args.declaration, timeout=args.timeout)
        _print_json(res)
        return 0 if res["status"] == "kernel_checked" else 1

    if args.cmd == "mcp":
        return serve_stdio(build_app_from_env())

    def _open_bb(explicit: str) -> BlackboardStore:
        kb_dir = Path(explicit) if explicit else resolve_kb_repo_dir(_THIS_DIR.parents[1])
        if kb_dir is None:
            raise SystemExit("错误：请通过 --kb-repo 或 PM1227_KB_REPO_DIR 指定独立知识大仓目录")
        return BlackboardStore(kb_dir)

    if args.cmd == "bb-overview":
        _print_json(_open_bb(args.kb_repo).overview(max_items=args.max_items))
        return 0

    if args.cmd == "bb-drafts":
        _print_json(_open_bb(args.kb_repo).list_drafts(limit=args.limit))
        return 0

    if args.cmd == "bb-review":
        _print_json(
            _open_bb(args.kb_repo).review_draft(
                args.entry_id,
                args.reviewer,
                args.decision,
                args.note,
                model_id=args.model_id,
                verification_method=args.verification_method,
                evidence_summary=args.evidence_summary,
                target_category=args.target_category,
                refutes_entry_id=args.refutes_entry_id,
                bounty_action=args.bounty_action,
            )
        )
        return 0

    if args.cmd == "bb-curate":
        _print_json(_open_bb(args.kb_repo).curate_digest(editor_id=args.editor, note=args.note))
        return 0

    if args.cmd == "gateway":
        if args.double_review:
            os.environ["PM1227_SINGLE_REVIEW_MODE"] = "0"
        elif "PM1227_SINGLE_REVIEW_MODE" not in os.environ:
            os.environ["PM1227_SINGLE_REVIEW_MODE"] = "1"
        if args.freeform_models:
            os.environ["PM1227_STRICT_MODEL_CATALOG"] = "0"
        elif "PM1227_STRICT_MODEL_CATALOG" not in os.environ:
            os.environ["PM1227_STRICT_MODEL_CATALOG"] = "1"
        if args.disable_lean_verified:
            os.environ["PM1227_DISABLE_LEAN_VERIFIED"] = "1"
        if args.allow_unsandboxed_lean:
            os.environ["PM1227_LEAN_REQUIRE_SANDBOX"] = "0"
        elif os.name == "posix" and sys.platform == "linux" and "PM1227_LEAN_REQUIRE_SANDBOX" not in os.environ:
            os.environ["PM1227_LEAN_REQUIRE_SANDBOX"] = "1"
        if not args.tokens_file and not args.allow_unauthenticated:
            raise SystemExit("安全红线：启动网关必须提供 --tokens-file（避免回环反代下无鉴权匿名 HQ 裁决）；纯本地调试请显式加 --allow-unauthenticated。")
        strict_model_catalog = os.environ.get("PM1227_STRICT_MODEL_CATALOG", "").strip().lower() in {"1", "true", "yes"}
        lean_require_sandbox = os.environ.get("PM1227_LEAN_REQUIRE_SANDBOX", "").strip().lower() in {"1", "true", "yes"}
        lean_verified_disabled = os.environ.get("PM1227_DISABLE_LEAN_VERIFIED", "").strip().lower() in {"1", "true", "yes"}
        self_calibration_enabled = os.environ.get("PM1227_SELF_CALIBRATION", "1").strip().lower() not in {"0", "false", "no", "off"}
        review_mode = "double" if os.environ.get("PM1227_SINGLE_REVIEW_MODE", "").strip().lower() not in {"1", "true", "yes"} else "single"
        app = build_app_from_env()
        auth = GatewayAuth.from_json_file(args.tokens_file) if args.tokens_file else GatewayAuth()
        gw = BlackboardGatewayServer(
            app,
            host=args.host,
            port=args.port,
            auth=auth,
            public_base_url=args.public_url or None,
        )
        if args.git_sync and app.blackboard is not None:
            gw.git_sync = GitSyncWorker(
                app.blackboard.root,
                writer_lock=gw.writer_lock,
                branch=args.git_branch,
                auto_push=args.auto_push,
                interval_secs=args.git_interval,
            )
        _print_json({
            "ok": True,
            "host": args.host,
            "port": args.port,
            "auth_enabled": auth.enabled,
            "blackboard_enabled": app.blackboard is not None,
            "atlas_enabled": app.atlas_client is not None,
            "extensions_enabled": bool(app.extension_registry.enabled),
            "channel_plugin_loaded": app.extension_registry.has_tool("ext_blackboard_post_channel"),
            "certified_reviewer_families": auth.certified_reviewer_families(),
            "review_mode": review_mode,
            "strict_model_catalog": strict_model_catalog,
            "lean_require_sandbox": lean_require_sandbox,
            "lean_verified_disabled": lean_verified_disabled,
            "self_calibration_enabled": self_calibration_enabled,
            "models_endpoint": "/models",
            "git_sync": bool(gw.git_sync),
            "registration_enabled": bool(gw.registration_passkey and auth.token_file is not None),
            "public_base_url": gw.public_base_url,
        })
        gw.serve_forever()
        return 0

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
