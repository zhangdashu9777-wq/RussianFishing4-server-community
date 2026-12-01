package main

import (
	"bytes"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"os"
	"testing"
	"time"
)

func TestRepairFlowMatchesBaseline(t *testing.T) {
	raw, err := os.ReadFile("testdata/repair_flow.json")
	if err != nil {
		t.Fatal(err)
	}
	var ref struct {
		Reel      string
		Steps     [][2]string
		Replies   []string
		Wallet    []int64
		Wear      [][]any
		Overrides [][3]string
	}
	if err = json.Unmarshal(raw, &ref); err != nil {
		t.Fatal(err)
	}
	revision, clock := fixedRevision, stateNow
	defer func() { fixedRevision, stateNow = revision, clock }()
	fixedRevision = 621355968000000000 + 1793948400*10_000_000
	stateNow = func() time.Time { return time.Unix(1793948400, 0) }
	s := testService(t)
	db := s.accounts.db
	user, err := s.accounts.register("repair", "repair", "hash")
	if err != nil {
		t.Fatal(err)
	}
	for _, q := range []string{
		"INSERT INTO inventory(userid,guid,item_id,count,bought_at) VALUES(?,X'71717171717171717171717171717171','feeder_10048_FD390',1,1793948400)",
		"INSERT INTO inventory(userid,guid,item_id,count,bought_at) VALUES(?,X'74747474747474747474747474747474','" + ref.Reel + "',1,1793948400)",
		"UPDATE accounts SET money=5000000,gold=900 WHERE userid=?",
		"INSERT INTO item_wear(userid,owner_guid,part,used,broken,at) VALUES(?,X'71717171717171717171717171717171','rod.rings',9000,0,1)",
		"INSERT INTO item_wear(userid,owner_guid,part,used,broken,at) VALUES(?,X'74747474747474747474747474747474','reel.gear',6000,0,1)",
		"INSERT INTO item_wear(userid,owner_guid,part,used,broken,at) VALUES(?,X'74747474747474747474747474747474','reel.bearing',10,0,1)",
	} {
		if _, err = db.Exec(q, user); err != nil {
			t.Fatal(err)
		}
	}
	for n, st := range ref.Steps {
		args, _ := hex.DecodeString(st[1])
		var got []byte
		var pushes []serverPush
		switch st[0] {
		case "21/1":
			got, err = s.repairList(user)
		case "21/2":
			got, err = s.repairDetail(user, args)
		case "21/3":
			got, err = s.repairPreview(user, args)
		case "21/4":
			got, pushes, err = s.repairSubmit(user, args)
		}
		if err != nil {
			t.Fatalf("step %d %s: %v", n, st[0], err)
		}
		want, _ := hex.DecodeString(ref.Replies[n])
		if !bytes.Equal(got, want) {
			t.Fatalf("step %d %s\n go %x\n py %s", n, st[0], got, ref.Replies[n])
		}
		// The replay of the paid rod order (step 6) is free.
		if paid := st[0] == "21/4" && n != 6; paid != (len(pushes) == 2) {
			t.Fatalf("step %d pushes %d", n, len(pushes))
		}
	}
	var money, gold int64
	if err = db.QueryRow("SELECT money,gold FROM accounts WHERE userid=?", user).Scan(&money, &gold); err != nil {
		t.Fatal(err)
	}
	if money != ref.Wallet[0] || gold != ref.Wallet[1] {
		t.Fatalf("wallet %d/%d, baseline %v", money, gold, ref.Wallet)
	}
	var overrides [][3]string
	orows, err := db.Query("SELECT lower(hex(owner_guid)),part,system_id FROM item_part_override WHERE userid=?", user)
	if err != nil {
		t.Fatal(err)
	}
	for orows.Next() {
		var o [3]string
		if err = orows.Scan(&o[0], &o[1], &o[2]); err != nil {
			t.Fatal(err)
		}
		overrides = append(overrides, o)
	}
	orows.Close()
	if fmt.Sprint(overrides) != fmt.Sprint(ref.Overrides) {
		t.Fatalf("overrides %v, baseline %v", overrides, ref.Overrides)
	}
	rows, err := db.Query("SELECT hex(owner_guid),part,used,broken FROM item_wear WHERE userid=? ORDER BY owner_guid,part", user)
	if err != nil {
		t.Fatal(err)
	}
	defer rows.Close()
	var got, want []string
	for rows.Next() {
		var g, p string
		var used float64
		var broken int
		if err = rows.Scan(&g, &p, &used, &broken); err != nil {
			t.Fatal(err)
		}
		got = append(got, fmt.Sprintf("%x %s %v %d", g, p, used, broken))
	}
	for _, r := range ref.Wear {
		b, _ := hex.DecodeString(r[0].(string))
		want = append(want, fmt.Sprintf("%x %s %v %v", fmt.Sprintf("%X", b), r[1], r[2], r[3]))
	}
	if fmt.Sprint(got) != fmt.Sprint(want) {
		t.Fatalf("wear\n go %v\n py %v", got, want)
	}
}
