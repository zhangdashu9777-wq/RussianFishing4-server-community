package main

import (
	"encoding/hex"
	"encoding/json"
	"os"
	"testing"
	"time"
)

func TestCompetitionsMatchBaseline(t *testing.T) {
	raw, err := os.ReadFile("testdata/competitions.json")
	if err != nil {
		t.Fatal(err)
	}
	var ref struct {
		Users   []int64
		Steps   [][3]any
		Replies []string
	}
	if err = json.Unmarshal(raw, &ref); err != nil {
		t.Fatal(err)
	}
	random := randomBytes
	defer func() { randomBytes = random }()
	s := testService(t)
	for k, name := range []string{"host", "guest"} {
		if id, err := s.accounts.register(name, name, "hash"); err != nil || id != ref.Users[k] {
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
	now := time.Unix(1793948400, 0)
	for n, step := range ref.Steps {
		args, _ := hex.DecodeString(step[2].(string))
		sub := byte(step[1].(string)[2] - '0')
		got, err := s.competitionCall(int64(step[0].(float64)), sub, append([]byte{3, 3, '5', '2', '4'}, args...), now)
		reply := hex.EncodeToString(got)
		if err != nil {
			reply = "error:" + err.Error()
		}
		if reply != ref.Replies[n] {
			t.Fatalf("step %d %s\n go %s\n py %s", n, step[1], reply, ref.Replies[n])
		}
	}
}
