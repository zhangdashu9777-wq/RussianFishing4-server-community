package main

import (
	"bytes"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"os"
	"sort"
	"testing"
	"time"
)

func TestKitOpenMatchesBaseline(t *testing.T) {
	raw, err := os.ReadFile("testdata/kit_open.json")
	if err != nil {
		t.Fatal(err)
	}
	var ref struct {
		Steps, Replies []string
		Added, Kits    [][2]any
	}
	if err = json.Unmarshal(raw, &ref); err != nil {
		t.Fatal(err)
	}
	s := testService(t)
	db := s.accounts.db
	user, err := s.accounts.register("kitopen", "kitopen", "hash")
	if err != nil {
		t.Fatal(err)
	}
	for sid, g := range map[string]byte{"box_cast": 0x61, "box_baits_01": 0x62, "tungus_12pack": 0x63, "rod_pod_03al": 0x64} {
		count := 1
		if sid == "box_cast" {
			count = 2
		}
		if _, err = db.Exec("INSERT INTO inventory(userid,guid,item_id,count,bought_at) VALUES(?,?,?,?,1793948400)", user, bytes.Repeat([]byte{g}, 16), sid, count); err != nil {
			t.Fatal(err)
		}
	}
	before := map[string]bool{}
	rows, err := db.Query("SELECT guid FROM inventory WHERE userid=?", user)
	if err != nil {
		t.Fatal(err)
	}
	for rows.Next() {
		var g []byte
		_ = rows.Scan(&g)
		before[string(g)] = true
	}
	rows.Close()
	for n, step := range ref.Steps {
		guid, _ := hex.DecodeString(step)
		args := append(append([]byte{2, 0, 0x0d, 0, 0, 0, 0, 0x0c}, guid...), 0)
		got, _, err := s.useItem(user, args, time.Unix(1793948400, 0))
		if err != nil {
			t.Fatalf("step %d: %v", n, err)
		}
		want, _ := hex.DecodeString(ref.Replies[n])
		// Element timestamps and strengths differ outside this step; the
		// reply's shape and its removal tail must match.
		if len(got) != len(want) || !bytes.Equal(got[len(got)-17:], want[len(want)-17:]) {
			t.Fatalf("step %d\n go %x\n py %x", n, got, want)
		}
	}
	list := func(q string, skip map[string]bool) string {
		rows, err := db.Query(q, user)
		if err != nil {
			t.Fatal(err)
		}
		defer rows.Close()
		var out []string
		for rows.Next() {
			var g []byte
			var id string
			var count int
			if err = rows.Scan(&g, &id, &count); err != nil {
				t.Fatal(err)
			}
			if !skip[string(g)] {
				out = append(out, fmt.Sprint(id, " ", count))
			}
		}
		sort.Strings(out)
		return fmt.Sprint(out)
	}
	expect := func(rows [][2]any) string {
		var out []string
		for _, r := range rows {
			out = append(out, fmt.Sprint(r[0], " ", r[1]))
		}
		sort.Strings(out)
		return fmt.Sprint(out)
	}
	if got, want := list("SELECT guid,item_id,count FROM inventory WHERE userid=?", before), expect(ref.Added); got != want {
		t.Fatalf("added\n go %s\n py %s", got, want)
	}
	if got, want := list("SELECT guid,item_id,count FROM inventory WHERE userid=? AND item_id IN ('box_cast','box_baits_01','tungus_12pack')", nil), expect(ref.Kits); got != want {
		t.Fatalf("kits\n go %s\n py %s", got, want)
	}
}
