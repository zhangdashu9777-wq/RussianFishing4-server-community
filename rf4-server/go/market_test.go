package main

import (
	"testing"
	"time"
)

func TestMarketMatchesBaseline(t *testing.T) {
	s := testService(t)
	guid := make([]byte, 16)
	guid[0] = 99
	if _, e := s.accounts.db.Exec("INSERT INTO corf(userid,guid,system_id,weight_g,length_m,place,caught_at) VALUES(?,?,?,1,0.4,?,?)", 17, guid, "g_tench", "level_001_lake", time.Now().Unix()); e != nil {
		t.Fatal(e)
	}
	args := append([]byte{1, 0, 12}, guid...)
	args = append(args, 0)
	for _, v := range []struct{ grams, cents int64 }{{1, 16}, {100, 1600}, {307, 4912}, {308, 4928}, {3999, 7758}, {4000, 400000}, {6000, 1080000}} {
		if _, e := s.accounts.db.Exec("UPDATE corf SET weight_g=? WHERE userid=17", v.grams); e != nil {
			t.Fatal(e)
		}
		payload, e := s.call(17, 20, 1, args)
		if e != nil {
			t.Fatal(e)
		}
		if len(payload) != 37 || le.Uint64(payload[28:]) != uint64(v.cents) || payload[36] != 0 {
			t.Fatalf("%dg: %x", v.grams, payload)
		}
	}
	if _, e := s.accounts.db.Exec("UPDATE corf SET caught_at=? WHERE userid=17", time.Now().Add(-25*time.Hour).Unix()); e != nil {
		t.Fatal(e)
	}
	payload, e := s.call(17, 20, 1, args)
	if e != nil || le.Uint64(payload[28:]) != 540000 || payload[36] != 1 {
		t.Fatalf("spoiled: %x %v", payload, e)
	}
	payload, e = s.call(18, 20, 1, args)
	if e != nil || le.Uint64(payload[28:]) != 0 {
		t.Fatal("other account's fish was visible", e)
	}
}
