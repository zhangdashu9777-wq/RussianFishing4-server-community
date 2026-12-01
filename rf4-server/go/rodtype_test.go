package main

import "testing"

func TestRodTypeMatchesBaseline(t *testing.T) {
	for sid, want := range map[string]int{"spin_10001_S60L": 1, "tele_10012_tl16": 3, "feeder_10048_FD390": 10, "boatr_10213_012": 16} {
		if got, ok := rodType("../data", sid); !ok || got != want {
			t.Fatalf("%s: rod type %d, baseline %d", sid, got, want)
		}
	}
	if _, ok := rodType("../data", "worm_01"); ok {
		t.Fatal("bait treated as a rod")
	}
}
