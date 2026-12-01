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

func TestCraftMatchesBaseline(t *testing.T) {
	raw, err := os.ReadFile("testdata/craft.json")
	if err != nil {
		t.Fatal(err)
	}
	var ref struct {
		StockItems     [][3]any           `json:"stock_items"`
		ProgressBefore map[string]float64 `json:"progress_before"`
		Steps          []string
		Replies        []string
		Stock          [][3]any
		Meta           map[string][][2]any
		Progress       map[string]float64
	}
	if err = json.Unmarshal(raw, &ref); err != nil {
		t.Fatal(err)
	}
	revision, random := fixedRevision, randomBytes
	defer func() { fixedRevision, randomBytes = revision, random }()
	fixedRevision = 621355968000000000 + 1793948400*10_000_000
	now := time.Unix(1793948400, 0)
	s := testService(t)
	db := s.accounts.db
	user, err := s.accounts.register("crafter", "crafter", "hash")
	if err != nil {
		t.Fatal(err)
	}
	if _, err = db.Exec("DELETE FROM inventory WHERE userid=?", user); err != nil {
		t.Fatal(err)
	}
	for _, it := range ref.StockItems {
		g, _ := hex.DecodeString(it[0].(string))
		if _, err = db.Exec("INSERT INTO inventory(userid,guid,item_id,count,bought_at) VALUES(?,?,?,?,?)", user, g, it[1], it[2], 1793948400); err != nil {
			t.Fatal(err)
		}
	}
	for cat, p := range ref.ProgressBefore {
		if _, err = db.Exec("UPDATE skill_state SET progress=? WHERE userid=? AND category=?", p, user, cat); err != nil {
			t.Fatal(err)
		}
	}
	next := 0
	randomBytes = func(n int) []byte {
		next++
		b := make([]byte, n)
		b[0] = 0xc0
		b[n-1] = byte(next)
		return b
	}
	for n, step := range ref.Steps {
		args, _ := hex.DecodeString(step)
		got, _, err := s.craft(user, args, now)
		if err != nil {
			t.Fatalf("step %d: %v", n, err)
		}
		if hex.EncodeToString(got) != ref.Replies[n] {
			want, _ := hex.DecodeString(ref.Replies[n])
			at := 0
			for at < min(len(got), len(want)) && got[at] == want[at] {
				at++
			}
			t.Fatalf("step %d differs at %d (go %d bytes, py %d)\n go %x\n py %x", n, at, len(got), len(want),
				got[max(0, at-16):min(len(got), at+48)], want[max(0, at-16):min(len(want), at+48)])
		}
	}
	query := func(q string) []string {
		rows, err := db.Query(q, user)
		if err != nil {
			t.Fatal(err)
		}
		defer rows.Close()
		var out []string
		for rows.Next() {
			var g []byte
			var a, b any
			if err = rows.Scan(&g, &a, &b); err != nil {
				t.Fatal(err)
			}
			if b == nil {
				out = append(out, fmt.Sprint(hex.EncodeToString(g), " ", a))
			} else {
				out = append(out, fmt.Sprint(hex.EncodeToString(g), " ", a, " ", b))
			}
		}
		sort.Strings(out)
		return out
	}
	want := func(rows [][3]any) []string {
		var out []string
		for _, r := range rows {
			out = append(out, fmt.Sprint(r[0], " ", r[1], " ", r[2]))
		}
		sort.Strings(out)
		return out
	}
	if g, w := query("SELECT guid,item_id,count FROM inventory WHERE userid=?"), want(ref.Stock); fmt.Sprint(g) != fmt.Sprint(w) {
		t.Fatalf("stock\n go %v\n py %v", g, w)
	}
	for table, col := range map[string]string{"item_parts": "parts", "item_maker": "name", "item_strength": "kg", "item_leader_mat": "mats"} {
		var w []string
		for _, r := range ref.Meta[table] {
			w = append(w, fmt.Sprint(r[0], " ", r[1]))
		}
		sort.Strings(w)
		if g := query("SELECT guid," + col + ",NULL FROM " + table + " WHERE userid=?"); fmt.Sprint(g) != fmt.Sprint(w) {
			t.Fatalf("%s\n go %v\n py %v", table, g, w)
		}
	}
	for cat, p := range ref.Progress {
		var got float64
		_ = db.QueryRow("SELECT progress FROM skill_state WHERE userid=? AND category=?", user, cat).Scan(&got)
		if got != p {
			t.Fatalf("category %s progress %v, baseline %v", cat, got, p)
		}
	}
}
