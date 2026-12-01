package main

import (
	"encoding/hex"
	"encoding/json"
	"fmt"
	"os"
	"testing"
	"time"
)

func TestRecordPagesMatchBaseline(t *testing.T) {
	raw, err := os.ReadFile("testdata/records.json")
	if err != nil {
		t.Fatal(err)
	}
	var ref struct {
		Owner, Visitor int64
		History        [][]any
		Counters       [][3]any
		Activity       map[string]any
		Awards         [][]any
		Badges         [][3]any
		Named          [][]any
		Steps          [][3]any
		Replies        []string
		AwardsAfter    [][]any `json:"awards_after"`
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
	exec := func(q string, args ...any) {
		t.Helper()
		if _, err := db.Exec(q, args...); err != nil {
			t.Fatal(err)
		}
	}
	owner, err := s.accounts.register("recorder", "recorder", "hash")
	if err != nil {
		t.Fatal(err)
	}
	visitor, err := s.accounts.register("visitor", "visitor", "hash")
	if err != nil || owner != ref.Owner || visitor != ref.Visitor {
		t.Fatalf("accounts %d %d, baseline %d %d (%v)", owner, visitor, ref.Owner, ref.Visitor, err)
	}
	blob := func(v any) any {
		if s, ok := v.(string); ok {
			b, _ := hex.DecodeString(s)
			return b
		}
		return v
	}
	for _, h := range ref.History {
		exec(`INSERT INTO catch_history(userid,guid,species,weight_g,length_m,grade,rarity,bait,place,caught_at,xp,
            fishing_method,rod_type,rig_type,source) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,'live')`,
			owner, blob(h[0]), h[1], h[2], h[3], h[4], h[5], h[6], h[7], h[8], h[9], h[10], h[11], h[12])
	}
	for _, c := range ref.Counters {
		exec("INSERT INTO item_counters(userid,kind,item_id,count) VALUES(?,?,?,?)", owner, c[0], c[1], c[2])
	}
	exec("INSERT INTO player_activity(userid) VALUES(?)", owner)
	for k, v := range ref.Activity {
		exec("UPDATE player_activity SET "+k+"=? WHERE userid=?", v, owner)
	}
	for _, a := range ref.Awards {
		exec("INSERT INTO profile_awards(userid,award_key,guid,item_id,awarded_at,source,flags,position) VALUES(?,?,?,?,?,?,?,?)",
			owner, a[0], blob(a[1]), a[2], a[3], a[4], a[5], a[6])
	}
	for _, b := range ref.Badges {
		exec("INSERT INTO qualification_badges VALUES(?,?,?,?)", owner, b[0], b[1], b[2])
	}
	for _, n := range ref.Named {
		exec(`INSERT INTO named_fish(id,place,system_id,name,owner_userid,owner_name,bait_id,created_at,base_weight_g,
            base_length_m,caught_count,active,history) VALUES(?,?,?,?,?,'',?,?,?,?,?,1,?)`, n...)
	}
	exec("INSERT OR REPLACE INTO last_place(userid,place,at) VALUES(?,?,1793948400)", visitor, "level_015_tunguska")
	for n, step := range ref.Steps {
		args, _ := hex.DecodeString(step[2].(string))
		var main, sub byte
		fmt.Sscanf(step[1].(string), "%d/%d", &main, &sub)
		got, err := s.recordsCall(int64(step[0].(float64)), main, sub, append([]byte{3, 3, '5', '2', '4'}, args...), now)
		if err != nil {
			if "error:"+err.Error() != ref.Replies[n] {
				t.Fatalf("step %d %s: %v, baseline %s", n, step[1], err, ref.Replies[n])
			}
			continue
		}
		if hex.EncodeToString(got) != ref.Replies[n] {
			want, _ := hex.DecodeString(ref.Replies[n])
			at := 0
			for at < min(len(got), len(want)) && got[at] == want[at] {
				at++
			}
			t.Fatalf("step %d %s differs at %d (go %d bytes, py %d)\n go %x\n py %x", n, step[1], at, len(got), len(want),
				got[max(0, at-24):min(len(got), at+48)], want[max(0, at-24):min(len(want), at+48)])
		}
	}
	rows, err := db.Query("SELECT award_key,hex(guid),item_id,awarded_at,source,flags,position FROM profile_awards WHERE userid=? ORDER BY award_key", owner)
	if err != nil {
		t.Fatal(err)
	}
	defer rows.Close()
	var got []string
	for rows.Next() {
		v := make([]any, 7)
		p := make([]any, 7)
		for k := range v {
			p[k] = &v[k]
		}
		if err = rows.Scan(p...); err != nil {
			t.Fatal(err)
		}
		got = append(got, fmt.Sprint(v...))
	}
	var want []string
	for _, a := range ref.AwardsAfter {
		a[1] = fmt.Sprintf("%X", blob(a[1]))
		for k, x := range a {
			if f, ok := x.(float64); ok && f == float64(int64(f)) && k > 4 {
				a[k] = int64(f)
			}
		}
		want = append(want, fmt.Sprint(a...))
	}
	if fmt.Sprint(got) != fmt.Sprint(want) {
		t.Fatalf("awards\n go %v\n py %v", got, want)
	}
}
