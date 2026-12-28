import Std

namespace Parity725.Chen

/-- B designates the permitted prime residues. Form products in the same ring. -/
def productB (m : Nat) (B : Nat → Bool) (y : Nat) : Bool :=
  (List.range m).any fun u => B u && (List.range m).any fun v =>
    B v && decide (u*v % m = y)

def count (m t : Nat) (A C : Nat → Bool) : Nat :=
  (List.range m).countP fun x => A x && C ((t + m - x) % m)

def unionB (m : Nat) (B : Nat → Bool) (y : Nat) := B y || productB m B y
def extraB (m : Nat) (B : Nat → Bool) (y : Nat) := !B y && productB m B y

private theorem disjoint_count (xs : List Nat) (P Q R : Nat → Bool) :
    (xs.countP fun x => P x && (Q x || R x)) =
    (xs.countP fun x => P x && Q x) + (xs.countP fun x => P x && (!Q x && R x)) := by
  induction xs with
  | nil => rfl
  | cons x xs ih =>
    simp only [List.countP_cons, ih]
    cases P x <;> cases Q x <;> cases R x <;> simp <;> omega

def three (x : Nat) := decide (x = 3)

/-- Split the enlarged count without double counting. In Z/8 the single allowed
prime class 3 has square 1, so it reaches 4 only through the extra channel. -/
theorem chen_split (m t : Nat) (A B : Nat → Bool) :
    count m t A (unionB m B) = count m t A B + count m t A (extraB m B) ∧
    count 8 4 three three = 0 ∧ count 8 4 three (unionB 8 three) = 1 := by
  refine ⟨?_, by decide⟩
  exact disjoint_count (List.range m) A (fun x => B ((t + m - x) % m))
    (fun x => productB m B ((t + m - x) % m))

end Parity725.Chen
