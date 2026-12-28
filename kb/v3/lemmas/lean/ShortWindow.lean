import Std

namespace Parity725.Window

def mass (pairs : List (Nat × Nat)) : Nat :=
  (pairs.map fun p => p.1 * p.2).sum

private theorem envelope (pairs : List (Nat × Nat)) (L : Nat)
    (cap : ∀ p ∈ pairs, p.1 ≤ L ∧ p.2 ≤ L) :
    mass pairs ≤ pairs.length * (L * L) := by
  induction pairs with
  | nil => simp [mass]
  | cons p ps ih =>
    have hp := cap p (by simp)
    have ht := ih (fun q h => cap q (by simp [h]))
    have hm := Nat.mul_le_mul hp.1 hp.2
    simp only [mass, List.map_cons, List.sum_cons, List.length_cons, Nat.succ_mul] at *
    omega

/-- A quantitative smallness certificate with an arbitrary requested factor Q. -/
theorem window_bound (pairs : List (Nat × Nat)) (N L Q : Nat)
    (length : pairs.length ≤ N.sqrt)
    (cap : ∀ p ∈ pairs, p.1 ≤ L ∧ p.2 ≤ L) :
    mass pairs ≤ N.sqrt * (L * L) ∧
      (Q * (L * L) ≤ N.sqrt → Q * mass pairs ≤ N) := by
  have h := Nat.le_trans (envelope pairs L cap) (Nat.mul_le_mul_right _ length)
  refine ⟨h, fun hQ => ?_⟩
  calc
    Q * mass pairs ≤ Q * (N.sqrt * (L * L)) := Nat.mul_le_mul_left _ h
    _ = N.sqrt * (Q * (L * L)) := by rw [← Nat.mul_assoc, Nat.mul_comm Q, Nat.mul_assoc]
    _ ≤ N.sqrt * N.sqrt := Nat.mul_le_mul_left _ hQ
    _ ≤ N := Nat.sqrt_le N

end Parity725.Window
