package main

import (
	"bytes"
	"testing"
)

func TestEquippingOwnedRodAndGarments(t *testing.T) {
	s := testService(t)
	user, err := s.accounts.register("gear", "Gear", "hash")
	if err != nil {
		t.Fatal(err)
	}
	db := s.accounts.db
	rod := bytes.Repeat([]byte{21}, 16)
	other := bytes.Repeat([]byte{22}, 16)
	for _, g := range [][]byte{rod, other} {
		if _, e := db.Exec("INSERT INTO inventory(userid,guid,item_id,count,bought_at) VALUES(?,?,'spin_10001_S60L',1,1)", user, g); e != nil {
			t.Fatal(e)
		}
	}
	args := func(slot int, g []byte) []byte {
		b := le.AppendUint32([]byte{1, 0, 13}, uint32(slot))
		if g != nil {
			b[0] = 2
			b = append(append(b, 12), g...)
		}
		return append(b, 0)
	}
	b, p, e := s.equip(user, 2, args(4, rod))
	if e != nil || !bytes.Equal(b, slotReply(4, string(rod))) || len(p) != 1 || !bytes.Contains(p[0].payload, rod) {
		t.Fatal("equip", e)
	}
	b, _, e = s.equip(user, 2, args(4, randomBytes(16)))
	if e != nil || !bytes.Equal(b, slotReply(4, string(rod))) {
		t.Fatal("ghost", e)
	}
	b, _, e = s.equip(user, 3, args(4, nil))
	if e != nil || !bytes.Equal(b, slotReply(4, "")) {
		t.Fatal("unequip", e)
	}
	b, e = s.call(user, 14, 4, nil)
	if e != nil || !bytes.Contains(b, rod) {
		t.Fatal("remembered rod", e)
	}
	var coat []byte
	if e = db.QueryRow("SELECT guid FROM inventory WHERE userid=? AND item_id='sweater_ny_2026'", user).Scan(&coat); e != nil {
		t.Fatal(e)
	}
	slot := s.catalog.backpack.Factory["sweater_ny_2026"].Slot
	if _, _, e = s.equip(user, 2, args(2, coat)); e == nil {
		t.Fatal("wrong garment slot")
	}
	if b, p, e = s.equip(user, 2, args(slot, coat)); e != nil || !bytes.Equal(b, slotReply(slot, string(coat))) || len(p) != 1 || !bytes.Contains(p[0].payload, s.catalog.backpack.Body) {
		t.Fatal("equip garment", e)
	}
	if _, p, e = s.equip(user, 3, args(slot, nil)); e != nil || len(p) != 1 || bytes.Contains(p[0].payload, s.catalog.backpack.Body) {
		t.Fatal("remove garment", e)
	}
}
func TestReleaseNamedCatchAndRetry(t *testing.T) {
	s := testService(t)
	user, err := s.accounts.register("release", "Angler", "hash")
	if err != nil {
		t.Fatal(err)
	}
	db := s.accounts.db
	exec := func(q string, params ...any) {
		t.Helper()
		if _, err := db.Exec(q, params...); err != nil {
			t.Fatal(err)
		}
	}
	scalar := func(q string) int {
		t.Helper()
		var n int
		if err := db.QueryRow(q).Scan(&n); err != nil {
			t.Fatal(err)
		}
		return n
	}
	remember := func(g []byte, grade int, resident string) {
		exec("INSERT INTO catch_pending(userid,guid,system_id,weight_g,length_m,fish_size,place,bait,caught_at,namedfish_id) VALUES(?,?,'perch',500,.25,?,'lake','worm',1700000000,?)", user, g, grade, resident)
	}
	release := func(g []byte, name string) ([]byte, error) {
		b := append([]byte{2, 0, 12}, bytes.Repeat([]byte{7}, 16)...)
		b = append(append(b, 12), g...)
		if name != "" {
			b[0] = 3
			b = append(b, 20, byte(len(name)))
			b = append(b, name...)
		}
		return s.call(user, 14, 6, append(b, 0))
	}
	g := randomBytes(16)
	remember(g, 2, "")
	if _, e := release(g, "Lake One"); e == nil || scalar("SELECT COUNT(*) FROM catch_pending") != 1 {
		t.Fatal("non-super naming")
	}
	if b, e := release(g, ""); e != nil || !bytes.Equal(b, append(object(807), 0, 0, 0, 0, 0, 0)) {
		t.Fatal("release reply", b, e)
	}
	g = randomBytes(16)
	remember(g, 4, "")
	exec("CREATE TRIGGER fail_release BEFORE DELETE ON catch_pending BEGIN SELECT RAISE(ABORT,'test'); END")
	if _, e := release(g, "Lake One"); e == nil || scalar("SELECT count(*) FROM named_fish") != 0 {
		t.Fatal("partial release")
	}
	exec("DROP TRIGGER fail_release")
	for _, name := range []string{"Lake One", "Replay"} {
		if _, e := release(g, name); e != nil {
			t.Fatal(e)
		}
	}
	var resident string
	if e := db.QueryRow("SELECT id FROM named_fish WHERE name='Lake One' AND json_array_length(history)=1 AND owner_name='Angler'").Scan(&resident); e != nil {
		t.Fatal(e)
	}
	g = randomBytes(16)
	remember(g, 4, resident)
	for range 2 {
		if _, e := release(g, "Lake Two"); e != nil {
			t.Fatal(e)
		}
	}
	if scalar("SELECT caught_count FROM named_fish WHERE name='Lake Two' AND json_array_length(history)=2") != 1 || scalar("SELECT count(*) FROM catch_dispositions") != 3 {
		t.Fatal("duplicate release")
	}
}
