"""Custodian CLI. Operational failure is distinct from a valid negative finding."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import zlib
from pathlib import Path

from benchmarks.blind.blindlib.canonical import digest_obj, load_json

from .blinding import blind
from .demo import demo
from .manifest import freeze_run
from .replay_audit import audit_arm
from .schema import ARMS
from .scorer import score
from .workspace import acknowledge, run_worker, seal_baton, start_baton


def parser() -> argparse.ArgumentParser:
    cli = argparse.ArgumentParser(prog="python3 -m benchmarks.m4_relay")
    sub = cli.add_subparsers(dest="action", required=True)
    for name, help_text in (
        ("init-run", "freeze the common protocol and private exclusions"),
        ("start-baton", "prepare a new isolated worker mount"),
        ("worker", "run a worker tool inside the session sandbox"),
        ("seal-baton", "freeze artifacts and observer data"),
        ("ack-baton", "check an independent upload receipt"),
        ("blind", "issue randomized reviewer projections once"),
        ("audit-arm", "verify all seals, Lean and retrieval evidence"),
        ("score", "check reviews, unblind and issue the verdict"),
        ("demo-e2e", "run a synthetic nine-baton rehearsal"),
    ):
        p = sub.add_parser(name, help=help_text)
        p.add_argument("--out" if name in ("init-run", "demo-e2e") else "--run",
                       dest="root", required=True, type=Path)
        if name in ("start-baton", "seal-baton", "worker", "audit-arm"):
            p.add_argument("--arm", choices=ARMS, required=True)
            if name != "audit-arm":
                p.add_argument("--baton", required=True)
        if name == "init-run":
            for key in ("plan", "problem", "kb-root", "eval", "answers", "bundle", "commitment"):
                p.add_argument("--" + key, required=key in ("plan", "problem", "kb-root", "eval"), type=Path)
        elif name == "start-baton":
            p.add_argument("--agent-id", required=True)
            p.add_argument("--session-id", required=True)
            p.add_argument("--history-messages", type=int, required=True)
        elif name == "worker":
            p.add_argument("command", nargs=argparse.REMAINDER)
        elif name == "seal-baton":
            p.add_argument("--observation", required=True, type=Path)
            p.add_argument("--logs", type=Path)
        elif name == "ack-baton":
            p.add_argument("--receipt", required=True, type=Path)
        elif name == "score":
            p.add_argument("--review", action="append", required=True, type=Path)
            p.add_argument("--adjudicator", type=Path)
    return cli


def _load(path):
    return load_json(path) if path else None


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    action, root = args.action, args.root.absolute()
    try:
        if action == "init-run":
            plan = freeze_run(root, _load(args.plan), args.problem.read_text("utf-8"), args.kb_root,
                              _load(args.eval), answers=_load(args.answers) or [], bundle=_load(args.bundle),
                              commitment=_load(args.commitment))
            result = {"run_sha256": digest_obj(plan)}
        elif action == "start-baton":
            path = start_baton(root, args.arm, args.baton, agent_id=args.agent_id,
                               session_id=args.session_id, history_messages=args.history_messages)
            result = {"workspace": str(path)}
        elif action == "worker":
            cmd = args.command
            return run_worker(root, args.arm, args.baton, cmd[1:] if cmd[:1] == ["--"] else cmd)
        elif action == "seal-baton":
            seal = seal_baton(root, args.arm, args.baton, _load(args.observation), logs=args.logs)
            result = dict(manifest_sha256=digest_obj(seal), truncated=seal["truncated"],
                          stop_reason=seal["stop_reason"], sealed_at=seal["sealed_at"])
        elif action == "ack-baton":
            receipt = acknowledge(root, _load(args.receipt))
            result = dict(receipt_checked=True, truncated=receipt["truncated"], stop_reason=receipt["stop_reason"])
        elif action == "blind":
            result = blind(root)
        elif action == "audit-arm":
            report = audit_arm(root, args.arm)
            result = {"report": str(root / "audits" / f"{args.arm}.json"),
                      "lean_clean": all(r["lean_clean"] for r in report["batons"])}
        else:
            report = demo(root) if action == "demo-e2e" else score(
                root, [_load(p) for p in args.review], _load(args.adjudicator))
            result = report if "packets" in report else dict(
                verdict=report["verdict"], blockers=report["blockers"], reports=str(root / "reports"))
        print(json.dumps(result, sort_keys=True, ensure_ascii=False))
        return 0
    except (ValueError, OSError, KeyError, TypeError, RuntimeError, subprocess.SubprocessError, zlib.error) as exc:
        print(f"m4: {exc}", file=sys.stderr)
        return 1
