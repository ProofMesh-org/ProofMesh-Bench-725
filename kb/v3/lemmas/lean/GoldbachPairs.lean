import Std

namespace Parity725.Goldbach

def Prime (p : Nat) : Prop :=
  2 ≤ p ∧ ∀ d, d ∣ p → d = 1 ∨ d = p

def primeB (p : Nat) : Bool :=
  decide (2 ≤ p) && (List.range (p+1)).all fun d =>
    decide (d ∣ p → d = 1 ∨ d = p)

private theorem primeB_iff (p : Nat) : primeB p = true ↔ Prime p := by
  simp only [primeB, Prime, Bool.and_eq_true, List.all_eq_true,
    List.mem_range, decide_eq_true_eq]
  constructor
  · rintro ⟨h, tests⟩
    refine ⟨h, fun d hd => tests d ?_ hd⟩
    exact Nat.lt_succ_of_le (Nat.le_of_dvd (by omega) hd)
  · rintro ⟨h, tests⟩
    exact ⟨h, fun d _ => tests d⟩

/-- Both orders count, with just one occurrence on the diagonal. -/
def ordered (N : Nat) : Nat :=
  (List.range (N+1)).countP fun p => primeB p && primeB (N-p)

private theorem even_prime (p : Nat) (hp : Prime p) (h : p % 2 = 0) : p = 2 := by
  have hdiv := hp.2 2 (Nat.dvd_of_mod_eq_zero h)
  omega

/-- Above the exceptional target four, one may restrict to odd p ≤ q. -/
theorem ordered_pos_iff (N : Nat) (large : 4 < N) (even : N % 2 = 0) :
    0 < ordered N ↔ ∃ p q, Prime p ∧ Prime q ∧ p + q = N ∧
      p ≤ q ∧ p % 2 = 1 ∧ q % 2 = 1 := by
  simp only [ordered, List.countP_pos_iff, List.mem_range,
    Bool.and_eq_true, primeB_iff]
  constructor
  · rintro ⟨p, hpN, hp, hq⟩
    have ep := even_prime p hp
    have eq := even_prime (N-p) hq
    by_cases h : p ≤ N-p
    · exact ⟨p, N-p, hp, hq, by omega, h, by omega, by omega⟩
    · exact ⟨N-p, p, hq, hp, by omega, by omega, by omega, by omega⟩
  · rintro ⟨p, q, hp, hq, he, _⟩
    exact ⟨p, by omega, hp, by rwa [show N-p = q by omega]⟩

end Parity725.Goldbach
