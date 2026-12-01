package main

import (
	"encoding/json"
	"testing"
	"time"
)

func TestRecordBoardsUsePermanentLedger(t *testing.T) {
	s := testService(t)
	one, e := s.accounts.register("one", "One", "pw")
	if e != nil {
		t.Fatal(e)
	}
	two, e := s.accounts.register("two", "Two", "pw")
	if e != nil {
		t.Fatal(e)
	}
	now := time.Date(2026, 11, 24, 12, 0, 0, 0, time.UTC)
	db := s.accounts.db
	exec := func(q string, params ...any) {
		t.Helper()
		if _, e := db.Exec(q, params...); e != nil {
			t.Fatal(e)
		}
	}
	award := func(user, weight int64, place, species, details string, stamp time.Time) {
		g := randomBytes(16)
		exec("INSERT INTO catch_xp_awards VALUES(?,?,?,?,3000000000,3000000000,40,?,?,?)", user, g, species, weight, details, place, stamp.Unix())
		exec("INSERT INTO ranking_catches VALUES(?,?,'worm',3)", user, g)
	}
	lake := "level_001_lake"
	rod := `{"equipment_ids":["cast_10055_CSM68UL"]}`
	award(one, 9000, lake, "c.carp", rod, now)
	exec("UPDATE record_epoch SET after_rowid=(SELECT max(rowid) FROM catch_xp_awards) WHERE name='v1'")
	award(one, 1000, lake, "c_carp", rod, now)
	award(one, 2000, lake, "c.carp", "invalid", now)
	award(two, 3000, "other", "c.carp", rod, now.AddDate(0, 0, -8))
	for _, tc := range []struct {
		board, kind string
		weights     []int64
	}{
		{"absolute", "DEF", []int64{3000, 2000}}, {"weekly", "DEF", []int64{2000}},
		{lake, "UL", []int64{1000}}, {lake, "DEF", []int64{2000}}, {"unknown", "DEF", nil}, {"absolute", "bad", nil},
	} {
		b := []byte{4, 0, 20, byte(len(tc.board))}
		b = append(b, tc.board...)
		b = append(b, 13, 0, 0, 0, 0, 20, byte(len(tc.kind)))
		b = append(b, tc.kind...)
		b = append(b, 20, 2, 'z', 'h', 0)
		raw, e := s.recordBoard(b, now)
		if e != nil {
			t.Fatal(tc, e)
		}
		var out struct {
			Records []struct {
				Fish    struct{ ID, Name string }
				Records []struct {
					Weight, Exp int64
					User        struct{ ID, Trph int64 }
				}
			}
		}
		if len(raw) < 5 || raw[0] != 8 || int(le.Uint32(raw[1:])) != len(raw)-5 {
			t.Fatal("wire")
		}
		if e = json.Unmarshal(raw[5:], &out); e != nil {
			t.Fatal(e)
		}
		if len(tc.weights) == 0 {
			if len(out.Records) != 0 {
				t.Fatal(tc)
			}
			continue
		}
		if len(out.Records) != 1 || out.Records[0].Fish.ID != "c.carp" || len(out.Records[0].Records) != len(tc.weights) {
			t.Fatal(tc, out)
		}
		for i, r := range out.Records[0].Records {
			if r.Weight != tc.weights[i] || r.Exp != 2147483647 || r.User.ID == one && r.User.Trph != 3 {
				t.Fatal(tc, r)
			}
		}
	}
}
