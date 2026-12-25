#!/usr/bin/env python3
"""Stdlib-only freeze-only Rust LOC ratchet gate (C-060 / DEC-36 Option A).

Caps all new/non-ratcheted production `src/**/*.rs` files at `default_max_lines`
(1,000) and test `*.rs` files at `default_test_max_lines` (1,200), while freezing
surviving >cap files in `loc-ratchet.toml` at their exact current line counts so
they can only shrink.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from pathlib import Path
from typing import Any

try:
    import tomllib  # type: ignore[import-not-found]
except ModuleNotFoundError:  # Python 3.10 fallback
    tomllib = None  # type: ignore[assignment]

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_HINT_MARGIN = 50
_INT_RE = re.compile(r"\A[0-9]+\Z")


def _strip_toml_comment(line: str) -> str:
    in_double = False
    in_single = False
    escaped = False
    for idx, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if in_double:
            if ch == "\\":
                escaped = True
            elif ch == '"':
                in_double = False
            continue
        if in_single:
            if ch == "'":
                in_single = False
            continue
        if ch == '"':
            in_double = True
        elif ch == "'":
            in_single = True
        elif ch == "#":
            return line[:idx]
    return line


def _parse_simple_toml(text: str) -> dict[str, Any]:
    """Minimal strict parser for loc-ratchet.toml when tomllib is unavailable."""
    data: dict[str, Any] = {}
    current_table: dict[str, Any] = data
    for lineno, raw_line in enumerate(text.splitlines(), start=1):
        line = _strip_toml_comment(raw_line).strip()
        if not line:
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1].strip()
            if section != "ratchet":
                raise ValueError(f"unsupported TOML section [{section}] at line {lineno}")
            if section in data:
                raise ValueError(f"duplicate TOML section [{section}] at line {lineno}")
            table: dict[str, Any] = {}
            data[section] = table
            current_table = table
            continue
        if "=" not in line:
            raise ValueError(f"invalid TOML assignment at line {lineno}: {raw_line!r}")
        raw_key, raw_val = line.split("=", 1)
        key = raw_key.strip()
        val_str = raw_val.strip()
        if len(key) >= 2 and key[0] == '"' and key[-1] == '"':
            key = key[1:-1]
        elif len(key) >= 2 and key[0] == "'" and key[-1] == "'":
            key = key[1:-1]
        elif not key or any(c.isspace() for c in key):
            raise ValueError(f"invalid TOML key at line {lineno}: {raw_key!r}")
        if key in current_table:
            raise ValueError(f"duplicate TOML key {key!r} at line {lineno}")
        val_clean = val_str.replace("_", "")
        if not _INT_RE.match(val_clean):
            raise ValueError(f"expected non-negative integer for {key!r} at line {lineno}: {val_str!r}")
        current_table[key] = int(val_clean)
    return data


def load_config(config_path: Path) -> tuple[int, int, dict[str, int]]:
    if config_path.is_symlink():
        raise ValueError(f"config must not be a symlink: {config_path}")
    text = config_path.read_text(encoding="utf-8")
    parsed = tomllib.loads(text) if tomllib is not None else _parse_simple_toml(text)
    if not isinstance(parsed, dict):
        raise ValueError("loc-ratchet.toml root must be a table")
    unknown_top = set(parsed.keys()) - {"default_max_lines", "default_test_max_lines", "ratchet"}
    if unknown_top:
        raise ValueError(f"unexpected top-level keys in {config_path.name}: {sorted(unknown_top)}")

    default_max = parsed.get("default_max_lines", 1000)
    default_test_max = parsed.get("default_test_max_lines", 1200)
    if type(default_max) is not int or default_max <= 0:
        raise ValueError(f"default_max_lines must be a positive integer, got {default_max!r}")
    if type(default_test_max) is not int or default_test_max <= 0:
        raise ValueError(f"default_test_max_lines must be a positive integer, got {default_test_max!r}")

    raw_ratchet = parsed.get("ratchet", {})
    if not isinstance(raw_ratchet, dict):
        raise ValueError("[ratchet] must be a table of path = max_lines")
    ratchet: dict[str, int] = {}
    for rel, cap in raw_ratchet.items():
        if not isinstance(rel, str) or not rel or rel.startswith("/") or "\\" in rel:
            raise ValueError(f"unsafe ratchet path: {rel!r}")
        if any(part in ("", ".", "..") for part in rel.split("/")):
            raise ValueError(f"unsafe ratchet path traversal: {rel!r}")
        if type(cap) is not int or cap <= 0:
            raise ValueError(f"ratchet cap for {rel!r} must be a positive integer, got {cap!r}")
        ratchet[rel] = cap
    return default_max, default_test_max, ratchet


def is_test_rs_path(rel_posix: str) -> bool:
    wrapped = f"/{rel_posix}"
    return (
        "/tests/" in wrapped
        or wrapped.endswith("/tests.rs")
        or wrapped.endswith("_tests.rs")
    )


def check_loc_ratchet(
    repo_root: Path,
    config_path: Path,
    *,
    hint_margin: int = DEFAULT_HINT_MARGIN,
) -> tuple[list[str], list[str], int]:
    """Return `(errors, hints, files_checked)` for all Rust sources under `repo_root/rust`."""
    errors: list[str] = []
    hints: list[str] = []
    default_max, default_test_max, ratchet = load_config(config_path)

    rust_root = repo_root / "rust"
    if rust_root.is_symlink():
        return [f"rust root must not be a symlink: {rust_root}"], hints, 0
    if not rust_root.is_dir():
        return [f"missing rust directory: {rust_root}"], hints, 0

    seen_files: set[str] = set()
    files_checked = 0
    for dirpath, dirnames, filenames in os.walk(rust_root, followlinks=False):
        cur_dir = Path(dirpath)
        kept_dirs: list[str] = []
        for d in sorted(dirnames):
            sub = cur_dir / d
            if d in (".git", "target"):
                continue
            if sub.is_symlink():
                rel_dir = sub.relative_to(repo_root).as_posix()
                errors.append(f"{rel_dir}: symlink directory forbidden under rust/")
                continue
            kept_dirs.append(d)
        dirnames[:] = kept_dirs

        for fname in sorted(filenames):
            if not fname.endswith(".rs"):
                continue
            fpath = cur_dir / fname
            rel = fpath.relative_to(repo_root).as_posix()
            if fpath.is_symlink():
                errors.append(f"{rel}: symlink Rust file forbidden")
                continue
            seen_files.add(rel)
            files_checked += 1
            lines = len(fpath.read_text(encoding="utf-8").splitlines())
            default_cap = default_test_max if is_test_rs_path(rel) else default_max

            if rel in ratchet:
                cap = ratchet[rel]
                if cap <= default_cap:
                    errors.append(
                        f"{rel}: redundant ratchet entry cap={cap} <= default cap {default_cap}; remove from {config_path.name}"
                    )
                if lines > cap:
                    errors.append(
                        f"{rel}: {lines} lines exceeds frozen ratchet cap {cap} (+{lines - cap})"
                    )
                elif lines < cap - hint_margin:
                    hints.append(
                        f"HINT: {rel} shrunk to {lines} lines (ratchet cap={cap}); lower its cap in {config_path.name}"
                    )
            elif lines > default_cap:
                kind = "test" if is_test_rs_path(rel) else "src"
                errors.append(
                    f"{rel}: {lines} lines exceeds default {kind} cap {default_cap} (+{lines - default_cap})"
                )

    for rel in sorted(ratchet.keys()):
        if rel not in seen_files:
            errors.append(f"{rel}: stale ratchet entry in {config_path.name} (file does not exist)")

    return errors, hints, files_checked


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Enforce ProofMesh-Bench-725 Rust LOC ratchet")
    parser.add_argument("--repo-root", type=Path, default=REPO_ROOT)
    parser.add_argument("--config", type=Path, default=None)
    parser.add_argument("--hint-margin", type=int, default=DEFAULT_HINT_MARGIN)
    args = parser.parse_args(argv)

    config_path = args.config if args.config is not None else args.repo_root / "loc-ratchet.toml"
    try:
        errors, hints, files_checked = check_loc_ratchet(
            args.repo_root,
            config_path,
            hint_margin=args.hint_margin,
        )
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        print(f"LOC RATCHET CONFIG ERROR: {exc}", file=sys.stderr)
        return 1

    for hint in hints:
        print(hint, file=sys.stderr)
    if errors:
        print("LOC RATCHET FAILED:", file=sys.stderr)
        for err in errors:
            print(f"  - {err}", file=sys.stderr)
        return 1
    print(f"OK loc ratchet passed ({files_checked} Rust files checked)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
