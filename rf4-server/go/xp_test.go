package main

import (
	"encoding/json"
	"os"
	"testing"
)

func TestCatchXPMatchesBaseline(t *testing.T) {
	raw, err := os.ReadFile("testdata/xp.json")
	if err != nil {
		t.Fatal(err)
	}
	var ref struct {
		Levels []int64
		Cases  []struct {
			Species, Place, Rod, JSON string
			Grams, XP                 int64
			Premium, Happy            bool
		}
	}
	if err = json.Unmarshal(raw, &ref); err != nil {
		t.Fatal(err)
	}
	rules, err := (&xpData{dir: "../data"}).load()
	if err != nil {
		t.Fatal(err)
	}
	if len(rules.totals) != len(ref.Levels) {
		t.Fatalf("%d levels, baseline %d", len(rules.totals), len(ref.Levels))
	}
	for i, v := range ref.Levels {
		if rules.totals[i] != v {
			t.Fatalf("level %d needs %d XP, baseline %d", i+1, rules.totals[i], v)
		}
	}
	economy, err := (&fishMarket{dir: "../data"}).load()
	if err != nil {
		t.Fatal(err)
	}
	prices, err := readXPPrices("../data")
	if err != nil {
		t.Fatal(err)
	}
	if len(ref.Cases) < 300 {
		t.Fatalf("only %d cases", len(ref.Cases))
	}
	for _, c := range ref.Cases {
		gain, b, err := rules.calculateXP(economy, prices, xpInput{species: c.Species, place: c.Place, rod: c.Rod,
			method: rodFishingStyle(c.Rod), weightG: c.Grams, premium: c.Premium, happy: c.Happy, drinkLimit: 50})
		if err != nil {
			t.Fatalf("%s %dg: %v", c.Species, c.Grams, err)
		}
		if got := pyJSON(b); gain != c.XP || got != c.JSON {
			t.Fatalf("%s %dg at %s:\n go  %d %s\n py  %d %s", c.Species, c.Grams, c.Place, gain, got, c.XP, c.JSON)
		}
	}
}
