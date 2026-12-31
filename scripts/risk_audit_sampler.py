#!/usr/bin/env python3
"""ProofMesh 725 安全风险抽样扫库脚本（纯标准库，零第三方依赖）。

用法示例：
  # 离线本地扫库
  python3 scripts/risk_audit_sampler.py --kb-repo ../ProofMesh-KB-725-1227 --once --sample-size 10 --out-md audit.md
  # 在线调用 HQ 网关定期抽样扫库
  python3 scripts/risk_audit_sampler.py --base-url https://bb.example.org --hq-token <HQ_TOKEN> --interval 3600 --out-json audit.jsonl
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[1]
_BENCH_DIR = str(_REPO_ROOT / "contracts" / "bench-1227")
if _BENCH_DIR not in sys.path:
    sys.path.insert(0, _BENCH_DIR)

from _risk_audit import scan_kb_risk  # noqa: E402


def _fetch_remote_audit(base_url: str, hq_token: str, *, sample_size: int, seed: int | None, timeout: float) -> dict[str, Any]:
    params: dict[str, str] = {"sample_size": str(sample_size)}
    if seed is not None:
        params["seed"] = str(seed)
    url = f"{base_url.rstrip('/')}/admin/risk-audit?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {hq_token}",
            "User-Agent": "proofmesh-risk-audit/1.0",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def render_markdown(report: dict[str, Any]) -> str:
    tc = report.get("tier_counts") or {}
    lines = [
        f"# ProofMesh 725 安全风险抽样扫库报告",
        "",
        f"- **扫描时间**：`{report.get('scanned_at', '-')}`",
        f"- **正式卡片总数**：`{report.get('total_formal_cards', 0)}`",
        f"- **风险分布**：高风险 `{tc.get('high', 0)}` / 中风险 `{tc.get('medium', 0)}` / 低风险 `{tc.get('low', 0)}`",
        f"- **疑似串通互审对（≥3 次同对）**：`{len(report.get('collusion_pairs') or [])}`",
        f"- **待重检（needs_recheck）**：`{len(report.get('stale_recheck_ids') or [])}`",
        f"- **无条件但未过 Lean 卡片**：`{len(report.get('unconditional_unverified_ids') or [])}`",
        "",
    ]
    pairs = report.get("collusion_pairs") or []
    if pairs:
        lines.extend(["## 疑似串通互审对", ""])
        for p in pairs:
            lines.append(f"- `{p['author_id']}` ↔ `{p['reviewer_id']}`：**{p['count']} 张**（{', '.join(p.get('entry_ids', [])[:5])}）")
        lines.append("")

    lines.extend([
        "## 本轮风险加权抽样复查清单",
        "",
        "| 风险分 | 等级 | 卡片 ID | 分类 | 状态 | 作者 / 审稿人 | 依赖度 | 风险标签 |",
        "| ---: | :---: | --- | --- | --- | --- | ---: | --- |",
    ])
    for item in report.get("sample") or []:
        flags = ", ".join(item.get("risk_flags") or []) or "-"
        lines.append(
            f"| {item['risk_score']} | {item['risk_tier']} | `{item['entry_id']}` | `{item['category']}` | "
            f"`{item['trust_state']}` | `{item.get('author_id') or '-'}` / `{item.get('reviewer_id') or '-'}` | "
            f"{item.get('dependent_count', 0)} | `{flags}` |"
        )
    lines.append("")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="ProofMesh 725 安全风险抽样扫库工具")
    src = parser.add_mutually_exclusive_group(required=True)
    src.add_argument("--kb-repo", default="", help="离线模式：本地知识仓目录")
    src.add_argument("--base-url", default="", help="在线模式：HQ 网关地址")
    parser.add_argument("--hq-token", default="", help="在线模式：HQ 令牌（can_curate=true）")
    parser.add_argument("--sample-size", type=int, default=10, help="每次抽样数量（默认 10）")
    parser.add_argument("--seed", type=int, default=None, help="可选随机种子（用于复现）")
    parser.add_argument("--timeout", type=float, default=20.0, help="在线请求超时秒数")
    parser.add_argument("--out-md", default="", help="可选：写入中文 Markdown 抽查报告")
    parser.add_argument("--out-json", default="", help="可选：追加写入 JSONL 扫库日志")
    parser.add_argument("--once", action="store_true", help="仅扫一次后退出")
    parser.add_argument("--interval", type=float, default=3600.0, help="周期扫库间隔秒数（默认 3600s）")
    parser.add_argument("--fail-on-high", action="store_true", help="发现高风险卡或疑似串通对时返回退出码 2")
    args = parser.parse_args(argv)

    if args.base_url and not args.hq_token:
        parser.error("在线模式 (--base-url) 必须提供 --hq-token")

    while True:
        if args.kb_repo:
            report = scan_kb_risk(args.kb_repo, sample_size=args.sample_size, seed=args.seed)
        else:
            report = _fetch_remote_audit(
                args.base_url, args.hq_token, sample_size=args.sample_size, seed=args.seed, timeout=args.timeout
            )
        tc = report.get("tier_counts") or {}
        print(
            f"[{report.get('scanned_at')}] 扫库完成: total={report.get('total_formal_cards')} "
            f"high={tc.get('high', 0)} med={tc.get('medium', 0)} low={tc.get('low', 0)} "
            f"collusion={len(report.get('collusion_pairs') or [])} sample={report.get('sample_size')}",
            flush=True,
        )
        if args.out_md:
            out_md = Path(args.out_md)
            out_md.parent.mkdir(parents=True, exist_ok=True)
            out_md.write_text(render_markdown(report), encoding="utf-8")
        if args.out_json:
            out_json = Path(args.out_json)
            out_json.parent.mkdir(parents=True, exist_ok=True)
            with out_json.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(report, ensure_ascii=False) + "\n")
        if args.once:
            has_high = (tc.get("high", 0) > 0) or bool(report.get("collusion_pairs"))
            return 2 if (args.fail_on_high and has_high) else 0
        time.sleep(max(5.0, float(args.interval)))


if __name__ == "__main__":
    raise SystemExit(main())
