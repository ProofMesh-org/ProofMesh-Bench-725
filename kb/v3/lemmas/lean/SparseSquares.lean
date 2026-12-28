import Std

namespace Parity725.Squares

/-- Index even targets by 2n for n ≥ 1. -/
def bad (n : Nat) : Bool := decide (n.sqrt * n.sqrt = n)

def exceptions (n : Nat) : Nat :=
  ((List.range n).map Nat.succ).countP bad

private theorem unique_root (n a : Nat) (lo : a * a ≤ n)
    (hi : n < (a+1) * (a+1)) : n.sqrt = a := by
  by_cases h : n.sqrt < a
  · have := Nat.mul_self_le_mul_self (Nat.succ_le_of_lt h)
    exact False.elim (Nat.not_le_of_lt (Nat.lt_succ_sqrt n) (Nat.le_trans this lo))
  by_cases h' : a < n.sqrt
  · have := Nat.mul_self_le_mul_self (Nat.succ_le_of_lt h')
    exact False.elim (Nat.not_le_of_lt hi (Nat.le_trans this (Nat.sqrt_le n)))
  omega

private theorem exact_count (n : Nat) : exceptions n = n.sqrt := by
  induction n with
  | zero => decide
  | succ n ih =>
    have lo := Nat.sqrt_le n
    have hi : n < (n.sqrt+1) * (n.sqrt+1) := Nat.lt_succ_sqrt n
    rw [exceptions, List.range_succ, List.map_append, List.countP_append,
      ← exceptions, ih]
    by_cases h : n+1 = (n.sqrt+1) * (n.sqrt+1)
    · have hs := unique_root (n+1) (n.sqrt+1) (by omega)
        (by rw [h]; exact Nat.mul_self_lt_mul_self (Nat.lt_succ_self _))
      simp [bad, hs, ← h]
    · have hs := unique_root (n+1) n.sqrt (by omega) (by omega)
      have hn : n.sqrt * n.sqrt ≠ n+1 := by omega
      simp [bad, hs, hn]

/-- Density zero with an explicit threshold, yet unbounded exceptional indices. -/
theorem square_exceptions :
    (∀ n, exceptions n = n.sqrt) ∧
    (∀ Q n : Nat, Q * Q ≤ n → Q * exceptions n ≤ n) ∧
    (∀ B : Nat, ∃ n > B, bad n = true) := by
  refine ⟨exact_count, ?_, ?_⟩
  · intro Q n h
    have hQ : Q ≤ n.sqrt := by
      apply Nat.le_of_not_lt
      intro h'
      have := Nat.mul_self_le_mul_self (Nat.succ_le_of_lt h')
      exact Nat.not_le_of_lt (Nat.lt_succ_sqrt n) (Nat.le_trans this h)
    rw [exact_count]
    exact Nat.le_trans (Nat.mul_le_mul_right _ hQ) (Nat.sqrt_le _)
  · intro B
    let a := B+1
    have ha := Nat.mul_le_mul_left a (show 1 ≤ a by omega)
    refine ⟨a * a, by rw [Nat.mul_one] at ha; omega, ?_⟩
    have hs := unique_root (a*a) a (Nat.le_refl _)
      (Nat.mul_self_lt_mul_self (Nat.lt_succ_self _))
    simp [bad, hs]

end Parity725.Squares
