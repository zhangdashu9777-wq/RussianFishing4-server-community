package main

import (
	"encoding/hex"
	"encoding/json"
	"fmt"
	"os"
	"sort"
	"testing"
	"time"
)

func TestSpareTackleMatchesBaseline(t *testing.T) {
	raw, err := os.ReadFile("testdata/spare_tackle.json")
	if err != nil {
		t.Fatal(err)
	}
	var ref struct {
		Steps   []string
		Replies []string
		Stock   [][]any
		Rigs    [][]any
		Claims  [][]any
	}
	if err = json.Unmarshal(raw, &ref); err != nil {
		t.Fatal(err)
	}
	random := randomBytes
	defer func() { randomBytes = random }()
	s := testService(t)
	db := s.accounts.db
	user, err := s.accounts.register("spare", "spare", "hash")
	if err != nil {
		t.Fatal(err)
	}
	if _, err = db.Exec("DELETE FROM inventory WHERE userid=?", user); err != nil {
		t.Fatal(err)
	}
	next := 0
	randomBytes = func(n int) []byte {
		next++
		b := make([]byte, n)
		b[0] = 0xc0
		b[n-1] = byte(next)
		return b
	}
	now := time.Unix(1793948400, 0)
	for n, cmd := range ref.Steps {
		sub := byte(14)
		if cmd == "3/15" {
			sub = 15
		}
		got, _, err := s.claimSpareTackle(user, sub, []byte{3, 3, '5', '2', '4', 0, 0, 1}, now)
		reply := hex.EncodeToString(got)
		if err != nil {
			reply = "error:" + err.Error()
		}
		if reply != ref.Replies[n] {
			t.Fatalf("step %d %s: %s, baseline %s", n, cmd, reply, ref.Replies[n])
		}
	}
	table := func(q string, width int) []string {
		rows, err := db.Query(q, user)
		if err != nil {
			t.Fatal(err)
		}
		defer rows.Close()
		var out []string
		for rows.Next() {
			v := make([]any, width)
			p := make([]any, width)
			for k := range v {
				p[k] = &v[k]
			}
			if err = rows.Scan(p...); err != nil {
				t.Fatal(err)
			}
			for k, x := range v {
				if b, ok := x.([]byte); ok && len(b) == 16 {
					v[k] = hex.EncodeToString(b)
				} else if b, ok := x.([]byte); ok {
					v[k] = string(b)
				}
			}
			out = append(out, fmt.Sprint(v...))
		}
		sort.Strings(out)
		return out
	}
	want := func(rows [][]any) []string {
		var out []string
		for _, r := range rows {
			// Python's bait merge also saves the starter rod's rig; only the kits count here.
			if id, _ := r[0].(string); len(id) == 32 && id[:2] != "c0" && len(r) == 5 && r[2] != nil {
				if _, isRig := r[2].(string); isRig && (r[2] == "rig_Lure" || r[2] == "rig_FloatSimple") {
					continue
				}
			}
			for k, x := range r {
				if f, ok := x.(float64); ok && f == float64(int64(f)) {
					r[k] = int64(f)
				}
			}
			out = append(out, fmt.Sprint(r...))
		}
		sort.Strings(out)
		return out
	}
	for _, c := range []struct {
		name, q string
		width   int
		rows    [][]any
	}{
		{"stock", "SELECT guid,item_id,count FROM inventory WHERE userid=?", 3, ref.Stock},
		{"rigs", "SELECT rod_guid,rig_type,rig_name,comps,extra FROM rod_rigs WHERE userid=?", 5, ref.Rigs},
		{"claims", "SELECT kind,CAST(claimed_at AS INTEGER),rod_guid,entries_json,rig_json FROM spare_tackle_claims WHERE userid=?", 5, ref.Claims},
	} {
		if g, w := table(c.q, c.width), want(c.rows); fmt.Sprint(g) != fmt.Sprint(w) {
			t.Fatalf("%s\n go %v\n py %v", c.name, g, w)
		}
	}
	tx, err := db.Begin()
	if err != nil {
		t.Fatal(err)
	}
	defer tx.Rollback()
	rod := []byte{0xc0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 1}
	if els, err := s.parentedElements(tx, user, []string{string(rod)}); err != nil || len(els) != 1 {
		t.Fatalf("rod element: %v", err)
	}
}
