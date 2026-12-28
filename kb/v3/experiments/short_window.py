"""Compare one additive ΛΛ window with the full additive convolution."""

import json
from decimal import Decimal, localcontext
from math import isqrt

TARGETS = (64, 1000, 10000, 100000, 1000000)


def prime_power_bases(limit):
    primes = bytearray([1]) * (limit + 1)
    bases = [0] * (limit + 1)
    for p in range(2, limit + 1):
        if not primes[p]:
            continue
        if p * p <= limit:
            primes[p*p::p] = bytes((limit - p*p) // p + 1)
        power = p
        while power <= limit:
            bases[power] = p
            power *= p
    return bases


def measure(n, bases):
    upper = isqrt(n)
    lower = next(k for k in range(1, upper + 1) if k**3 >= n)
    logs = {}

    def weight(p):
        if p not in logs:
            logs[p] = Decimal(p).ln()
        return logs[p]

    short = full = Decimal(0)
    terms = 0
    for k in range(1, n):
        p, q = bases[k], bases[n - k]
        if p and q:
            term = weight(p) * weight(q)
            full += term
            if lower <= k <= upper:
                short += term
                terms += 1
    cap = (upper - lower + 1) * Decimal(n).ln() ** 2
    if not 0 <= short <= min(cap, full):
        raise ArithmeticError("pointwise envelope violated")
    return {"N": n, "interval": [lower, upper], "nonzero_terms": terms,
            "short": f"{short:.6f}", "cap": f"{cap:.6f}", "full": f"{full:.6f}"}


def main():
    with localcontext() as ctx:
        ctx.prec = 32
        bases = prime_power_bases(max(TARGETS))
        print(json.dumps([measure(n, bases) for n in TARGETS], sort_keys=True))


if __name__ == "__main__":
    main()
