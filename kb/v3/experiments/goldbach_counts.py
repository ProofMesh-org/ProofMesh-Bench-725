"""Ordered binary prime counts and a truncated Hardy–Littlewood prediction."""

import json
from decimal import Decimal, localcontext
from math import isqrt

LIMIT = 20000
SAMPLE = (4, 10, 30, 100, 210, 1000, 2310, 10000, LIMIT)


def sieve(limit):
    flags = bytearray([1]) * (limit + 1)
    flags[0:2] = bytes(2)
    for p in range(2, isqrt(limit) + 1):
        if flags[p]:
            flags[p*p::p] = bytes((limit - p*p) // p + 1)
    return flags, [p for p in range(limit + 1) if flags[p]]


def ordered(n, flags, primes):
    count = 0
    for p in primes:
        if 2 * p > n:
            break
        count += flags[n - p]
    return 2 * count - flags[n // 2]


def main():
    flags, primes = sieve(LIMIT)
    with localcontext() as ctx:
        ctx.prec = 36
        c2 = Decimal(1)
        for p in primes[1:]:
            c2 *= 1 - Decimal(1) / (p - 1)**2
        sample = []
        total = missing = 0
        for n in range(4, LIMIT + 1, 2):
            r = ordered(n, flags, primes)
            total += r
            missing += int(r == 0)
            if n not in SAMPLE:
                continue
            correction = Decimal(1)
            for p in primes[1:]:
                if n % p == 0:
                    correction *= Decimal(p - 1) / (p - 2)
            expected = 2 * c2 * correction * n / Decimal(n).ln()**2
            sample.append({"N": n, "R": r, "prediction": f"{expected:.6f}",
                           "ratio": f"{r / expected:.6f}"})
        print(json.dumps({"cutoff": LIMIT, "C2_truncated": f"{c2:.12f}",
                          "even_targets": LIMIT // 2 - 1, "missing": missing,
                          "ordered_total": total, "sample": sample}, sort_keys=True))


if __name__ == "__main__":
    main()
