package main

import "math"

// sameFishWeight compares a pushed fish's physical mass with the hooked
// weight the client reports in 14/8.
func sameFishWeight(f *biteFish, kg, ratio, floor float64) bool {
	if f == nil || f.PhysicalG <= 0 || !(kg > 0) {
		return false
	}
	w := float64(f.PhysicalG) / 1000
	return math.Abs(w-kg) <= max(floor, ratio*w)
}

// matchLandedFish identifies the hooked fish by the last snapshot weight:
// first a 0.2%/1 g match, then 10%/20 g, unique among the pushed history
// (accepted first). Ambiguity falls back to the accepted fish.
func matchLandedFish(accepted *biteFish, history []*biteFish, kg float64) *biteFish {
	var pool []*biteFish
	for _, f := range history {
		if f != nil {
			pool = append(pool, f)
		}
	}
	if accepted != nil {
		found := false
		for _, f := range pool {
			found = found || f == accepted
		}
		if !found {
			pool = append([]*biteFish{accepted}, pool...)
		}
	}
	for _, tol := range [][2]float64{{0.002, 0.001}, {0.1, 0.02}} {
		candidates := map[string]*biteFish{}
		for _, f := range pool {
			if sameFishWeight(f, kg, tol[0], tol[1]) {
				candidates[string(f.GUID)] = f
			}
		}
		if len(candidates) == 1 {
			for _, f := range candidates {
				return f
			}
		}
		if len(candidates) > 1 {
			break
		}
	}
	return accepted
}
