package main

import (
	"bytes"
	"os"
	"testing"
)

func TestRetrieveEmptyAndHeld(t *testing.T) {
	s := testService(t)
	user, err := s.accounts.register("retrieve", "Retrieve", "hash")
	if err != nil {
		t.Fatal(err)
	}
	var tpl *backpackTemplate
	for _, item := range s.catalog.backpack.Starter["bloodworm"] {
		if item.Rod != nil {
			tpl = item
			break
		}
	}
	rod := tpl.Raw[tpl.GUID : tpl.GUID+16]
	exec := func(q string, args ...any) {
		t.Helper()
		if _, err := s.accounts.db.Exec(q, args...); err != nil {
			t.Fatal(err)
		}
	}
	call := func() []byte {
		t.Helper()
		b, err := s.call(user, 14, 4, append(append([]byte{1, 0, 12}, rod...), 0))
		if err != nil {
			t.Fatal(err)
		}
		return b
	}
	prefix := s.catalog.backpack.ReelPrefix
	empty := append(bytes.Clone(prefix), 0, 0, 0)
	exec("INSERT INTO catch_pending(userid,guid,system_id,weight_g,length_m,caught_at) VALUES(?,?,'perch',217,.18,1700000000)", user, bytes.Repeat([]byte{5}, 16))
	if b := call(); !bytes.Equal(b, empty) {
		t.Fatal("unequipped retrieve")
	}
	exec("INSERT INTO held_rod(userid,guid,at) VALUES(?,?,1)", user, rod)
	exec(`INSERT INTO rod_rigs(userid,rod_guid,rig_type,rig_name,comps,extra,at) VALUES(?,?,21,'saved_rig',
        '[[17,"01010101010101010101010101010101",300],[12,"02020202020202020202020202020202",200]]',
        '{"line":null,"reel":"08080808080808080808080808080808","mount":1,"settings":{"mbkplnbfajf":6},"tip":"tip_01"}',1)`, user, rod)
	want, err := os.ReadFile("testdata/retrieve_saved_rod.bin")
	if err != nil {
		t.Fatal(err)
	}
	// The rod and every nested part carry the touch ticks.
	revision := fixedRevision
	defer func() { fixedRevision = revision }()
	fixedRevision = 638700000000000000
	for range 2 {
		b := call()
		if !bytes.HasPrefix(b, prefix) || le.Uint16(b[len(prefix):]) != 1 || b[len(b)-1] != 0 {
			t.Fatal("invalid reel envelope")
		}
		if obj := b[len(prefix)+2 : len(b)-1]; !bytes.Equal(obj, want) {
			t.Fatalf("saved rod differs from reference: %x", obj)
		}
	}
	exec("INSERT INTO discarded VALUES(?,?,1)", user, rod)
	if b := call(); !bytes.Equal(b, empty) {
		t.Fatal("discarded rod reappeared")
	}
	var pending, kept, receipts int
	if err := s.accounts.db.QueryRow("SELECT (SELECT count(*) FROM catch_pending),(SELECT count(*) FROM corf),(SELECT count(*) FROM catch_dispositions)").Scan(&pending, &kept, &receipts); err != nil || pending != 1 || kept != 0 || receipts != 0 {
		t.Fatal("unexpected catch changes", err)
	}
}

func TestCastQueriesLeaveUnknownItemsAlone(t *testing.T) {
	s := testService(t)
	user, err := s.accounts.register("cast-lookup", "Lookup", "hash")
	if err != nil {
		t.Fatal(err)
	}
	var gift []byte
	if err = s.accounts.db.QueryRow("SELECT guid FROM inventory WHERE userid=? LIMIT 1", user).Scan(&gift); err != nil {
		t.Fatal(err)
	}
	for _, guid := range [][]byte{gift, bytes.Repeat([]byte{99}, 16)} {
		reply, err := s.castParameters(user, append(append([]byte{1, 0, 12}, guid...), 0))
		if err != nil || !bytes.Equal(reply[5:21], guid) {
			t.Fatal("legacy cast lookup", err)
		}
	}
	var count int
	if err = s.accounts.db.QueryRow("SELECT count(*) FROM rod_rigs WHERE userid=?", user).Scan(&count); err != nil || count != 0 {
		t.Fatal("lookup created phantom rig", err)
	}
}
