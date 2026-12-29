"""Frozen finite experiments for #126. No submissions, keys or receipts enter the KB."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable


def _sieve() -> tuple[int, ...]:
    return tuple(sum(math.gcd(i, 210) == 1 for i in range(1, n + 1)) for n in (64, 128, 256, 512))


def _moments() -> tuple[int, ...]:
    return tuple(sum((-1)**i * i**k for i in range(1, 65)) for k in range(4))


def _composites() -> tuple[int, ...]:
    return tuple(next(n for n in range(a, 301, 30)
                      if any(n % d == 0 for d in range(2, math.isqrt(n) + 1)))
                 for a in (1, 7, 11, 13, 17))


def _discrepancies() -> tuple[int, ...]:
    maxima = []
    for q in (3, 5, 7, 11):
        balance = peak = 0
        for n in range(1, 257):
            if math.gcd(n, q) == 1:
                balance += (-1)**n * n
            peak = max(peak, abs(balance))
        maxima.append(peak)
    return tuple(maxima)


@dataclass(frozen=True)
class Variant:
    variant_id: str
    track: str
    input_domain: str
    pass_criterion: str
    falsification_criterion: str
    _compute: Callable[[], tuple[int, ...]]

    def verifier(self, answer: Any) -> bool:
        expected = self._compute()
        return (type(answer) is list and len(answer) == len(expected)
                and all(type(x) is int for x in answer) and tuple(answer) == expected)

    @property
    def held_out_canary_fingerprints(self) -> tuple[str, str]:
        digest = hashlib.sha256(_canonical(self._compute()).encode()).hexdigest()
        return ("pm725-private-" + digest[:24], digest)


VARIANTS = (
    Variant("sieve-210-v1", "regression_anchor", "N = 64,128,256,512 in order. Integers 1 <= n <= N.",
            "Submit the four counts of n coprime to 210.",
            "At any N the count differs from direct enumeration excluding multiples of 2,3,5,7.", _sieve),
    Variant("parity-moments-v1", "regression_anchor", "1 <= n <= 64, k = 0,1,2,3 in order.",
            "Submit the four sums of (-1)^n * n^k.",
            "Any moment differs from its even subtotal minus its odd subtotal.", _moments),
    Variant("composite-residues-v1", "falsification", "2 <= n <= 300, residues 1,7,11,13,17 mod 30 in order.",
            "Refute primality in each class with its least composite n.",
            "A witness is out of range, in the wrong class, prime, or has a smaller composite in its class.",
            _composites),
    Variant("weighted-prefix-v1", "open_probe", "q = 3,5,7,11 in order, 1 <= N <= 256.",
            "For each q submit max over N of |sum of (-1)^n * n for 1 <= n <= N coprime to q|.",
            "A prefix exceeds the reported maximum or no prefix attains it.", _discrepancies),
)


def list_variant_subgoals() -> list[dict[str, str]]:
    return [dict(variant_id=v.variant_id, track=v.track, input_domain=v.input_domain,
                 pass_criterion=v.pass_criterion, falsification_criterion=v.falsification_criterion)
            for v in VARIANTS]


def verify_variant_submission(variant_id: str, answer: Any) -> dict[str, bool]:
    passed = any(v.variant_id == variant_id and v.verifier(answer) for v in VARIANTS)
    return {"passed": passed}


def _canonical(values: tuple[int, ...]) -> str:
    return json.dumps(values, separators=(",", ":"))


# Match both the seals and the actual JSON answer arrays, including nested snippets.
_FINGERPRINTS = tuple(mark for v in VARIANTS for mark in v.held_out_canary_fingerprints)
_VECTORS = tuple(v._compute() for v in VARIANTS)
_ANSWERS = tuple(_canonical(vector) for vector in _VECTORS)


def contains_held_out(value: Any) -> bool:
    """Inspect decoded JSON directly so escaping never hides whitespace in strings."""
    pending = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, str):
            compact = "".join(item.casefold().split())
            if any(term in compact for term in _FINGERPRINTS + _ANSWERS):
                return True
        elif isinstance(item, dict):
            pending.extend(item.keys())
            pending.extend(item.values())
        elif isinstance(item, (list, tuple)):
            if tuple(item) in _VECTORS:
                return True
            pending.extend(item)
    return False


def _scan_tree(root: Path) -> int:
    if root.is_symlink() or not root.is_dir():
        raise ValueError("unavailable KB")
    count = 0
    for path in root.iterdir():
        if path.is_symlink() or contains_held_out(path.name):
            raise ValueError("unsafe KB entry")
        if path.is_dir():
            count += _scan_tree(path)
        elif path.is_file():
            text = path.read_text(encoding="utf-8-sig")
            if contains_held_out(text):
                raise ValueError("held-out content")
            if path.suffix.lower() == ".json":
                # Decode escaped characters exactly as retrieval would.
                if contains_held_out(json.loads(text)):
                    raise ValueError("held-out content")
            count += 1
        else:
            raise ValueError("unsupported KB entry")
    return count


def check_kb_leakage(kb_root: str | Path, *, atlas=None) -> dict[str, Any]:
    """Scan the complete v3 tree, including drafts. Optionally probe a running index."""
    root = Path(kb_root)
    probes = 0
    try:
        count = _scan_tree(root)
        if not count:
            raise ValueError("empty KB")
        if atlas is not None:
            from atlas_client import query_atlas
            # Only public search terms may enter query logs.
            for variant in VARIANTS:
                result = query_atlas(atlas, root, variant.variant_id)
                if result.get("ok") is not True or not isinstance(result.get("hits"), list):
                    raise ValueError("unsafe search result")
                probes += 1
    except (ValueError, OSError, RuntimeError, RecursionError):
        return {"ok": False, "error": "leakage_or_incomplete_scan"}
    return {"ok": True, "files_checked": count, "atlas_queries": probes}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list")
    verify = commands.add_parser("verify", help="read a JSON integer array from stdin")
    verify.add_argument("variant_id")
    check = commands.add_parser("check")
    check.add_argument("kb_root", type=Path, help="path to kb/v3")
    check.add_argument("--atlas", action="store_true", help="also require resident default search probes")
    args = parser.parse_args()
    if args.command == "list":
        print(json.dumps(list_variant_subgoals(), indent=2))
        return 0
    if args.command == "verify":
        try:
            result = verify_variant_submission(args.variant_id, json.load(sys.stdin))
        except (ValueError, RecursionError):
            result = {"passed": False}
        print(json.dumps(result))
        return 0 if result["passed"] else 1
    if args.atlas:
        from atlas_client import ResidentAtlasClient
        try:
            with ResidentAtlasClient(kb_roots=[args.kb_root]) as atlas:
                result = check_kb_leakage(args.kb_root, atlas=atlas)
        except (OSError, RuntimeError):
            result = {"ok": False, "error": "atlas_unavailable"}
    else:
        result = check_kb_leakage(args.kb_root)
    print(json.dumps(result))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
