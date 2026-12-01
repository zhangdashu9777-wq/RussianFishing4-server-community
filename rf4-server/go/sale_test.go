package main

import (
	"encoding/json"
	"testing"
	"time"
)

func TestSaleRollbackAndResidentOwnership(t *testing.T) {
	s := testService(t)
	uid, e := s.accounts.register("angler", "渔友", "0123456789abcdef0123456789abcdef01234567")
	if e != nil {
		t.Fatal(e)
	}
	guid := make([]byte, 16)
	guid[0] = 7
	db := s.accounts.db
	_, e = db.Exec("INSERT INTO named_fish(id,place,system_id,name,owner_userid,created_at,base_weight_g,base_length_m) VALUES('r','level_001_lake','g_tench','金鱼',?,1,3999,0.5)", uid)
	if e != nil {
		t.Fatal(e)
	}
	_, e = db.Exec("INSERT INTO catch_pending(userid,guid,system_id,weight_g,length_m,place,caught_at,namedfish_id) VALUES(?,?,'g_tench',3999,0.5,'level_001_lake',?,'r')", uid, guid, time.Now().Unix())
	if e != nil {
		t.Fatal(e)
	}
	args := append([]byte{1, 0, 6, 2, 0}, guid...)
	args = append(args, guid...)
	args = append(args, 0)
	_, e = db.Exec("CREATE TRIGGER reject_wallet BEFORE UPDATE OF money ON accounts BEGIN SELECT RAISE(ABORT,'test failure'); END")
	if e != nil {
		t.Fatal(e)
	}
	if _, p, e := s.sell(uid, args); e == nil || len(p) > 0 {
		t.Fatal("failed transaction emitted a sale")
	}
	var active, count int
	var history string
	var balance int64
	if e = db.QueryRow("SELECT active,history FROM named_fish WHERE id='r'").Scan(&active, &history); e != nil || active != 1 || history != "[]" {
		t.Fatal("resident not restored", e)
	}
	if _, e = db.Exec("DROP TRIGGER reject_wallet"); e != nil {
		t.Fatal(e)
	}
	out, p, e := s.sell(uid, args)
	if e != nil {
		t.Fatal(e)
	}
	if len(out) != 67 || out[36] != 0 || out[66] != 1 || len(p) != 2 || p[0].main != 2 || p[1].sub != 21 {
		t.Fatalf("bad sale response: %x, %v", out, p)
	}
	if e = db.QueryRow("SELECT money FROM accounts WHERE userid=?", uid).Scan(&balance); e != nil || balance != 12758 {
		t.Fatal("wallet", balance, e)
	}
	if e = db.QueryRow("SELECT count(*) FROM catch_dispositions WHERE userid=? AND action='sale'", uid).Scan(&count); e != nil || count != 1 {
		t.Fatal("receipt", count, e)
	}
	if e = db.QueryRow("SELECT active,history FROM named_fish WHERE id='r'").Scan(&active, &history); e != nil || active != 0 {
		t.Fatal("resident", e)
	}
	var log []struct {
		User int64 `json:"userid"`
	}
	if e = json.Unmarshal([]byte(history), &log); e != nil || len(log) != 1 || log[0].User != uid {
		t.Fatal("history", e)
	}
	_, p, e = s.sell(uid, args)
	if e != nil || len(p) != 0 {
		t.Fatal("repeated sale", e)
	}
}
