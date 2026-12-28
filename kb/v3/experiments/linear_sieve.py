"""Outward integer enclosures for the dimension-one linear sieve on 1 < s ≤ 6."""

import json

SCALE = 10**20
MESH = 16384  # intervals per unit step
HARMONIC_TERMS = 200_000


def ceil_div(x, y):
    return -(-x // y)


def twice_exp_gamma(n):
    # H_n - log(n+1) ≤ gamma ≤ H_n - log n. Use interval Taylor terms
    # for exp(H_n) in fixed point. After term 80 the ratio is below 1/2.
    h = sum(SCALE // k for k in range(1, n + 1))
    if h + n > 16 * SCALE:
        raise ValueError("Taylor tail bound requires H_n ≤ 16")
    lo = hi = t_lo = t_hi = SCALE
    for k in range(1, 81):
        t_lo = t_lo * h // (SCALE * k)
        t_hi = ceil_div(t_hi * (h + n), SCALE * k)
        lo += t_lo
        hi += t_hi
    hi += 2 * ceil_div(t_hi * (h + n), SCALE * 81)
    return 2 * lo // (n + 1), ceil_div(2 * hi, n)


def advance(current, delayed, i):
    # Integrate V(t-1)/(t-1) over the mesh cell [i/m,(i+1)/m].
    # The numerator is nonnegative and nondecreasing. Bound it and the
    # denominator separately, so no assumption on their quotient is needed.
    j = i - MESH
    return (current[0] + delayed[j][0] // (j + 1),
            current[1] + ceil_div(delayed[j + 1][1], j))


def grid():
    # U=sF/(2 exp(gamma)), V=sf/(2 exp(gamma)). Only right limits at 1 are used.
    u = [(SCALE, SCALE)] * (2 * MESH + 1)
    v = [(0, 0)] * (2 * MESH + 1)
    for i in range(2 * MESH, 6 * MESH):
        u.append(advance(u[i], v, i))
        v.append(advance(v[i], u, i))
    return u, v


def bounds(pair, constant, index):
    # Both endpoints are in units of 10^-8.
    denominator = SCALE * SCALE * index
    factor = MESH * 10**8
    return [pair[0] * constant[0] * factor // denominator,
            ceil_div(pair[1] * constant[1] * factor, denominator)]


def main():
    u, v = grid()
    c = twice_exp_gamma(HARMONIC_TERMS)
    rows = []
    for twice_s in (3, 4, 5, 6, 8, 10, 12):
        i = MESH * twice_s // 2
        rows.append({"s_times_two": twice_s, "F": bounds(u[i], c, i), "f": bounds(v[i], c, i)})
    if rows[1]["f"] != [0, 0] or rows[2]["f"][0] <= 0:
        raise ArithmeticError("incorrect lower-sieve transition")
    print(json.dumps({"mesh": MESH, "denominator": 10**8, "intervals": rows}, sort_keys=True))


if __name__ == "__main__":
    main()
