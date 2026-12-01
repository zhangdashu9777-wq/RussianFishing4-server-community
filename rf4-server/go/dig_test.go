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

func TestDigMatchesBaseline(t *testing.T) {
	raw, err := os.ReadFile("testdata/dig.json")
	if err != nil {
		t.Fatal(err)
	}
	var ref struct {
		Seed     uint64
		Steps    [][2]string
		Replies  []string
		Stacks   [][2]any
		Progress float64
	}
	if err = json.Unmarshal(raw, &ref); err != nil {
		t.Fatal(err)
	}
	revision := fixedRevision
	defer func() { fixedRevision = revision }()
	fixedRevision = 621355968000000000 + 1793948400*10_000_000
	now := time.Unix(1793948400, 0)
	s := testService(t)
	db := s.accounts.db
	user, err := s.accounts.register("digger", "digger", "hash")
	if err != nil {
		t.Fatal(err)
	}
	for g, sid := range map[byte]string{0x31: "tool_shovel", 0x32: "tool_scoop", 0x33: "feeder_10048_FD390"} {
		if _, err = db.Exec("INSERT INTO inventory(userid,guid,item_id,count,bought_at) VALUES(?,?,?,1,1793948400)", user, bytes.Repeat([]byte{g}, 16), sid); err != nil {
			t.Fatal(err)
		}
	}
	for _, q := range []string{"INSERT INTO skill_state(userid,category,progress) VALUES(?,4,93) ON CONFLICT(userid,category) DO UPDATE SET progress=93",
		"INSERT INTO skill_points(userid,category,skill,points) VALUES(?,4,101,2)"} {
		if _, err = db.Exec(q, user); err != nil {
			t.Fatal(err)
		}
	}
	r := newWeekRandom(ref.Seed)
	for n, st := range ref.Steps {
		args, _ := hex.DecodeString(st[1])
		sub := byte(3)
		if st[0] == "22/4" {
			sub = 4
		}
		got, _, err := s.digBait(user, sub, args, r, now)
		if err != nil {
			t.Fatalf("step %d: %v", n, err)
		}
		// New stacks get random GUIDs on both sides: blank where Go's sit.
		want, _ := hex.DecodeString(ref.Replies[n])
		if len(want) == len(got) {
			rows, _ := db.Query("SELECT guid FROM inventory WHERE userid=? AND bought_at=1793948400", user)
			for rows.Next() {
				var g []byte
				_ = rows.Scan(&g)
				for at := bytes.Index(got, g); at >= 0; at = bytes.Index(got, g) {
					copy(got[at:at+16], make([]byte, 16))
					copy(want[at:at+16], make([]byte, 16))
				}
			}
			rows.Close()
		}
		if !bytes.Equal(got, want) {
			t.Fatalf("step %d %s\n go %x\n py %s", n, st[0], got, ref.Replies[n])
		}
	}
	dug := map[string]bool{}
	for _, table := range digTools {
		for _, sk := range table {
			dug[sk.item] = true
		}
	}
	list := func(rows [][2]any) []string {
		var out []string
		for _, r := range rows {
			if dug[fmt.Sprint(r[0])] {
				out = append(out, fmt.Sprint(r[0], " ", r[1]))
			}
		}
		sort.Strings(out)
		return out
	}
	rows, err := db.Query("SELECT item_id,count FROM inventory WHERE userid=?", user)
	if err != nil {
		t.Fatal(err)
	}
	var have [][2]any
	for rows.Next() {
		var id string
		var n int64
		_ = rows.Scan(&id, &n)
		have = append(have, [2]any{id, n})
	}
	rows.Close()
	if fmt.Sprint(list(have)) != fmt.Sprint(list(ref.Stacks)) {
		t.Fatalf("stacks\n go %v\n py %v", list(have), list(ref.Stacks))
	}
	var progress float64
	_ = db.QueryRow("SELECT progress FROM skill_state WHERE userid=? AND category=4", user).Scan(&progress)
	if progress != ref.Progress {
		t.Fatalf("progress %v, baseline %v", progress, ref.Progress)
	}
}
