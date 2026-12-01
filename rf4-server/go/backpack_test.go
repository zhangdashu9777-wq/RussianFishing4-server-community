package main

import (
	"bytes"
	"testing"
)

func TestBackpackSavedStateAndAccountIsolation(t *testing.T) {
	s := testService(t)
	alice, err := s.accounts.register("pack-a", "Pack A", "hash")
	if err != nil {
		t.Fatal(err)
	}
	bob, err := s.accounts.register("pack-b", "Pack B", "hash")
	if err != nil {
		t.Fatal(err)
	}
	call := func(user int64, sub byte, args []byte) []byte {
		t.Helper()
		payload, err := s.call(user, 4, sub, append([]byte{3, 3, '5', '2', '4'}, args...))
		if err != nil {
			t.Fatal(err)
		}
		return payload
	}
	info := []byte{1, 0, 13, 0, 0, 0, 0, 0}
	page := []byte{3, 0, 13, 0, 0, 0, 0, 16, 0, 0, 0, 0, 16, 244, 1, 0, 0, 0}
	guids := call(alice, 4, page)
	if n := le.Uint32(call(alice, 1, info)[5:]); n != 52 || len(guids) != 3+16*52 {
		t.Fatalf("new account: %d slots", n)
	}
	first := guids[3:19]
	gift := guids[3+29*16 : 3+30*16]
	bread := guids[len(guids)-32 : len(guids)-16]
	query := func(gs ...[]byte) []byte {
		q := le.AppendUint16([]byte{2, 0, 13, 0, 0, 0, 0, 6}, uint16(len(gs)))
		for _, g := range gs {
			q = append(q, g...)
		}
		return append(q, 0)
	}
	if got := call(bob, 5, query(gift)); len(got) != 6 || le.Uint16(got[4:]) != 0 {
		t.Fatal("foreign gift visible")
	}
	exec := func(q string, args ...any) {
		t.Helper()
		if _, err := s.accounts.db.Exec(q, args...); err != nil {
			t.Fatal(err)
		}
	}
	exec("INSERT INTO discarded VALUES(?,?,0)", alice, first)
	exec("UPDATE inventory SET count=3 WHERE userid=? AND guid=?", alice, bread)
	if le.Uint32(call(alice, 1, info)[5:]) != 51 || le.Uint32(call(bob, 1, info)[5:]) != 52 {
		t.Fatal("discard not isolated")
	}
	b := call(alice, 5, query(first, bread, bread))
	span := len(s.catalog.backpack.Factory["bread"].Raw)
	if len(b) != 6+2*span || le.Uint16(b[4:]) != 2 || !bytes.Equal(b[6:6+span], b[6+span:]) || le.Uint32(b[6+s.catalog.backpack.Factory["bread"].Count:]) != 3 {
		t.Fatal("saved count, discard or duplicate ordering")
	}
	exec("DELETE FROM inventory WHERE userid=? AND guid=?", alice, bread)
	exec("INSERT INTO inventory(userid,guid,item_id,count,bought_at) VALUES(?,?,'bread',7,1000)", alice, bread)
	b = call(alice, 5, query(bread))
	if len(b) != 6+span || le.Uint32(b[6+s.catalog.backpack.Factory["bread"].Count:]) != 7 || le.Uint32(call(alice, 1, info)[5:]) != 51 {
		t.Fatal("materialized stack lost or double-counted")
	}
	legacy, err := s.accounts.register("legacy", "Legacy", "hash")
	if err != nil {
		t.Fatal(err)
	}
	exec("UPDATE accounts SET starter_bait='worm_01' WHERE userid=?", legacy)
	if le.Uint32(call(legacy, 1, info)[5:]) != 53 {
		t.Fatal("legacy starter bait")
	}
	for _, bad := range [][]byte{nil, page[:10], append(append([]byte(nil), page...), 0)} {
		if _, err := s.storageCall(alice, 4, bad); err == nil {
			t.Fatal("accepted malformed page")
		}
	}
}

func TestBackpackSecondPage(t *testing.T) {
	s := testService(t)
	id, err := s.accounts.register("full-pack", "Full Pack", "hash")
	if err != nil {
		t.Fatal(err)
	}
	_, err = s.accounts.db.Exec(`WITH RECURSIVE numbers(n) AS (VALUES(1) UNION ALL SELECT n+1 FROM numbers WHERE n<500)
        INSERT INTO inventory(userid,guid,item_id,count,bought_at)
        SELECT ?,randomblob(16),'shovel_ny25',1,1000 FROM numbers`, id)
	if err != nil {
		t.Fatal(err)
	}
	seen := map[string]bool{}
	for _, page := range []struct {
		offset uint32
		size   int
	}{{0, 500}, {500, 52}, {552, 0}, {4294967295, 0}} {
		args := le.AppendUint32([]byte{3, 0, 13, 0, 0, 0, 0, 16}, page.offset)
		args = append(args, 16)
		args = le.AppendUint32(args, 500)
		b, err := s.storageCall(id, 4, append(args, 0))
		if err != nil || len(b) != 3+16*page.size || int(le.Uint16(b[1:])) != page.size {
			t.Fatalf("offset %d: %v", page.offset, err)
		}
		for p := 3; p < len(b); p += 16 {
			guid := string(b[p : p+16])
			if seen[guid] {
				t.Fatal("duplicate across pages")
			}
			seen[guid] = true
		}
	}
}
