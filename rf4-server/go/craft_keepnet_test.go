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

func TestCraftFromKeepnetMatchesBaseline(t *testing.T) {
	raw, err := os.ReadFile("testdata/craft_keepnet.json")
	if err != nil {
		t.Fatal(err)
	}
	var ref struct {
		StockItems [][3]any `json:"stock_items"`
		Fish       [][7]any
		Steps      [][2]string
		Replies    []string
		Stock      [][3]any
		Parts      [][2]string
		Makers     [][2]string
		Keepnet    []string
		Wallet     [2]int64
		Progress   float64
	}
	if err = json.Unmarshal(raw, &ref); err != nil {
		t.Fatal(err)
	}
	revision, random := fixedRevision, randomBytes
	defer func() { fixedRevision, randomBytes = revision, random }()
	fixedRevision = 621355968000000000 + 1793948400*10_000_000
	now := time.Unix(1793948400, 0)
	s := testService(t)
	db := s.accounts.db
	user, err := s.accounts.register("keeper", "keeper", "hash")
	if err != nil {
		t.Fatal(err)
	}
	exec := func(q string, args ...any) {
		t.Helper()
		if _, err := db.Exec(q, args...); err != nil {
			t.Fatal(err)
		}
	}
	exec("DELETE FROM inventory WHERE userid=?", user)
	for _, it := range ref.StockItems {
		g, _ := hex.DecodeString(it[0].(string))
		exec("INSERT INTO inventory(userid,guid,item_id,count,bought_at) VALUES(?,?,?,?,1793948400)", user, g, it[1], it[2])
	}
	for _, f := range ref.Fish {
		g, _ := hex.DecodeString(f[0].(string))
		exec("INSERT INTO corf(userid,guid,system_id,weight_g,length_m,fish_size,place,caught_at,bait) VALUES(?,?,?,?,?,?,?,?,'worm_01')",
			user, g, f[1], int64(f[2].(float64)), f[3], int64(f[4].(float64)), f[5], f[6])
	}
	exec("UPDATE accounts SET money=100000,gold=150 WHERE userid=?", user)
	exec("UPDATE skill_state SET progress=100 WHERE userid=? AND category=4", user)
	next := 0
	randomBytes = func(n int) []byte {
		next++
		b := make([]byte, n)
		b[0] = 0xc0
		b[n-1] = byte(next)
		return b
	}
	for n, step := range ref.Steps {
		args, _ := hex.DecodeString(step[1])
		var got []byte
		if step[0] == "9/4" {
			got, err = s.craftQuote(user, args)
		} else {
			got, _, err = s.craft(user, args, now)
		}
		if err != nil {
			if "error:"+err.Error() != ref.Replies[n] {
				t.Fatalf("step %d: %v, baseline %s", n, err, ref.Replies[n])
			}
			continue
		}
		if hex.EncodeToString(got) != ref.Replies[n] {
			want, _ := hex.DecodeString(ref.Replies[n])
			at := 0
			for at < min(len(got), len(want)) && got[at] == want[at] {
				at++
			}
			t.Fatalf("step %d differs at %d (go %d bytes, py %d)\n go %x\n py %x", n, at, len(got), len(want),
				got[max(0, at-16):min(len(got), at+48)], want[max(0, at-16):min(len(want), at+48)])
		}
	}
	rows := func(q string) []string {
		r, err := db.Query(q, user)
		if err != nil {
			t.Fatal(err)
		}
		defer r.Close()
		var out []string
		for r.Next() {
			var g []byte
			var v any
			if err = r.Scan(&g, &v); err != nil {
				t.Fatal(err)
			}
			out = append(out, fmt.Sprint(hex.EncodeToString(g), " ", v))
		}
		sort.Strings(out)
		return out
	}
	flat := func(list [][2]string) []string {
		var out []string
		for _, r := range list {
			out = append(out, r[0]+" "+r[1])
		}
		sort.Strings(out)
		return out
	}
	var stock []string
	for _, r := range ref.Stock {
		stock = append(stock, fmt.Sprint(r[0], " ", r[1], "x", r[2]))
	}
	sort.Strings(stock)
	if g := rows("SELECT guid,item_id||'x'||count FROM inventory WHERE userid=?"); fmt.Sprint(g) != fmt.Sprint(stock) {
		t.Fatalf("stock\n go %v\n py %v", g, stock)
	}
	if g, w := rows("SELECT guid,parts FROM item_parts WHERE userid=?"), flat(ref.Parts); fmt.Sprint(g) != fmt.Sprint(w) {
		t.Fatalf("parts\n go %v\n py %v", g, w)
	}
	if g, w := rows("SELECT guid,name FROM item_maker WHERE userid=?"), flat(ref.Makers); fmt.Sprint(g) != fmt.Sprint(w) {
		t.Fatalf("makers\n go %v\n py %v", g, w)
	}
	var keepnet []string
	for _, k := range rows("SELECT guid,'' FROM corf WHERE userid=?") {
		keepnet = append(keepnet, k[:32])
	}
	if fmt.Sprint(keepnet) != fmt.Sprint(ref.Keepnet) {
		t.Fatalf("keepnet %v, baseline %v", keepnet, ref.Keepnet)
	}
	// The backpack renders the plaque around the kept fish from its record.
	tx, err := db.Begin()
	if err != nil {
		t.Fatal(err)
	}
	page, err := s.backpackResponse(tx, user, 5, 0, 0, nil)
	tx.Rollback()
	if err != nil || !bytes.Contains(page, []byte("\x06\x00\x00\x00Trophy")) || !bytes.Contains(page, bytes.Repeat([]byte{0x54}, 16)) {
		t.Fatalf("backpack: %v", err)
	}
	var money, gold int64
	var progress float64
	_ = db.QueryRow("SELECT money,gold,(SELECT progress FROM skill_state WHERE userid=a.userid AND category=4) FROM accounts a WHERE userid=?", user).Scan(&money, &gold, &progress)
	if money != ref.Wallet[0] || gold != ref.Wallet[1] || progress != ref.Progress {
		t.Fatalf("wallet %d/%d progress %v, baseline %v %v", money, gold, progress, ref.Wallet, ref.Progress)
	}
}
