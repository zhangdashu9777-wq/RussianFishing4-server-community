package main

import (
	"math"
	"os"
	"path/filepath"
	"testing"
)

func TestPublicNumericCompatibility(t *testing.T) {
	if got := pyPow(2, 0.5); got != math.Sqrt2 {
		t.Fatalf("sqrt(2) = %v", got)
	}
	amount, ok := pyDecString("0.125")
	if !ok || amount.mul(pyDecInt(8)).rat().Cmp(pyDecInt(1).rat()) != 0 {
		t.Fatal("eight portions of 0.125 should add up to one")
	}
	got := pyJSON(map[string]any{"units": pyFloat(1), "amount": pyFloat(0.125)})
	if got != `{"amount": 0.125, "units": 1.0}` {
		t.Fatalf("unexpected JSON %s", got)
	}
}

func TestPublicRodDefinitions(t *testing.T) {
	dir := t.TempDir()
	files := map[string]string{
		"item_defs.json":      `{"demo_rod":[21,3],"demo_bait":[22,6]}`,
		"item_defs_full.json": `{"Items":[{"I":21,"Ext":["0","0","0","0","0","0","0","0","0x700000000"]}]}`,
	}
	for name, data := range files {
		if err := os.WriteFile(filepath.Join(dir, name), []byte(data), 0600); err != nil {
			t.Fatal(err)
		}
	}
	var rods rodTypes
	rods.load(dir)
	if value, found := rods.types["demo_rod"]; !found || value != 7 {
		t.Fatalf("rod category = %d, found = %v", value, found)
	}
	if _, found := rods.types["demo_bait"]; found {
		t.Fatal("bait was indexed as a rod")
	}
}
