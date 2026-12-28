"""Detect collisions in (rad(d), rad(n/d)) and test the coprime repair."""

import argparse
import json
from collections import defaultdict
from math import gcd, isqrt


def factors(n):
    p = 2
    while p * p <= n:
        while n % p == 0:
            yield p
            n //= p
        p += 1
    if n > 1:
        yield n


def profile(n):
    support, sign = 1, 1
    for p in factors(n):
        if support % p:
            support *= p
        sign = -sign
    return support, sign


def collisions(n):
    if n < 1:
        raise ValueError("positive input required")
    small = [d for d in range(1, isqrt(n) + 1) if n % d == 0]
    divisors = sorted(set(small) | {n // d for d in small})
    fibres = defaultdict(list)
    coprime = {}
    for d in divisors:
        m = n // d
        support, sign = profile(d)
        key = (support, profile(m)[0])
        fibres[key].append([d, m, sign])
        if gcd(d, m) == 1:
            if support in coprime:
                raise ArithmeticError("multiple coprime splits with this support")
            coprime[support] = d
    return {"n": n, "coprime_splits": len(coprime), "divisors": len(divisors),
            "collisions": [{"radicals": key, "d_m_sign": rows}
                           for key, rows in sorted(fibres.items()) if len(rows) > 1]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("inputs", type=int, nargs="*", default=[8, 24, 30, 72])
    args = parser.parse_args()
    print(json.dumps([collisions(n) for n in args.inputs], sort_keys=True))


if __name__ == "__main__":
    main()
