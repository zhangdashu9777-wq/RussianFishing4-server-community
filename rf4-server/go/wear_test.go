package main

import (
	"encoding/hex"
	"encoding/json"
	"fmt"
	"os"
	"testing"
)

func TestWearMatchesBaseline(t *testing.T) {
	raw, err := os.ReadFile("testdata/wear.json")
	if err != nil {
		t.Fatal(err)
	}
	var ref struct {
		Cases []struct {
			Rod  string
			Wear [][]any
		}
	}
	if err = json.Unmarshal(raw, &ref); err != nil || len(ref.Cases) == 0 {
		t.Fatal("no wear baseline", err)
	}
	s := testService(t)
	user, err := s.accounts.register("wear", "wear", "hash")
	if err != nil {
		t.Fatal(err)
	}
	tx, err := s.accounts.db.Begin()
	if err != nil {
		t.Fatal(err)
	}
	if _, err = s.backpackItems(tx, user); err != nil {
		t.Fatal(err)
	}
	if err = tx.Commit(); err != nil {
		t.Fatal(err)
	}
	for _, c := range ref.Cases {
		rod, _ := hex.DecodeString(c.Rod)
		for range 3 {
			if err := s.wearFish(user, rod, nil); err != nil {
				t.Fatal(err)
			}
		}
		rows, err := s.accounts.db.Query("SELECT lower(hex(owner_guid)),part,used,broken FROM item_wear WHERE userid=? ORDER BY owner_guid,part", user)
		if err != nil {
			t.Fatal(err)
		}
		var got, want []string
		for rows.Next() {
			var owner, part string
			var used float64
			var broken int
			_ = rows.Scan(&owner, &part, &used, &broken)
			got = append(got, fmt.Sprintf("%s %s %v %d", owner, part, used, broken))
		}
		rows.Close()
		for _, w := range c.Wear {
			want = append(want, fmt.Sprintf("%s %s %v %d", w[0], w[1], w[2], int(w[3].(float64))))
		}
		if fmt.Sprint(got) != fmt.Sprint(want) {
			t.Fatalf("rod %s wear\n go %v\n py %v", c.Rod, got, want)
		}
		if _, err = s.accounts.db.Exec("DELETE FROM item_wear WHERE userid=?", user); err != nil {
			t.Fatal(err)
		}
	}
}
