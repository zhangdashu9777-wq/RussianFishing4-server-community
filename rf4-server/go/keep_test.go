package main

import (
	"bytes"
	"sync"
	"testing"
)

func TestKeepPendingTransaction(t *testing.T) {
	s := testService(t)
	id, err := s.accounts.register("keeper", "Keeper", "hash")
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
	scalar := func(q string) int {
		t.Helper()
		var n int
		if err := db.QueryRow(q).Scan(&n); err != nil {
			t.Fatal(err)
		}
		return n
	}
	guid := bytes.Repeat([]byte{12}, 16)
	args := append([]byte{2, 0, 12}, make([]byte, 16)...)
	args = append(append(append(args, 12), guid...), 0)
	noFish := append(object(800), 0, 0, 0)
	call := func(user int64) ([]byte, error) { return s.call(user, 14, 5, args) }
	exec("INSERT INTO named_fish(id,place,system_id,name,owner_userid,created_at,base_weight_g,base_length_m) VALUES('r','level_001_lake','perch','Test',?,1,217,.15)", id)
	exec("INSERT INTO catch_pending(userid,guid,system_id,place,namedfish_id,weight_g,length_m,caught_at) VALUES(?,?,'perch','level_001_lake','r',217,.15,1700000000.125)", id, guid)
	if b, err := call(id + 1); err != nil || !bytes.Equal(b, noFish) {
		t.Fatal("foreign catch", err)
	}
	exec("CREATE TRIGGER reject_keep BEFORE DELETE ON catch_pending BEGIN SELECT RAISE(ABORT,'test'); END")
	if _, err := call(id); err == nil {
		t.Fatal("expected rollback")
	}
	if scalar("SELECT active FROM named_fish") != 1 || scalar("SELECT count(*) FROM corf") != 0 || scalar("SELECT count(*) FROM catch_dispositions") != 0 || scalar("SELECT count(*) FROM catch_pending") != 1 {
		t.Fatal("partial keep")
	}
	exec("DROP TRIGGER reject_keep")
	var wg sync.WaitGroup
	for n := 0; n < 4; n++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			b, err := call(id)
			if err != nil || !bytes.Contains(b, guid) || !bytes.HasPrefix(b, []byte{1, 32, 3, 0, 0, 3, 2, '6', '1', 1, 0, 1, 25}) {
				t.Errorf("keep reply: %v", err)
			}
		}()
	}
	wg.Wait()
	if scalar("SELECT count(*) FROM corf") != 1 || scalar("SELECT count(*) FROM catch_pending") != 0 || scalar("SELECT count(*) FROM catch_dispositions WHERE action='keep'") != 1 || scalar("SELECT json_array_length(history) FROM named_fish WHERE active=0") != 1 {
		t.Fatal("duplicate keep")
	}
	if scalar("SELECT fish_size FROM corf") != 2 {
		t.Fatal("legacy grade")
	}
	saleArgs := append(append([]byte{1, 0, 6, 1, 0}, guid...), 0)
	if _, pushes, err := s.sell(id, saleArgs); err != nil || len(pushes) != 2 {
		t.Fatal("sale after keep", err)
	}
	if b, err := call(id); err != nil || !bytes.Equal(b, noFish) || scalar("SELECT count(*) FROM corf") != 0 {
		t.Fatal("sold fish restored", err)
	}
}
