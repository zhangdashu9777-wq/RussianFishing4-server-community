package main

import (
	"bytes"
	"database/sql"
	"math"
	"os"
	"testing"
)

func TestKeepnetReference(t *testing.T) {
	s := testService(t)
	e, err := s.catalog.market.load()
	if err != nil {
		t.Fatal(err)
	}
	guid := []byte{0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15}
	fish := keepnetFish{guid: guid, species: "perch", place: "level_001_lake", bait: "bloodworm", weight: 217, length: .182, size: 2, caught: 1793948400.1234567, rarity: sql.NullInt64{Int64: 9, Valid: true}}
	b, err := fish.element(e, 640000000000000123, keepnetDefaults)
	if err != nil {
		t.Fatal(err)
	}
	want, err := os.ReadFile("testdata/keepnet_perch.bin")
	if err != nil || !bytes.Equal(b, want) {
		t.Fatalf("reference DTO mismatch: %x %v", b, err)
	}
	keepWire, err := fish.element(e, 640000000000000123, keepDefaults)
	if err != nil {
		t.Fatal(err)
	}
	expectedKeep, err := os.ReadFile("testdata/keep_perch.bin")
	if err != nil || !bytes.Equal(keepWire, expectedKeep[11:len(expectedKeep)-2]) {
		t.Fatal("14/5 reference DTO mismatch", err)
	}
	for _, value := range []float64{0, -1, math.NaN(), math.Inf(1), 253402300800} {
		if catchFiletime(value) != 0 {
			t.Fatal("invalid catch date")
		}
	}
	fish.species = "unknown"
	b, err = fish.element(e, fishRevision(), keepnetDefaults)
	if err != nil || b[6+len(fish.species)+9] != 9 {
		t.Fatal("legacy rarity lost")
	}
	if fishRevision() >= fishRevision() {
		t.Fatal("non-monotonic revisions")
	}
}

func TestKeepnetPagingAndSelection(t *testing.T) {
	s := testService(t)
	id, err := s.accounts.register("keepnet", "Keepnet", "hash")
	if err != nil {
		t.Fatal(err)
	}
	call := func(sub byte, args []byte) []byte {
		t.Helper()
		b, err := s.storageCall(id, sub, args)
		if err != nil {
			t.Fatal(err)
		}
		return b
	}
	info := func() []byte { return call(1, []byte{1, 0, 13, 5, 0, 0, 0, 0}) }
	page := func(offset uint32) []byte {
		args := le.AppendUint32([]byte{3, 0, 13, 5, 0, 0, 0, 16}, offset)
		args = le.AppendUint32(append(args, 16), 500)
		return call(4, append(args, 0))
	}
	details := func(guids ...[]byte) []byte {
		args := le.AppendUint16([]byte{2, 0, 13, 5, 0, 0, 0, 6}, uint16(len(guids)))
		for _, guid := range guids {
			args = append(args, guid...)
		}
		return call(5, append(args, 0))
	}
	if !bytes.Equal(page(0), []byte{6, 0, 0}) || len(details()) != 6 {
		t.Fatal("empty keepnet")
	}
	exec := func(q string, args ...any) {
		t.Helper()
		if _, err := s.accounts.db.Exec(q, args...); err != nil {
			t.Fatal(err)
		}
	}
	exec(`WITH RECURSIVE numbers(n) AS (VALUES(1) UNION ALL SELECT n+1 FROM numbers WHERE n<505)
        INSERT INTO corf(userid,guid,system_id,weight_g,length_m,caught_at)
        SELECT ?,randomblob(16),'perch',100,.1,1000 FROM numbers`, id)
	foreign := bytes.Repeat([]byte{7}, 16)
	exec("INSERT INTO corf(userid,guid,system_id,weight_g,length_m,caught_at) VALUES(?,?,'perch',200,.2,2000)", id+1, foreign)
	t.Setenv("RF4_CORF_CAPACITY", "800")
	t.Setenv("RF4_CORF_PREMIUM_CAPACITY", "2100")
	b := info()
	if le.Uint32(b[5:]) != 505 || le.Uint32(b[9:]) != 800 {
		t.Fatal("regular capacity")
	}
	exec("INSERT INTO xp_entitlements(userid,premium_until) VALUES(?,4102444800)", id)
	t.Setenv("RF4_CORF_PREMIUM", "2500")
	b = info()
	if le.Uint32(b[9:]) != 2100 || le.Uint32(b[13:]) != 2500 {
		t.Fatal("premium capacity")
	}
	first, second := page(0), page(500)
	if len(first) != 8003 || len(second) != 83 || len(page(505)) != 3 {
		t.Fatal("paged count")
	}
	a, z := first[3:19], second[len(second)-16:]
	if bytes.Compare(a, z) >= 0 {
		t.Fatal("unstable tie order")
	}
	b = details(z, a, a, foreign)
	if le.Uint16(b[4:]) != 2 || bytes.Index(b, a) < 6 || bytes.Index(b, z) <= bytes.Index(b, a) || bytes.Contains(b, foreign) {
		t.Fatal("detail selection or ownership")
	}
}
