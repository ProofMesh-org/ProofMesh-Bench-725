"""Phase 3 Front II exact-Fraction differential verification oracles for ProofMesh-Bench-725 (v4.2).

NOTICE (DEC-25 Option B): Modules in `research/front2/` are retained STRICTLY as
pure-Python exact-`Fraction` differential reference oracles for independent
cross-checking against Rust `i128` arithmetic (`SCOREBOARD.md` &
`tests/test_phase3_front2_and_drift.py`). `rust/crates/pm-math-core` is the SOLE
production numerical engine.

Zero-dependency Python modules using exact rational arithmetic where required:
- cegis_barrier: Exact-rational Farkas dual barrier certificate synthesizer & verifier
- dual_rep_tracker: Multi-representation & per-step exponent loss tracker
- tensor_sandbox: Non-Beurling integer arithmetic tensor rigidity sandbox
"""
