package main

import (
	"encoding/hex"
	"encoding/json"
	"fmt"
	"os"
	"sort"
	"testing"
	"time"
)

func TestCafeMatchesBaseline(t *testing.T) {
	raw, err := os.ReadFile("testdata/cafe.json")
	if err != nil {
		t.Fatal(err)
	}
	var ref struct {
		Seed      uint64
		Users     []int64
		Steps     [][3]any
		Fish      [][][3]any
		Replies   []string
		Wallet    [2]int64
		Keepnet   []string
		Orders    [][]any
		CafeCount int64 `json:"cafe_count"`
	}
	if err = json.Unmarshal(raw, &ref); err != nil {
		t.Fatal(err)
	}
	random := randomBytes
	defer func() { randomBytes = random }()
	cafeRandom.Lock()
	cafeRandom.r = newWeekRandom(ref.Seed)
	cafeRandom.Unlock()
	cafeSold.Lock()
	cafeSold.at = map[string]int64{}
	cafeSold.Unlock()
	now := time.Unix(1793948400, 0)
	s := testService(t)
	db := s.accounts.db
	for k, name := range []string{"barista", "drifter"} {
		id, err := s.accounts.register(name, name, "hash")
		if err != nil || id != ref.Users[k] {
			t.Fatalf("account %d, baseline %d (%v)", id, ref.Users[k], err)
		}
	}
	next := 0
	randomBytes = func(n int) []byte {
		next++
		b := make([]byte, n)
		b[0] = 0xc0
		b[n-1] = byte(next)
		return b
	}
	for n, step := range ref.Steps {
		for _, f := range ref.Fish[n] {
			g, _ := hex.DecodeString(f[0].(string))
			if _, err = db.Exec("INSERT INTO corf(userid,guid,system_id,weight_g,length_m,fish_size,place,caught_at) VALUES(?,?,?,?,0.5,0,'level_001_lake',?)",
				ref.Users[0], g, f[1], f[2], 1793948400-100); err != nil {
				t.Fatal(err)
			}
		}
		args, _ := hex.DecodeString(step[2].(string))
		sub := byte(3)
		if step[1] == "20/4" {
			sub = 4
		}
		got, _, err := s.cafeCall(int64(step[0].(float64)), sub, append([]byte{3, 3, '5', '2', '4'}, args...), now)
		if err != nil {
			t.Fatalf("step %d: %v", n, err)
		}
		if hex.EncodeToString(got) != ref.Replies[n] {
			t.Fatalf("step %d %s\n go %x\n py %s", n, step[1], got, ref.Replies[n])
		}
	}
	var money, gold, count int64
	_ = db.QueryRow("SELECT money,gold,(SELECT cafe_orders FROM player_activity WHERE userid=a.userid) FROM accounts a WHERE userid=?", ref.Users[0]).Scan(&money, &gold, &count)
	if money != ref.Wallet[0] || gold != ref.Wallet[1] || count != ref.CafeCount {
		t.Fatalf("wallet %d/%d count %d, baseline %v %d", money, gold, count, ref.Wallet, ref.CafeCount)
	}
	rows, err := db.Query("SELECT hex(guid),species,grade,weight_g,fish_count,reward_cents FROM cafe_orders WHERE userid=?", ref.Users[0])
	if err != nil {
		t.Fatal(err)
	}
	defer rows.Close()
	var got, want []string
	for rows.Next() {
		var g, sp string
		var grade, w, c, r int64
		_ = rows.Scan(&g, &sp, &grade, &w, &c, &r)
		got = append(got, fmt.Sprintf("%x %s %d %d %d %d", mustHex(g), sp, grade, w, c, r))
	}
	for _, o := range ref.Orders {
		want = append(want, fmt.Sprintf("%s %s %v %v %v %v", o[0], o[1], o[2], o[3], o[4], o[5]))
	}
	sort.Strings(got)
	sort.Strings(want)
	if fmt.Sprint(got) != fmt.Sprint(want) {
		t.Fatalf("orders\n go %v\n py %v", got, want)
	}
}

func mustHex(s string) []byte { b, _ := hex.DecodeString(s); return b }
