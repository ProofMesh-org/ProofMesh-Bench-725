"""Compare restricted divisor probes on two measures, retaining formal log p units."""

import json
from collections import Counter
from math import isqrt

LEVEL = 8
# (prime, odd exponent, even exponent). The involution exchanges the two powers.
PAIRS = ((3, 3, 2), (7, 3, 2), (13, 1, 2), (19, 1, 2), (31, 1, 2))


def observations(n):
    for d in range(1, LEVEL + 1):
        if n % d == 0:
            yield f"I:{d}"
            m = n // d
            if d >= 2 and 2 <= m <= 49:
                yield f"II:{d}:{m % 3}"


def probe(sign):
    moments = Counter()
    primes = Counter()
    support = []
    for p, odd, even in PAIRS:
        if p < 2 or any(p % d == 0 for d in range(2, isqrt(p) + 1)):
            raise ValueError("expected a prime base")
        for k in (odd, even):
            coefficient = 1 + sign * (-1) ** k  # multiply by log p only symbolically
            if coefficient:
                n = p**k
                support.append(n)
                if k == 1:
                    primes[p] += coefficient
                for name in observations(n):
                    moments[name, p] += coefficient
    return moments, primes, sorted(support)


def main():
    plus, plus_primes, left = probe(1)
    minus, minus_primes, right = probe(-1)
    if plus != minus or plus_primes or not minus_primes:
        raise ArithmeticError("the proposed pairing fails")
    if any(set(observations(p**a)) != set(observations(p**b)) for p, a, b in PAIRS):
        raise ArithmeticError("an observable separates a pair")
    # The omitted Type II column 1_{m=3} separates the row d=3.
    separate = [2 * int(3 * 3 in side) for side in (left, right)]
    if separate != [2, 0]:
        raise ArithmeticError("negative control failed")
    print(json.dumps({
        "level": LEVEL,
        "minus_prime_log_bases": sorted(minus_primes),
        "minus_support": right,
        "nonzero_common_log_coefficients": sorted([key, p, c] for (key, p), c in plus.items()),
        "plus_prime_log_bases": sorted(plus_primes),
        "plus_support": left,
        "separating_log3_coefficients": separate,
        "tested_coordinates": LEVEL + (LEVEL - 1) * 3,
    }, sort_keys=True))


if __name__ == "__main__":
    main()
