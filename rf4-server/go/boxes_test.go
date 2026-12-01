package main

import (
	"bytes"
	"encoding/binary"
	"encoding/json"
	"fmt"
	"os"
	"strings"
	"testing"
	"time"
)

func TestBoxOpeningMatchesBaseline(t *testing.T) {
	raw, err := os.ReadFile("testdata/box_open.json")
	if err != nil {
		t.Fatal(err)
	}
	var ref struct {
		Stock [][]any
		Open  []int
		Rows  [][]any
	}
	if err = json.Unmarshal(raw, &ref); err != nil {
		t.Fatal(err)
	}
	s := testService(t)
	db := s.accounts.db
	user, err := s.accounts.register("boxes", "boxes", "hash")
	if err != nil {
		t.Fatal(err)
	}
	if _, err = db.Exec("DELETE FROM inventory WHERE userid=?", user); err != nil {
		t.Fatal(err)
	}
	for n, st := range ref.Stock {
		if _, err = db.Exec("INSERT INTO inventory(userid,guid,item_id,count,bought_at) VALUES(?,?,?,?,?)", user, bytes.Repeat([]byte{byte(0x60 + n)}, 16), st[0], int(st[1].(float64)), n+1); err != nil {
			t.Fatal(err)
		}
	}
	for _, n := range ref.Open {
		args := binary.LittleEndian.AppendUint32([]byte{2, 0, 0x0d}, 0)
		args = append(append(append(args, 0x0c), bytes.Repeat([]byte{byte(0x60 + n)}, 16)...), 0)
		if _, _, err := s.useItem(user, args, time.Now()); err != nil {
			t.Fatal(err)
		}
	}
	starter := func(id string) bool { return id == "bloodworm" || id == "bread" || strings.HasPrefix(id, "worm") }
	var got, want []string
	rows, _ := db.Query("SELECT item_id,count FROM inventory WHERE userid=? ORDER BY item_id,count", user)
	for rows.Next() {
		var id string
		var n int64
		_ = rows.Scan(&id, &n)
		if !starter(id) {
			got = append(got, fmt.Sprintf("%s %d", id, n))
		}
	}
	rows.Close()
	for _, r := range ref.Rows {
		if !starter(r[0].(string)) {
			want = append(want, fmt.Sprintf("%s %d", r[0], int64(r[1].(float64))))
		}
	}
	if fmt.Sprint(got) != fmt.Sprint(want) {
		t.Fatalf("backpack\n go %v\n py %v", got, want)
	}
}
