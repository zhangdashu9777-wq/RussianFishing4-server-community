package main

import (
	"bytes"
	"encoding/hex"
	"testing"
	"time"
)

// The baseline's campfire_deadline and campfire_ok at 1795000000.25.
func TestCampfireReplyMatchesBaseline(t *testing.T) {
	now := time.Unix(1795000000, 250_000_000)
	if d := campfireDeadline(now); d != 1065510066 {
		t.Fatalf("deadline %d", d)
	}
	want, _ := hex.DecodeString("0122030000b264823f000006010011111111111111111111111111111111")
	if got := campfireReply(campfireDeadline(now), nil, [][]byte{bytes.Repeat([]byte{0x11}, 16)}); !bytes.Equal(got, want) {
		t.Fatalf("reply % x", got)
	}
}
