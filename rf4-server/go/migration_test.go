package main

import (
	"bytes"
	"testing"
	"time"
)

func TestPurchasedRodsAndStarterBait(t *testing.T) {
	s := testService(t)
	id, err := s.accounts.register("saved", "Saved", "aa")
	if err != nil {
		t.Fatal(err)
	}
	db := s.accounts.db
	exec := func(q string, args ...any) {
		t.Helper()
		if _, err := db.Exec(q, args...); err != nil {
			t.Fatal(err)
		}
	}
	insert := func(g []byte, item string, n int) {
		exec("INSERT INTO inventory(userid,guid,item_id,count,bought_at) VALUES(?,?,?,?,1)", id, g, item, n)
	}
	rod := bytes.Repeat([]byte{42}, 16)
	other := bytes.Repeat([]byte{43}, 16)
	insert(rod, "spin_10001_S60L", 1)
	insert(other, "spin_10001_S60L", 1)
	insert(bytes.Repeat([]byte{33}, 16), "bloodworm", 5)
	exec("INSERT INTO held_rod VALUES(?,?,1)", id, rod)
	for range 2 {
		b, e := s.call(id, 4, 5, []byte{2, 0, 13, 0, 0, 0, 0, 6, 0, 0, 0})
		if e != nil || le.Uint16(b[4:]) != 54 {
			t.Fatal("whole backpack", e)
		}
		for _, g := range [][]byte{rod, other} {
			args := append(append([]byte{2, 0, 13, 0, 0, 0, 0, 6, 1, 0}, g...), 0)
			b, e = s.call(id, 4, 5, args)
			if e != nil || le.Uint16(b[4:]) != 1 || bytes.Count(b, g) < 2 {
				t.Fatal("purchased rod and owner links", e)
			}
		}
		b, e = s.call(id, 14, 4, nil)
		if e != nil || !bytes.Contains(b, rod) {
			t.Fatal("retrieve purchased rod", e)
		}
	}
	var count, total int
	if err = db.QueryRow("SELECT count(*),sum(count) FROM inventory WHERE userid=? AND item_id='bloodworm'", id).Scan(&count, &total); err != nil || count != 1 || total != 154 {
		t.Fatal(count, total, err)
	}
}

func TestLegacyGiftsAndProfilePremium(t *testing.T) {
	s := testService(t)
	id, err := s.accounts.register("legacy", "Legacy", "hash")
	if err != nil {
		t.Fatal(err)
	}
	db := s.accounts.db
	exec := func(q string, args ...any) {
		t.Helper()
		if _, e := db.Exec(q, args...); e != nil {
			t.Fatal(e)
		}
	}
	gift := "shovel_ny25"
	exec("DELETE FROM inventory WHERE userid=? AND item_id=?", id, gift)
	exec("UPDATE accounts SET new_year_gift=0 WHERE userid=?", id)
	giftCount := func() int {
		t.Helper()
		var n int
		if e := db.QueryRow("SELECT count(*) FROM inventory WHERE userid=? AND item_id=?", id, gift).Scan(&n); e != nil {
			t.Fatal(e)
		}
		return n
	}
	if _, e := s.accounts.login("legacy", "wrong", "", false); e == nil || giftCount() != 0 {
		t.Fatal("failed login caused grant")
	}
	for range 2 {
		if _, e := s.accounts.login("legacy", "hash", "", false); e != nil || giftCount() != 1 {
			t.Fatal("backfill", e)
		}
	}
	exec("DELETE FROM inventory WHERE userid=? AND item_id=?", id, gift)
	if _, e := s.accounts.login("legacy", "hash", "", false); e != nil || giftCount() != 0 {
		t.Fatal("claimed gift regenerated", e)
	}
	now := time.Unix(1800000000, 0)
	exec("INSERT INTO xp_entitlements(userid,premium_until) VALUES(?,?)", id, now.Unix()+60)
	for _, v := range []struct {
		ts time.Time
		on byte
	}{{now, 1}, {now.Add(time.Minute), 0}} {
		tx, e := db.Begin()
		if e != nil {
			t.Fatal(e)
		}
		p, e := loadScenePlayer(tx, id)
		if e != nil {
			tx.Rollback()
			t.Fatal(e)
		}
		for _, variant := range []int{3, 14, 17} {
			b, e := s.profile(tx, p, variant, v.ts, 12)
			pos := 61 + len(p.name) - 1
			want := uint64(0)
			if v.on != 0 {
				want = uint64((now.Unix() + 60 + 11644473600) * 10000000)
			}
			if e != nil || b[pos] != v.on || le.Uint64(b[pos+1:]) != want {
				tx.Rollback()
				t.Fatal("membership", variant, e)
			}
		}
		tx.Rollback()
	}
}
