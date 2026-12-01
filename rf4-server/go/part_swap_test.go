package main

import (
	"encoding/json"
	"fmt"
	"os"
	"testing"
)

// items.part_candidates for a spread of rod and reel parts.
func TestPartCandidatesMatchBaseline(t *testing.T) {
	raw, err := os.ReadFile("testdata/part_candidates.json")
	if err != nil {
		t.Fatal(err)
	}
	var cases [][5]json.RawMessage
	if err = json.Unmarshal(raw, &cases); err != nil {
		t.Fatal(err)
	}
	a, err := loadPartAssets()
	if err != nil {
		t.Fatal(err)
	}
	for _, c := range cases {
		var host, key, part, installed string
		var want []string
		for k, v := range []any{&host, &key, &part, &installed, &want} {
			if err = json.Unmarshal(c[k], v); err != nil {
				t.Fatal(err)
			}
		}
		got := a.candidates(host, a.Layouts[key].Parts[part].Class, installed)
		if fmt.Sprint(got) != fmt.Sprint(want) {
			t.Fatalf("%s %s %s\n go %v\n py %v", host, part, installed, got, want)
		}
	}
}
