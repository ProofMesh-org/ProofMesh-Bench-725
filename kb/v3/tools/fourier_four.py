"""Evaluate the four Fourier modes exactly in Gaussian integer coordinates."""

import argparse
import json

ROOTS = ((1, 0), (0, 1), (-1, 0), (0, -1))


def transform(weights, k):
    return tuple(sum(w * ROOTS[j * k % 4][i] for j, w in enumerate(weights))
                 for i in range(2))


def inspect(weights):
    if len(weights) != 4:
        raise ValueError("need four coefficients")
    modes = [transform(weights, k) for k in range(4)]
    energies = [x*x + y*y for x, y in modes]
    # Real part of the zero-target convolution. Imaginary parts cancel on ±k.
    real = [x*x - y*y for x, y in modes]
    if sum(energies) != 4 * sum(w*w for w in weights):
        raise ArithmeticError("Parseval failed")
    if sum(real) != 4 * sum(w * weights[-j] for j, w in enumerate(weights)):
        raise ArithmeticError("cyclic convolution failed")
    return {"weights": weights, "modes": modes, "energy_13": energies[1] + energies[3],
            "coefficient_13": real[1] + real[3], "energy": sum(energies)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--weights", type=int, nargs=4, action="append")
    args = parser.parse_args()
    examples = args.weights or [[5, 3, 0, 3], [3, 4, 0, 0], [0, 5, 0, 0]]
    print(json.dumps([inspect(w) for w in examples], sort_keys=True))


if __name__ == "__main__":
    main()
