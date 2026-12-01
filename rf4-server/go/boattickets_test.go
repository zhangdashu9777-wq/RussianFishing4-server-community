package main

import (
	"bytes"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"os"
	"sort"
	"testing"
	"time"
)

func TestBoatTicketsMatchBaseline(t *testing.T) {
	raw, err := os.ReadFile("testdata/tickets_flow.json")
	if err != nil {
		t.Fatal(err)
	}
	var ref struct {
		Steps     [][2]string
		Replies   []string
		Remaining [][2]any
		Expired   []string
		Left      []string
	}
	if err = json.Unmarshal(raw, &ref); err != nil {
		t.Fatal(err)
	}
	revision := fixedRevision
	defer func() { fixedRevision = revision }()
	fixedRevision = 621355968000000000 + 1793948400*10_000_000
	s := testService(t)
	db := s.accounts.db
	user, err := s.accounts.register("tickets", "tickets", "hash")
	if err != nil {
		t.Fatal(err)
	}
	if _, err = db.Exec("INSERT INTO last_place(userid,place,at) VALUES(?,'level_012_north_sea',1) ON CONFLICT(userid) DO UPDATE SET place=excluded.place", user); err != nil {
		t.Fatal(err)
	}
	for sid, g := range map[string]byte{"ticket_boat_norw_sea_b_24": 0x51, "ticket_boat_norw_sea_a_24": 0x52, "ticket_boat_komar_24": 0x53} {
		if _, err = db.Exec("INSERT INTO inventory(userid,guid,item_id,count,bought_at) VALUES(?,?,?,1,1793948400)", user, bytes.Repeat([]byte{g}, 16), sid); err != nil {
			t.Fatal(err)
		}
	}
	for n, st := range ref.Steps {
		args, _ := hex.DecodeString(st[1])
		var got []byte
		if st[0] == "3/7" {
			got, _, err = s.boatTicket(user, args)
		} else {
			got, _, err = s.useItem(user, args, time.Unix(1793948400, 0))
		}
		text := hex.EncodeToString(got)
		if err != nil {
			text = "error"
		}
		if text != ref.Replies[n] {
			t.Fatalf("step %d %s\n go %s (%v)\n py %s", n, st[0], text, err, ref.Replies[n])
		}
	}
	elapse := func(seconds int64) {
		tx, err := db.Begin()
		if err != nil {
			t.Fatal(err)
		}
		if err = elapseTickets(tx, user, seconds); err != nil {
			t.Fatal(err)
		}
		if err = tx.Commit(); err != nil {
			t.Fatal(err)
		}
	}
	elapse(3000)
	rows, err := db.Query("SELECT lower(hex(guid)),remaining_seconds FROM boat_ticket_time WHERE userid=? ORDER BY guid", user)
	if err != nil {
		t.Fatal(err)
	}
	var remaining []string
	for rows.Next() {
		var g string
		var n int64
		_ = rows.Scan(&g, &n)
		remaining = append(remaining, fmt.Sprint(g, " ", n))
	}
	rows.Close()
	var want []string
	for _, r := range ref.Remaining {
		want = append(want, fmt.Sprint(r[0], " ", r[1]))
	}
	if fmt.Sprint(remaining) != fmt.Sprint(want) {
		t.Fatalf("remaining %v, baseline %v", remaining, want)
	}
	elapse(1000)
	gone, err := s.expireTickets(user)
	if err != nil {
		t.Fatal(err)
	}
	var expired []string
	for _, g := range gone {
		expired = append(expired, hex.EncodeToString(g))
	}
	sort.Strings(expired)
	if fmt.Sprint(expired) != fmt.Sprint(ref.Expired) {
		t.Fatalf("expired %v, baseline %v", expired, ref.Expired)
	}
	var left []string
	rows, err = db.Query("SELECT item_id FROM inventory WHERE userid=? AND item_id LIKE 'ticket_%' ORDER BY item_id", user)
	if err != nil {
		t.Fatal(err)
	}
	for rows.Next() {
		var id string
		_ = rows.Scan(&id)
		left = append(left, id)
	}
	rows.Close()
	if fmt.Sprint(left) != fmt.Sprint(ref.Left) {
		t.Fatalf("left %v, baseline %v", left, ref.Left)
	}
}
