import GoldbachATG.AlphaLeakage

open GoldbachATG

theorem consumed_alpha_rank_split (n : ℕ) :
    (alphaRows 10 9 n).card =
      ((flattenInt n).map (fun z => (z : ℚ))).rank + (leakageRows 10 9 n).card :=
  alpha_rank_split 10 9 n

theorem consumed_leakage_factor_bound {n p : ℕ}
    (h : p ∈ leakageRows 10 9 n) :
    ∃ r : ℕ, r.Prime ∧ r ∣ n - p ∧ r ^ 19 ≤ (n - p) ^ 9 := by
  simpa using (leakage_factor_bound (k := 10) (d := 9) h)

#check consumed_alpha_rank_split
#check consumed_leakage_factor_bound
#print axioms consumed_alpha_rank_split
#print axioms consumed_leakage_factor_bound
