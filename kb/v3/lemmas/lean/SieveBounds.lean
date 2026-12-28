import Std

namespace Parity725.Sieve

/-- Enumerate subset sizes, with multiplicity, of r distinct local obstructions. -/
def sizes : Nat → List Nat
  | 0 => [0]
  | r + 1 => sizes r ++ (sizes r).map Nat.succ

def alternating (ks : List Nat) : Int := (ks.map fun k => (-1 : Int) ^ k).sum
def free (r : Nat) : Int := if r = 0 then 1 else 0

private theorem negate (ks : List Nat) :
    alternating (ks.map Nat.succ) = -alternating ks := by
  induction ks with
  | nil => decide
  | cons k ks ih =>
    simp only [alternating, List.map_cons, List.sum_cons, Int.pow_succ,
      Int.mul_neg, Int.mul_one] at *
    omega

private theorem exact_sign (r : Nat) : alternating (sizes r) = free r := by
  cases r with
  | zero => decide
  | succ r =>
    have h := negate (sizes r)
    simp only [sizes, alternating, List.map_append, List.sum_append] at *
    rw [h]
    simp [free]
    omega

/-- Number of unordered pairs among r obstructions. -/
def pairs : Nat → Nat
  | 0 => 0
  | r + 1 => pairs r + r

def lower (r : Nat) : Int := 1 - (r : Int)
def upper (r : Nat) : Int := lower r + pairs r

private theorem pointwise (r : Nat) : lower r ≤ free r ∧ free r ≤ upper r := by
  cases r with
  | zero => decide
  | succ r =>
    simp only [lower, upper, pairs, free, Nat.succ_ne_zero, ite_false]
    omega

/-- Each row records a nonnegative multiplicity and its number of forbidden primes. -/
def total (w : Nat → Int) (rows : List (Nat × Nat)) : Int :=
  (rows.map fun p => (p.1 : Int) * w p.2).sum

/-- The full subset sum and the two Bonferroni truncations, with row weights. -/
theorem weighted_sieve (rows : List (Nat × Nat)) :
    total (fun r => alternating (sizes r)) rows = total free rows ∧
    total lower rows ≤ total free rows ∧ total free rows ≤ total upper rows := by
  refine ⟨by simp [exact_sign], ?_⟩
  induction rows with
  | nil => simp [total]
  | cons p rows ih =>
    have h := pointwise p.2
    have hw : (0 : Int) ≤ p.1 := by omega
    simp only [total, List.map_cons, List.sum_cons] at *
    exact ⟨Int.add_le_add (Int.mul_le_mul_of_nonneg_left h.1 hw) ih.1,
      Int.add_le_add (Int.mul_le_mul_of_nonneg_left h.2 hw) ih.2⟩

end Parity725.Sieve
