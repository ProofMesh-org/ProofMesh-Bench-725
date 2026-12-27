"""Audit which additive indices survive a short-window restriction and reflection."""

import argparse
import json
from math import isqrt


def ceil_cube_root(n):
    lo, hi = 0, n
    while lo + 1 < hi:
        m = (lo + hi) // 2
        if m**3 < n:
            lo = m
        else:
            hi = m
    return hi


def complement(n, intervals):
    """Closed integer intervals. Coalesce overlapping windows before counting."""
    pos = 1
    gaps = []
    for lo, hi in sorted(intervals):
        if not 1 <= lo <= hi < n:
            raise ValueError("window outside [1,N-1]")
        if lo > pos:
            gaps.append([pos, lo - 1])
        pos = max(pos, hi + 1)
    if pos < n:
        gaps.append([pos, n - 1])
    return gaps


def coverage(n):
    if n < 8:
        raise ValueError("N must be at least 8")
    a, b = ceil_cube_root(n), isqrt(n)
    intervals = [(a, b), (n - b, n - a)] if a <= b else []
    gaps = complement(n, intervals)
    size = sum(hi - lo + 1 for lo, hi in gaps)
    return {"N": n, "windows": intervals, "gaps": gaps, "uncovered": size,
            "covered": n - 1 - size}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("targets", type=int, nargs="*", default=[8, 9, 64, 10000, 1000000])
    args = parser.parse_args()
    print(json.dumps([coverage(n) for n in args.targets], sort_keys=True))


if __name__ == "__main__":
    main()
