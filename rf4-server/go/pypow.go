package main

import (
	"math"
	"math/big"
)

// pyPow is x**y for positive finite x, rounded once from a 160-bit
// evaluation of exp(y*ln x). The C library pow behind Python's ** is
// correctly rounded in practice; math.Pow may differ in the last bit, which
// would change stored fish lengths.
func pyPow(x, y float64) float64 {
	if !(x > 0) || math.IsInf(x, 0) || math.IsNaN(y) || math.IsInf(y, 0) {
		return math.Pow(x, y)
	}
	const prec = 160
	v := new(big.Float).SetPrec(prec).Mul(bigLog(x, prec), new(big.Float).SetPrec(prec).SetFloat64(y))
	f, _ := bigExp(v, prec).Float64()
	return f
}

// bigLog: ln x = e*ln2 + 2*atanh((m-1)/(m+1)) with m in [1/sqrt2, sqrt2).
func bigLog(x float64, prec uint) *big.Float {
	frac, exp := math.Frexp(x)
	if frac < math.Sqrt2/2 {
		frac *= 2
		exp--
	}
	m := new(big.Float).SetPrec(prec).SetFloat64(frac)
	one := new(big.Float).SetPrec(prec).SetInt64(1)
	s := new(big.Float).SetPrec(prec).Quo(new(big.Float).SetPrec(prec).Sub(m, one), new(big.Float).SetPrec(prec).Add(m, one))
	sum := atanhSeries(s, prec)
	sum.Mul(sum, new(big.Float).SetPrec(prec).SetInt64(2))
	ln2 := atanhSeries(new(big.Float).SetPrec(prec).Quo(one, new(big.Float).SetPrec(prec).SetInt64(3)), prec)
	ln2.Mul(ln2, new(big.Float).SetPrec(prec).SetInt64(2))
	return sum.Add(sum, ln2.Mul(ln2, new(big.Float).SetPrec(prec).SetInt64(int64(exp))))
}

func atanhSeries(s *big.Float, prec uint) *big.Float {
	sum := new(big.Float).SetPrec(prec).Set(s)
	s2 := new(big.Float).SetPrec(prec).Mul(s, s)
	term := new(big.Float).SetPrec(prec).Set(s)
	eps := new(big.Float).SetPrec(prec).SetMantExp(big.NewFloat(1), -int(prec))
	for k := int64(3); ; k += 2 {
		term.Mul(term, s2)
		add := new(big.Float).SetPrec(prec).Quo(term, new(big.Float).SetPrec(prec).SetInt64(k))
		if new(big.Float).Abs(add).Cmp(eps) < 0 {
			return sum
		}
		sum.Add(sum, add)
	}
}

// bigExp: exp v = 2^n * exp(r), with the Taylor series for |r| <= ln2/2.
func bigExp(v *big.Float, prec uint) *big.Float {
	one := new(big.Float).SetPrec(prec).SetInt64(1)
	ln2 := atanhSeries(new(big.Float).SetPrec(prec).Quo(one, new(big.Float).SetPrec(prec).SetInt64(3)), prec)
	ln2.Mul(ln2, new(big.Float).SetPrec(prec).SetInt64(2))
	q, _ := new(big.Float).SetPrec(prec).Quo(v, ln2).Float64()
	n := int64(math.Round(q))
	r := new(big.Float).SetPrec(prec).Sub(v, new(big.Float).SetPrec(prec).Mul(ln2, new(big.Float).SetPrec(prec).SetInt64(n)))
	sum := new(big.Float).SetPrec(prec).SetInt64(1)
	term := new(big.Float).SetPrec(prec).SetInt64(1)
	eps := new(big.Float).SetPrec(prec).SetMantExp(big.NewFloat(1), -int(prec))
	for k := int64(1); k < 200; k++ {
		term.Mul(term, r)
		term.Quo(term, new(big.Float).SetPrec(prec).SetInt64(k))
		if new(big.Float).Abs(term).Cmp(eps) < 0 {
			break
		}
		sum.Add(sum, term)
	}
	return sum.SetMantExp(sum, int(n))
}
