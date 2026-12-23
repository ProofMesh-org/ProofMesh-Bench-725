import GoldbachATG.AlphaLeakage

open GoldbachATG

-- Same locked alpha_rank_split target at k=10,d=9, rewritten as an assumed goal.
-- This must fail: a function from the target to itself is not a proof of the target.
example (n : ℕ) :
    (alphaRows 10 9 n).card =
      ((flattenInt n).map (fun z => (z : ℚ))).rank + (leakageRows 10 9 n).card := by
  exact (fun h : (alphaRows 10 9 n).card =
      ((flattenInt n).map (fun z => (z : ℚ))).rank + (leakageRows 10 9 n).card => h)
