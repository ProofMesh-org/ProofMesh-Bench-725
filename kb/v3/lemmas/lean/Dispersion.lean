import Std

namespace Parity725.Dispersion

abbrev Rows := List (Int × Int)
def xx (r : Rows) := (r.map fun p => p.1 * p.1).sum
def yy (r : Rows) := (r.map fun p => p.2 * p.2).sum
def xy (r : Rows) := (r.map fun p => p.1 * p.2).sum

def wedge (p q : Int × Int) := p.1 * q.2 - p.2 * q.1
def rowLoss (p : Int × Int) (r : Rows) :=
  (r.map fun q => wedge p q * wedge p q).sum

/-- Each unordered pair of distinct row indices occurs once. -/
def loss : Rows → Int
  | [] => 0
  | p :: r => rowLoss p r + loss r

private theorem row_identity (p : Int × Int) (r : Rows) :
    rowLoss p r = p.1 * p.1 * yy r - 2 * p.1 * p.2 * xy r + p.2 * p.2 * xx r ∧
    0 ≤ rowLoss p r := by
  induction r with
  | nil => simp [rowLoss, xx, yy, xy]
  | cons q r ih =>
    have hsq : 0 ≤ wedge p q * wedge p q := by
      by_cases h : 0 ≤ wedge p q
      · exact Int.mul_nonneg h h
      · exact Int.mul_nonneg_of_nonpos_of_nonpos (by omega) (by omega)
    rw [show rowLoss p (q :: r) = wedge p q * wedge p q + rowLoss p r by simp [rowLoss]]
    refine ⟨?_, Int.add_nonneg hsq ih.2⟩
    rw [ih.1]
    simp only [xx, yy, xy, List.map_cons, List.sum_cons, wedge]
    grind

/-- Lagrange's identity retains the exact cost of Cauchy–Schwarz. -/
theorem dispersion_bound (r : Rows) :
    xx r * yy r - xy r * xy r = loss r ∧ xy r * xy r ≤ xx r * yy r := by
  suffices h : xx r * yy r - xy r * xy r = loss r ∧ 0 ≤ loss r from
    ⟨h.1, Int.sub_nonneg.mp (h.1.symm ▸ h.2)⟩
  induction r with
  | nil => simp [xx, yy, xy, loss]
  | cons p r ih =>
    have hr := row_identity p r
    rw [loss]
    refine ⟨?_, Int.add_nonneg hr.2 ih.2⟩
    rw [hr.1, ← ih.1]
    simp only [xx, yy, xy, List.map_cons, List.sum_cons]
    grind

end Parity725.Dispersion
