package main

import (
	"bytes"
	"encoding/json"
	"math"
	"math/big"
	"sort"
	"strconv"
	"strings"
)

// pyDec is Python's decimal.Decimal for the exact values the XP breakdown
// prints: a coefficient and an exponent, so "5.0" and "5" stay distinct.
type pyDec struct {
	coef *big.Int
	exp  int
}

func pyDecInt(v int64) pyDec { return pyDec{big.NewInt(v), 0} }

// pyDecJSON mirrors Decimal(str(value)) for a JSON number: integers keep
// their digits, floats go through Python's shortest repr first.
func pyDecJSON(n json.Number) (pyDec, bool) {
	s := string(n)
	if !strings.ContainsAny(s, ".eE") {
		v, ok := new(big.Int).SetString(s, 10)
		return pyDec{v, 0}, ok
	}
	f, err := strconv.ParseFloat(s, 64)
	if err != nil || math.IsInf(f, 0) || math.IsNaN(f) {
		return pyDec{}, false
	}
	return pyDecString(pyRepr(f))
}

func pyDecString(s string) (pyDec, bool) {
	exp := 0
	if i := strings.IndexAny(s, "eE"); i >= 0 {
		e, err := strconv.Atoi(s[i+1:])
		if err != nil {
			return pyDec{}, false
		}
		exp, s = e, s[:i]
	}
	if i := strings.IndexByte(s, '.'); i >= 0 {
		exp -= len(s) - i - 1
		s = s[:i] + s[i+1:]
	}
	v, ok := new(big.Int).SetString(s, 10)
	return pyDec{v, exp}, ok
}

func (d pyDec) mul(o pyDec) pyDec { return pyDec{new(big.Int).Mul(d.coef, o.coef), d.exp + o.exp} }

func (d pyDec) rat() *big.Rat {
	r := new(big.Rat).SetInt(d.coef)
	if d.exp > 0 {
		r.Mul(r, new(big.Rat).SetInt(new(big.Int).Exp(big.NewInt(10), big.NewInt(int64(d.exp)), nil)))
	} else if d.exp < 0 {
		r.Quo(r, new(big.Rat).SetInt(new(big.Int).Exp(big.NewInt(10), big.NewInt(int64(-d.exp)), nil)))
	}
	return r
}

// divExact is an exact Decimal division whose ideal exponent is 0: trailing
// zeros are removed but never past the units digit (2000/1000 = 2, 217/1000 = 0.217).
func pyDivInt(a, b int64) pyDec {
	r := big.NewRat(a, b)
	exp := 0
	ten := big.NewRat(10, 1)
	for !r.IsInt() {
		r.Mul(r, ten)
		exp--
	}
	coef := new(big.Int).Set(r.Num())
	ten10, rem := big.NewInt(10), new(big.Int)
	for exp < 0 {
		q, m := new(big.Int).QuoRem(coef, ten10, rem)
		if m.Sign() != 0 {
			break
		}
		coef, exp = q, exp+1
	}
	return pyDec{coef, exp}
}

// String is Decimal.__str__ (to-scientific-string).
func (d pyDec) String() string {
	digits := new(big.Int).Abs(d.coef).String()
	sign := ""
	if d.coef.Sign() < 0 {
		sign = "-"
	}
	adjusted := d.exp + len(digits) - 1
	if d.exp <= 0 && adjusted >= -6 {
		if d.exp == 0 {
			return sign + digits
		}
		point := len(digits) + d.exp
		if point > 0 {
			return sign + digits[:point] + "." + digits[point:]
		}
		return sign + "0." + strings.Repeat("0", -point) + digits
	}
	s := digits[:1]
	if len(digits) > 1 {
		s += "." + digits[1:]
	}
	e := strconv.Itoa(adjusted)
	if adjusted >= 0 {
		e = "+" + e
	}
	return sign + s + "E" + e
}

func (d pyDec) float() float64 {
	f, _ := d.rat().Float64()
	return f
}

// pyRepr is Python's float repr: shortest round-trip digits, scientific
// below 1e-4 or from 1e16, and always a decimal point or exponent.
func pyRepr(f float64) string {
	if math.IsInf(f, 0) || math.IsNaN(f) {
		return strconv.FormatFloat(f, 'g', -1, 64)
	}
	if f == 0 {
		if math.Signbit(f) {
			return "-0.0"
		}
		return "0.0"
	}
	e := strconv.FormatFloat(f, 'e', -1, 64)
	mant, expText, _ := strings.Cut(e, "e")
	exp, _ := strconv.Atoi(expText)
	sign := ""
	if mant[0] == '-' {
		sign, mant = "-", mant[1:]
	}
	digits := strings.ReplaceAll(mant, ".", "")
	if exp < -4 || exp >= 16 {
		s := digits[:1]
		if len(digits) > 1 {
			s += "." + digits[1:]
		}
		es := strconv.Itoa(exp)
		if exp >= 0 {
			es = "+" + es
		}
		if len(es) == 2 {
			es = es[:1] + "0" + es[1:]
		}
		return sign + s + "e" + es
	}
	if exp >= 0 {
		if len(digits) <= exp+1 {
			return sign + digits + strings.Repeat("0", exp+1-len(digits)) + ".0"
		}
		return sign + digits[:exp+1] + "." + digits[exp+1:]
	}
	return sign + "0." + strings.Repeat("0", -exp-1) + digits
}

// pyFloat marks a value that json.dumps prints with float repr.
type pyFloat float64

// pyJSON writes json.dumps(v, ensure_ascii=False, sort_keys=True).
func pyJSON(v any) string {
	var b bytes.Buffer
	writePyJSON(&b, v)
	return b.String()
}

func writePyJSON(b *bytes.Buffer, v any) {
	switch x := v.(type) {
	case nil:
		b.WriteString("null")
	case bool:
		if x {
			b.WriteString("true")
		} else {
			b.WriteString("false")
		}
	case int:
		b.WriteString(strconv.Itoa(x))
	case int64:
		b.WriteString(strconv.FormatInt(x, 10))
	case pyFloat:
		f := float64(x)
		switch {
		case math.IsNaN(f):
			b.WriteString("NaN")
		case math.IsInf(f, 1):
			b.WriteString("Infinity")
		case math.IsInf(f, -1):
			b.WriteString("-Infinity")
		default:
			b.WriteString(pyRepr(f))
		}
	case string:
		b.WriteByte('"')
		for _, r := range x {
			switch {
			case r == '"':
				b.WriteString(`\"`)
			case r == '\\':
				b.WriteString(`\\`)
			case r == '\n':
				b.WriteString(`\n`)
			case r == '\r':
				b.WriteString(`\r`)
			case r == '\t':
				b.WriteString(`\t`)
			case r == '\b':
				b.WriteString(`\b`)
			case r == '\f':
				b.WriteString(`\f`)
			case r < 0x20:
				b.WriteString(`\u00` + strconv.FormatInt(int64(r)>>4, 16) + strconv.FormatInt(int64(r)&15, 16))
			default:
				b.WriteRune(r)
			}
		}
		b.WriteByte('"')
	case []any:
		b.WriteByte('[')
		for i, e := range x {
			if i > 0 {
				b.WriteString(", ")
			}
			writePyJSON(b, e)
		}
		b.WriteByte(']')
	case map[string]any:
		keys := make([]string, 0, len(x))
		for k := range x {
			keys = append(keys, k)
		}
		sort.Strings(keys)
		b.WriteByte('{')
		for i, k := range keys {
			if i > 0 {
				b.WriteString(", ")
			}
			writePyJSON(b, k)
			b.WriteString(": ")
			writePyJSON(b, x[k])
		}
		b.WriteByte('}')
	default:
		panic("pyJSON: unsupported value")
	}
}
