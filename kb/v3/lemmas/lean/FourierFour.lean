import Std

namespace Parity725.Fourier

def sq (a : Int) := a * a

private theorem nonneg (a : Int) : 0 ≤ sq a := by
  by_cases h : 0 ≤ a
  · exact Int.mul_nonneg h h
  · exact Int.mul_nonneg_of_nonpos_of_nonpos (by omega) (by omega)

/-- Unnormalized Fourier transform on Z/4. The middle frequency is real,
and frequencies 1 and 3 are conjugate Gaussian integers. -/
def energy13 (a b c d : Int) := 2 * (sq (a-c) + sq (b-d))
def coeff13 (a b c d : Int) := 2 * (sq (a-c) - sq (b-d))

/-- Full Parseval, cyclic convolution at zero, then the estimate obtained
by discarding the phase on {1,3}. Equality is attainable even off frequency 0. -/
theorem parseval_four (a b c d : Int) :
    sq (a+b+c+d) + sq (a-b+c-d) + energy13 a b c d =
      4 * (sq a + sq b + sq c + sq d) ∧
    sq (a+b+c+d) + sq (a-b+c-d) + coeff13 a b c d =
      4 * (sq a + 2*b*d + sq c) ∧
    -energy13 a b c d ≤ coeff13 a b c d ∧
    coeff13 a b c d ≤ energy13 a b c d ∧
    (b = d → coeff13 a b c d = energy13 a b c d) := by
  refine ⟨?_, ?_, ?_⟩
  · unfold energy13 sq
    grind
  · unfold coeff13 sq
    grind
  · have hx := nonneg (a-c)
    have hy := nonneg (b-d)
    unfold energy13 coeff13
    refine ⟨by omega, by omega, ?_⟩
    rintro rfl
    simp [sq]

end Parity725.Fourier
