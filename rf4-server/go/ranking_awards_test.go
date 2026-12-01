package main

import (
	"encoding/hex"
	"encoding/json"
	"fmt"
	"os"
	"sort"
	"testing"
)

func TestRankingAwardsMatchBaseline(t *testing.T) {
	raw, err := os.ReadFile("testdata/ranking_awards.json")
	if err != nil {
		t.Fatal(err)
	}
	var ref struct {
		Users   []int64
		Catches [][5]any
		Now     []int64
		Awards  [][7]any
		Cursors [][2]any
	}
	if err = json.Unmarshal(raw, &ref); err != nil {
		t.Fatal(err)
	}
	s := testService(t)
	db := s.accounts.db
	for k, name := range []string{"alpha", "bravo", "charlie"} {
		if id, err := s.accounts.register(name, name, "hash"); err != nil || id != ref.Users[k] {
			t.Fatalf("account %d, baseline %d (%v)", id, ref.Users[k], err)
		}
	}
	for _, c := range ref.Catches {
		g, _ := hex.DecodeString(c[1].(string))
		if _, err = db.Exec(`INSERT INTO catch_xp_awards(userid,guid,species,weight_g,xp,total_after,level_after,breakdown_json,place,awarded_at)
            VALUES(?,?,?,?,1,1,1,'{}','level_001_lake',?)`, ref.Users[int(c[0].(float64))], g, c[2], c[3], c[4]); err != nil {
			t.Fatal(err)
		}
	}
	for _, now := range ref.Now {
		if err = s.settleRankingAwards(now); err != nil {
			t.Fatal(err)
		}
	}
	rows, err := db.Query("SELECT userid,award_key,hex(guid),item_id,awarded_at,source,position FROM profile_awards")
	if err != nil {
		t.Fatal(err)
	}
	var got, want []string
	for rows.Next() {
		var user, position int64
		var key, guid, item, source string
		var at float64
		if err = rows.Scan(&user, &key, &guid, &item, &at, &source, &position); err != nil {
			t.Fatal(err)
		}
		got = append(got, fmt.Sprint(user, key, mustHex(guid), item, at, source, position))
	}
	rows.Close()
	for _, a := range ref.Awards {
		want = append(want, fmt.Sprint(int64(a[0].(float64)), a[1], mustHex(a[2].(string)), a[3], a[4], a[5], int64(a[6].(float64))))
	}
	sort.Strings(got)
	sort.Strings(want)
	if fmt.Sprint(got) != fmt.Sprint(want) {
		t.Fatalf("awards\n go %v\n py %v", got, want)
	}
	for _, c := range ref.Cursors {
		var next int64
		if err = db.QueryRow("SELECT next_start FROM ranking_award_cursor WHERE board=?", c[0]).Scan(&next); err != nil || next != int64(c[1].(float64)) {
			t.Fatalf("cursor %v: %d (%v)", c, next, err)
		}
	}
}
