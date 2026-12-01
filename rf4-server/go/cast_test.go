package main

import (
	"encoding/hex"
	"encoding/json"
	"os"
	"testing"
)

// Each expected DTO was produced by the test-baseline Python handler against
// the same sequence of changes to an isolated SQLite account.
func TestCastBaseline(t *testing.T) {
	s := testService(t)
	b, err := os.ReadFile("testdata/cast.json")
	if err != nil {
		t.Fatal(err)
	}
	var cases []struct {
		Name, Args, Response string
		SQL                  []string
		User                 int64
	}
	if err := json.Unmarshal(b, &cases); err != nil {
		t.Fatal(err)
	}
	for _, tc := range cases {
		if !t.Run(tc.Name, func(t *testing.T) {
			for _, sql := range tc.SQL {
				if _, err := s.accounts.db.Exec(sql); err != nil {
					t.Fatal(err)
				}
			}
			args, err := hex.DecodeString(tc.Args)
			if err != nil {
				t.Fatal(err)
			}
			dto, err := s.call(tc.User, 14, 1, append([]byte{3, 3, '5', '2', '4'}, args...))
			if err != nil {
				t.Fatal(err)
			}
			if got := hex.EncodeToString(dto); got != tc.Response {
				t.Fatalf("response %s, baseline %s", got, tc.Response)
			}
		}) {
			break
		}
	}
}
