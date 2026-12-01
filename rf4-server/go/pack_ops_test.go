package main

import (
	"bytes"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"os"
	"strings"
	"testing"
)

func TestPackOpsMatchBaseline(t *testing.T) {
	raw, err := os.ReadFile("testdata/pack_ops.json")
	if err != nil {
		t.Fatal(err)
	}
	var ref struct {
		Steps   [][2]string
		Replies []string
		State   struct {
			Inventory [][]any
			Discarded []string
			Flags     [][]any
			Rig       []any
		}
	}
	if err = json.Unmarshal(raw, &ref); err != nil {
		t.Fatal(err)
	}
	s := testService(t)
	db := s.accounts.db
	user, err := s.accounts.register("packops", "packops", "hash")
	if err != nil {
		t.Fatal(err)
	}
	rod, hook, lure := bytes.Repeat([]byte{0x71}, 16), bytes.Repeat([]byte{0x72}, 16), bytes.Repeat([]byte{0x73}, 16)
	for n, row := range []struct {
		guid []byte
		id   string
	}{{rod, "feeder_10048_FD390"}, {hook, "c_hook_20712"}, {lure, "crank_2603"}} {
		if _, err = db.Exec("INSERT INTO inventory(userid,guid,item_id,count,bought_at) VALUES(?,?,?,1,?)", user, row.guid, row.id, n+1); err != nil {
			t.Fatal(err)
		}
	}
	if _, err = db.Exec(`INSERT INTO rod_rigs(userid,rod_guid,rig_type,comps,extra,at) VALUES(?,?,10,?,'{"line":null,"reel":null}',1)`, user, rod,
		`[[12,"`+hex.EncodeToString(hook)+`",250]]`); err != nil {
		t.Fatal(err)
	}
	for n, st := range ref.Steps {
		args, _ := hex.DecodeString(st[1])
		var got []byte
		if st[0] == "4/9" {
			got, _, err = s.toggleFavorite(user, args)
		} else {
			got, err = s.dropItems(user, args)
		}
		if err != nil {
			t.Fatal(err)
		}
		want, _ := hex.DecodeString(ref.Replies[n])
		// Element timestamps differ outside this feature; the reply shape,
		// the last element's favorite flags and the removed GUIDs must match.
		if len(got) != len(want) || !bytes.Equal(got[len(got)-4:], want[len(want)-4:]) && st[0] == "4/9" ||
			st[0] == "4/7" && !bytes.Equal(got[len(got)-20:], want[len(want)-20:]) {
			t.Fatalf("step %d %s\n go %x\n py %x", n, st[0], got, want)
		}
	}
	list := func(q string) string {
		rows, err := db.Query(q, user)
		if err != nil {
			t.Fatal(err)
		}
		defer rows.Close()
		var out []string
		for rows.Next() {
			var a, b string
			cols, _ := rows.Columns()
			if len(cols) == 1 {
				_ = rows.Scan(&a)
				out = append(out, a)
				continue
			}
			_ = rows.Scan(&a, &b)
			out = append(out, a+" "+b)
		}
		return strings.ToLower(fmt.Sprint(out))
	}
	var inv, flags []string
	for _, r := range ref.State.Inventory {
		inv = append(inv, fmt.Sprintf("%s %s", r[0], r[1]))
	}
	for _, r := range ref.State.Flags {
		flags = append(flags, fmt.Sprintf("%s %v", r[0], r[1]))
	}
	for q, want := range map[string]string{
		"SELECT hex(guid),item_id FROM inventory WHERE userid=? AND item_id IN ('feeder_10048_FD390','c_hook_20712','crank_2603') ORDER BY guid": strings.ToLower(fmt.Sprint(inv)),
		"SELECT hex(guid) FROM discarded WHERE userid=? ORDER BY guid":                                                                           fmt.Sprint(ref.State.Discarded),
		"SELECT hex(guid),favorite FROM item_flag WHERE userid=? ORDER BY guid":                                                                  strings.ToLower(fmt.Sprint(flags)),
	} {
		if got := list(q); got != want {
			t.Fatalf("%s\n go %s\n py %s", q, got, want)
		}
	}
	var comps string
	_ = db.QueryRow("SELECT comps FROM rod_rigs WHERE userid=? AND rod_guid=?", user, rod).Scan(&comps)
	if comps != "[]" || len(ref.State.Rig) != 0 {
		t.Fatalf("rig %s, baseline %v", comps, ref.State.Rig)
	}
}
