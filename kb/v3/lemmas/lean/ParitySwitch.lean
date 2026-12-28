import Std

namespace Parity725.Switch

/-- On a list of prime factors with multiplicity this is the Liouville sign.
On a squarefree list it is also the Möbius sign. -/
def sign (k : Nat) : Int := (-1 : Int) ^ k

private theorem flip (k : Nat) : sign (k+1) = -sign k := by
  simp [sign, Int.pow_succ]

private theorem perm_sum (xs ys : List Int) (h : xs.Perm ys) : xs.sum = ys.sum := by
  induction h with
  | nil => rfl
  | cons _ _ ih => simp only [List.sum_cons, ih]
  | swap => simp only [List.sum_cons]; omega
  | trans _ _ h₁ h₂ => exact h₁.trans h₂

def moment {α : Type} (xs : List α) (w : α → Int) (k : α → Nat) (ε : Int) : Int :=
  (xs.map fun x => w x * (1 + ε * sign (k x))).sum

/-- The permutation may pair consecutive exponents in either order.
The test function is absorbed into w and must be constant on each pair. -/
theorem paired_moments {α : Type} (xs : List α) (σ : α → α)
    (w : α → Int) (k : α → Nat)
    (hperm : (xs.map σ).Perm xs)
    (hw : ∀ x ∈ xs, w (σ x) = w x)
    (hk : ∀ x ∈ xs, k (σ x) = k x + 1 ∨ k x = k (σ x) + 1) :
    moment xs w k 1 = moment xs w k (-1) ∧
    (∀ a : Int, a * (1 + sign 1) = 0) := by
  refine ⟨?_, by simp [sign]⟩
  let g := fun x => w x * (1 + sign (k x))
  have hsum := perm_sum _ _ (hperm.map g)
  rw [List.map_map] at hsum
  simp only [moment, Int.one_mul]
  refine hsum.symm.trans (congrArg List.sum (List.map_congr_left ?_))
  intro x hx
  have hf : sign (k (σ x)) = -sign (k x) := by
    rcases hk x hx with h | h
    · rw [h, flip]
    · rw [h, flip, Int.neg_neg]
  simp [Function.comp, g, hw x hx, hf]

end Parity725.Switch
