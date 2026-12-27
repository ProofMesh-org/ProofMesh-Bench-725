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
from handoff import _open_regular, handoff_from_dict  # noqa: E402
from mcp_server import build_app_from_env, serve_stdio  # noqa: E402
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
    p_sh.add_argument("--kb-v3-root", default=str(_THIS_DIR.parents[1] / "kb" / "v3"))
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
        path = Path(args.handoff_json)
        with _open_regular(path.parent, path.name) as stream:
            handoff = handoff_from_dict(json.load(stream))
        handoff.compute_artifact_hashes(path.parent)
        content_text, cfg_sha, fp = handoff.to_pm_delivery_content(entry_id=args.entry_id)
        saved_path = handoff.save_to_kb_v3(args.kb_v3_root, args.entry_id, artifact_root=path.parent)
        rec = pm.prepare_delivery(
            project_id=args.project,
            work_id=args.work,
            work_version=args.work_version,
            lease_epoch=args.lease_epoch,
            request_id=args.request_id,
            kind=handoff.delivery_kind,
            config_sha256=cfg_sha,
            evidence_level=handoff.evidence_level,
            content_text=content_text,
            input_fingerprint=fp,
        )
        receipt = pm.submit_delivery(rec)
        knowledge_receipt = None
        if args.sync_knowledge:
            ke = handoff.to_pm_knowledge_entry(args.entry_id)
            knowledge_receipt = pm.record_knowledge(project_id=args.project, **ke)
        _print_json({"ok": True, "kb_v3_path": str(saved_path), "receipt": receipt, "knowledge_receipt": knowledge_receipt})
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
        kb_roots = args.kb_root or [str(_THIS_DIR.parents[1] / "kb" / "v3")]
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
        kb_roots = args.kb_root or [str(_THIS_DIR.parents[1] / "kb" / "v3")]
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

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
