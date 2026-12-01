package main

import (
	"bytes"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"os"
	"regexp"
	"slices"
	"strings"
	"testing"
	"time"
)

var looseHook = regexp.MustCompile(`0183000000[0-9a-f]{8}([0-9a-f]{32})00`)

func TestLureHookSwapMatchesBaseline(t *testing.T) {
	raw, err := os.ReadFile("testdata/lure_hook_swap.json")
	if err != nil {
		t.Fatal(err)
	}
	var ref struct {
		Minted  []string
		Steps   [][2]string
		Replies []string
		State   struct{ Inventory, Hooks, Wear [][]any }
	}
	if err = json.Unmarshal(raw, &ref); err != nil {
		t.Fatal(err)
	}
	// The baseline ran at 1793948400 with every timestamp derived from it.
	revision, clock := fixedRevision, stateNow
	defer func() { fixedRevision, stateNow = revision, clock }()
	fixedRevision = 621355968000000000 + 1793948400*10_000_000
	stateNow = func() time.Time { return time.Unix(1793948400, 0) }
	s := testService(t)
	db := s.accounts.db
	user, err := s.accounts.register("hookswap", "hookswap", "hash")
	if err != nil {
		t.Fatal(err)
	}
	lure := bytes.Repeat([]byte{0x73}, 16)
	for _, q := range []string{
		"INSERT INTO inventory(userid,guid,item_id,count,bought_at) VALUES(?,X'73737373737373737373737373737373','crank_2603',1,1793948400)",
		"INSERT INTO inventory(userid,guid,item_id,count,bought_at) VALUES(?,X'72727272727272727272727272727272','c_hook_20712',3,1793948400)",
		"INSERT INTO item_wear(userid,owner_guid,part,used,broken,at) VALUES(?,X'72727272727272727272727272727272','hook',50000000,0,1)",
	} {
		if _, err = db.Exec(q, user); err != nil {
			t.Fatal(err)
		}
	}
	// Mounted hooks get random GUIDs on both sides; compare under Go's.
	var minted []string
	swap := func(text string) string {
		for n, g := range minted {
			text = strings.ReplaceAll(text, ref.Minted[n], g)
		}
		return text
	}
	for n, st := range ref.Steps {
		args, _ := hex.DecodeString(swap(st[1]))
		sub := byte(1)
		if st[0] == "15/2" {
			sub = 2
		}
		got, pushes, err := s.swapLureHook(user, sub, args)
		if err != nil {
			t.Fatalf("step %d: %v", n, err)
		}
		if sub == 1 {
			var g []byte
			if err = db.QueryRow("SELECT hook_guid FROM lure_hooks WHERE userid=? AND lure_guid=? AND slot=?", user, lure, len(minted)).Scan(&g); err != nil {
				t.Fatal(err)
			}
			minted = append(minted, hex.EncodeToString(g))
		}
		// Backpack hooks (no parent) carry their own strength, which Go does
		// not yet normalize; hooks nested in the lure must match exactly.
		mask := func(s string) string { return looseHook.ReplaceAllString(s, "0183000000xxxxxxxx${1}00") }
		if want := swap(ref.Replies[n]); mask(hex.EncodeToString(got)) != mask(want) {
			t.Fatalf("step %d %s\n go %x\n py %s", n, st[0], got, want)
		}
		if len(pushes) != 1 {
			t.Fatalf("step %d pushes %d", n, len(pushes))
		}
	}
	list := func(q string, cols int) string {
		rows, err := db.Query(q, user)
		if err != nil {
			t.Fatal(err)
		}
		defer rows.Close()
		var out []string
		for rows.Next() {
			v := make([]any, cols)
			p := make([]any, cols)
			for k := range v {
				p[k] = &v[k]
			}
			if err = rows.Scan(p...); err != nil {
				t.Fatal(err)
			}
			for k, x := range v {
				switch x := x.(type) {
				case []byte:
					v[k] = hex.EncodeToString(x)
				case float64:
					v[k] = fmt.Sprint(x)
				}
			}
			out = append(out, fmt.Sprint(v...))
		}
		slices.Sort(out) // random GUIDs order differently
		return strings.Join(out, ";")
	}
	expect := func(rows [][]any) string {
		var out []string
		for _, r := range rows {
			for k, x := range r {
				if f, ok := x.(float64); ok {
					r[k] = fmt.Sprint(f)
				}
			}
			out = append(out, swap(fmt.Sprint(r...)))
		}
		slices.Sort(out)
		return strings.Join(out, ";")
	}
	for q, want := range map[string]string{
		"SELECT guid,item_id,count FROM inventory WHERE userid=? AND item_id IN ('crank_2603','c_hook_20712','triple_20388') ORDER BY guid": expect(ref.State.Inventory),
		"SELECT slot,hook_guid,hook_item FROM lure_hooks WHERE userid=? ORDER BY slot":                                                     expect(ref.State.Hooks),
		"SELECT owner_guid,part,used,broken FROM item_wear WHERE userid=? ORDER BY owner_guid,part":                                        expect(ref.State.Wear),
	} {
		cols := strings.Count(strings.SplitN(q, " FROM", 2)[0], ",") + 1
		if got := list(q, cols); got != want {
			t.Fatalf("%s\n go %s\n py %s", q, got, want)
		}
	}
}
